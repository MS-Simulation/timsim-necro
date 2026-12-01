"""Assets are a security boundary; plans are bound to complete inputs (MCP_PLAN.md principles 6-7)."""
import json
import os
import tomllib

import pytest

from timsim_mcp.assets import AssetError, AssetRegistry
from timsim_mcp.service import ServiceError

from conftest import PRESET, make_cfg


def reg(tmp_path, assets_root, fake_nf, **over):
    return AssetRegistry(make_cfg(tmp_path, assets_root, fake_nf, **over))


def test_unregistered_asset_is_refused(tmp_path, assets_root, fake_nf):
    with pytest.raises(AssetError, match="unknown asset"):
        reg(tmp_path, assets_root, fake_nf).resolve("/etc/passwd")


def test_symlink_escaping_the_roots_is_refused(tmp_path, assets_root, fake_nf):
    outside = tmp_path / "outside.fasta"
    outside.write_text(">x\nK\n")
    (assets_root / "link.fasta").symlink_to(outside)
    cfg = make_cfg(tmp_path, assets_root, fake_nf)
    cfg.assets["sneaky"] = type(cfg.assets["hela-paper-fasta"])("sneaky", "fasta", assets_root / "link.fasta")
    with pytest.raises(AssetError, match="outside the configured asset roots"):
        AssetRegistry(cfg).resolve("sneaky")


def test_nested_reference_must_be_registered(tmp_path, assets_root, fake_nf):
    (assets_root / "other.fasta").write_text(">y\nK\n")
    (assets_root / "proteome.toml").write_text('[[source]]\npath = "other.fasta"\n')
    with pytest.raises(AssetError, match="not a registered asset"):
        reg(tmp_path, assets_root, fake_nf).resolve("hela-paper-proteome")


def test_nested_fingerprint_follows_the_fasta(tmp_path, assets_root, fake_nf):
    r = reg(tmp_path, assets_root, fake_nf)
    a = r.resolve("hela-paper-proteome")
    assert a.nested == ("hela-paper-fasta",)
    (assets_root / "hela.fasta").write_text(">sp|P1|X\nPEPTIDER\n")
    assert r.resolve("hela-paper-proteome").fingerprint != a.fingerprint


def test_wrong_kind_and_missing_d(tmp_path, assets_root, fake_nf):
    (assets_root / "blank.d" / "analysis.tdf_bin").unlink()
    with pytest.raises(AssetError, match="not a Bruker .d"):
        reg(tmp_path, assets_root, fake_nf).resolve("blank-diapasef-g241217")


def test_plan_writes_the_preset_with_signing_off_and_replicate_seeds(make_service, tmp_path, monkeypatch):
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_NF_CALLS", str(calls))
    svc = make_service()
    out = svc.plan(PRESET, 2)
    assert out["plan_token"].startswith("plan-")
    assert out["evidence_levels"] == {"executable": True, "resource_tested": False, "validated": False}
    assert any("NOT scientifically validated" in w for w in out["warnings"])
    assert {(e["job"], e["label"]) for e in out["expected_outputs"]} == {
        ("rep1", "raw"), ("rep1", "truth"), ("rep2", "raw"), ("rep2", "truth")}
    configs = json.loads(calls.read_text().splitlines()[-1])["configs"]
    assert [c["noise_seed"] for c in configs] == [0, 1]          # v1 replicate semantics
    assert all(c["sign"] is False for c in configs)               # generation never signs
    assert all(c["seed"] == 41 for c in configs)                  # same peptides in every replicate
    assert all(os.path.isabs(c["bruker_reference"]) for c in configs)


def test_plan_is_deterministic_and_bound_to_assets(make_service, assets_root):
    svc = make_service()
    t1 = svc.plan(PRESET, 1)["plan_token"]
    assert svc.plan(PRESET, 1)["plan_token"] == t1
    (assets_root / "blank.d" / "analysis.tdf").write_bytes(b"tdf-v2")
    assert svc.plan(PRESET, 1)["plan_token"] != t1


def test_plan_refusals(make_service, monkeypatch):
    svc = make_service()
    with pytest.raises(ServiceError, match="tested for 1..2"):
        svc.plan(PRESET, 3)
    with pytest.raises(ServiceError, match="unknown preset"):
        svc.plan("hela-anything", 1)
    with pytest.raises(ServiceError, match="search is not enabled"):
        svc.plan(PRESET, 1, include_search=True)
    monkeypatch.setenv("FAKE_NF_MODE", "refuse")
    with pytest.raises(ServiceError, match="the flow refused this job"):
        svc.plan(PRESET, 1)


def test_plan_toml_is_valid_toml(make_service, tmp_path):
    svc = make_service()
    tok = svc.plan(PRESET, 1)["plan_token"]
    plan, _ = svc.store.get_plan(tok)
    doc = tomllib.loads(plan["jobs"][0]["toml"])
    assert doc[".pipeline"].endswith("timsim_flow.py:job")
    assert doc[".requests"] == ["raw", "truth"]
    assert doc["intensity_scale"] == 530000.0 and doc["noise_mz_draw"] == "per-observation"
