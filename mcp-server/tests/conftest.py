import os
import stat
import sys
import time
from pathlib import Path

import pytest

from timsim_mcp.config import config_from_dict, default_presets_dir
from timsim_mcp.service import Service

HERE = Path(__file__).resolve().parent
REPO_FLOW = HERE.parents[1] / "flow" / "timsim_flow.py"
PRESET = "hela-diapasef-10k-60min"


@pytest.fixture
def assets_root(tmp_path):
    root = tmp_path / "assets"
    d = root / "blank.d"
    d.mkdir(parents=True)
    (d / "analysis.tdf").write_bytes(b"tdf-v1")
    (d / "analysis.tdf_bin").write_bytes(b"\0" * 64)
    (root / "hela.fasta").write_text(">sp|P1|X\nPEPTIDEK\n")
    (root / "proteome.toml").write_text('[[source]]\npath = "hela.fasta"\norganism = "HUMAN"\n')
    (root / "design.toml").write_text('[design]\nreference = "A"\n')
    (root / "mods.toml").write_text('[[modification]]\nname = "Carbamidomethyl"\ntargets = "C"\n')
    (root / "charges.tsv").write_text("n_kr\tn_h\tlength\tf1\n1\t0\t7\t1.0\n")
    return root


@pytest.fixture
def fake_nf(tmp_path):
    p = tmp_path / "bin" / "necroflow"
    p.parent.mkdir()
    p.write_text(f"#!{sys.executable}\nimport runpy, sys\nsys.argv[0] = 'necroflow'\n"
                 f"runpy.run_path({str(HERE / 'fake_necroflow.py')!r}, run_name='__main__')\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return p


def make_cfg(tmp_path, assets_root, fake_nf, **over):
    doc = {
        "state_dir": str(tmp_path / "state"),
        "flow": str(REPO_FLOW),
        "necroflow": str(fake_nf),
        "presets_dir": str(default_presets_dir()),
        "disk_reserve_gb": 0.001,
        "max_queued": 2,
        "asset_roots": [str(assets_root)],
        "tick_s": 0.1,
        "kill_grace_s": 1.0,
        "assets": {
            "blank-diapasef-g241217": {"kind": "bruker_d", "path": str(assets_root / "blank.d")},
            "hela-paper-fasta": {"kind": "fasta", "path": str(assets_root / "hela.fasta")},
            "hela-paper-proteome": {"kind": "proteome_spec", "path": str(assets_root / "proteome.toml")},
            "design-dia-h01": {"kind": "design_spec", "path": str(assets_root / "design.toml")},
            "mods-basic": {"kind": "mods", "path": str(assets_root / "mods.toml")},
            "v1-charge-table": {"kind": "charge_table", "path": str(assets_root / "charges.tsv")},
        },
    }
    allow = {k: over.pop(k) for k in ("allow_run", "allow_search") if k in over}
    doc.update(over)
    return config_from_dict(doc, base=tmp_path, allow_run=allow.get("allow_run", True),
                            allow_search=allow.get("allow_search", False))


@pytest.fixture
def make_service(tmp_path, assets_root, fake_nf):
    made = []

    def make(start=False, **over):
        svc = Service(make_cfg(tmp_path, assets_root, fake_nf, **over))
        made.append(svc)
        if start:
            svc.start()
        return svc

    yield make
    for svc in made:
        svc._stop.set()
        if svc._thread is not None:
            svc._thread.join(timeout=5)
        for job in svc.store.list(states=("running",), limit=100):
            try:
                os.killpg(job["worker_pid"], 9)
            except (ProcessLookupError, TypeError):
                pass
        for ch in svc._children.values():
            ch.wait(timeout=5)


def wait_for(pred, timeout=20.0, every=0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(every)
    raise AssertionError("condition not met in time")
