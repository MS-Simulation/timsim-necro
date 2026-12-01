"""Presets: a frozen job TOML plus its evidence (MCP_PLAN.md principle 2). The server hands these out;
it never invents parameter combinations. The only knob a client turns is the replicate count, within
the range the preset declares."""
from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path

PLATFORMS = ("bruker-timstof", "thermo-orbitrap", "thermo-astral", "sciex-zenotof")
FORBIDDEN_JOB_KEYS = {"outdir", "graph", "dry_run", "sign", "sign_key", "search_fasta", "speclib", "qvalue",
                      "search_threads"}


class PresetError(ValueError):
    pass


@dataclass(frozen=True)
class Preset:
    id: str
    title: str
    platform: str
    acquisition: str
    sample: str
    peptides: int
    gradient_min: float
    summary: str
    assets: dict[str, str]          # job key -> asset id
    replicate_key: str
    replicate_offset: int
    replicates_min: int
    replicates_max: int
    job: dict
    requests: list[str]
    search: dict | None             # {"search_fasta": asset id, "qvalue": float, "requests": [...]}
    footprint: dict
    evidence: dict
    source_sha256: str
    path: Path

    @property
    def evidence_levels(self) -> dict[str, bool]:
        return {k: bool(self.evidence.get(k, {}).get("status")) for k in
                ("executable", "resource_tested", "validated")}

    def disk_bytes(self, replicates: int) -> int:
        f = self.footprint
        return int((f["disk_gb_shared"] + f["disk_gb_per_replicate"] * replicates) * 1024**3)

    def ram_bytes(self) -> int:
        return int(self.footprint["ram_gb"] * 1024**3)

    def public(self, *, detail: bool = False) -> dict:
        d = {
            "id": self.id, "title": self.title, "platform": self.platform, "acquisition": self.acquisition,
            "sample": self.sample, "peptides": self.peptides, "gradient_min": self.gradient_min,
            "replicates": {"min": self.replicates_min, "max": self.replicates_max},
            "search_available": self.search is not None,
            "evidence_levels": self.evidence_levels,
        }
        if detail:
            d.update({
                "summary": self.summary,
                "evidence": self.evidence,
                "footprint": self.footprint,
                "assets_required": self.assets,
                "frozen_job": self.job,
                "replicate_semantics": f"replicate r sets {self.replicate_key} = r {self.replicate_offset:+d}",
                "preset_sha256": self.source_sha256,
            })
        return d


def _req(doc: dict, key: str, typ, where: str):
    if key not in doc:
        raise PresetError(f"{where}: missing `{key}`")
    v = doc[key]
    if typ is float and isinstance(v, int) and not isinstance(v, bool):
        v = float(v)
    if not isinstance(v, typ) or (typ is int and isinstance(v, bool)):
        raise PresetError(f"{where}: `{key}` must be {typ.__name__}")
    return v


def load_preset(path: Path) -> Preset:
    raw = path.read_bytes()
    try:
        doc = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise PresetError(f"{path.name}: {e}") from e
    w = path.name
    pid = _req(doc, "id", str, w)
    if path.stem != pid:
        raise PresetError(f"{w}: file name must be `<id>.toml`")
    platform = _req(doc, "platform", str, w)
    if platform not in PLATFORMS:
        raise PresetError(f"{w}: platform must be one of {PLATFORMS}")
    job = dict(_req(doc, "job", dict, w))
    bad = sorted(FORBIDDEN_JOB_KEYS & set(job))
    if bad:
        raise PresetError(f"{w}: [job] may not set {bad} (the server owns them)")
    assets = dict(_req(doc, "assets", dict, w))
    clash = sorted(set(assets) & set(job))
    if clash:
        raise PresetError(f"{w}: {clash} set both as asset slots and job values")
    reps = _req(doc, "replicates", dict, w)
    rkey = _req(reps, "key", str, f"{w} [replicates]")
    if rkey in job or rkey in assets:
        raise PresetError(f"{w}: replicate key {rkey!r} is also frozen in [job]/[assets]")
    rmin, rmax = _req(reps, "min", int, w), _req(reps, "max", int, w)
    if not 1 <= rmin <= rmax:
        raise PresetError(f"{w}: need 1 <= replicates.min <= replicates.max")
    fp = _req(doc, "footprint", dict, w)
    for k in ("disk_gb_per_replicate", "disk_gb_shared", "ram_gb"):
        v = _req(fp, k, float, f"{w} [footprint]")
        if v <= 0:
            raise PresetError(f"{w}: footprint.{k} must be > 0")
    ev = _req(doc, "evidence", dict, w)
    for lvl in ("executable", "resource_tested", "validated"):
        e = _req(ev, lvl, dict, f"{w} [evidence]")
        _req(e, "status", bool, f"{w} [evidence.{lvl}]")
        _req(e, "record", str, f"{w} [evidence.{lvl}]")
    if ev["validated"]["status"] and not ev["executable"]["status"]:
        raise PresetError(f"{w}: validated but not executable")
    search = doc.get("search")
    if search is not None:
        _req(search, "search_fasta", str, f"{w} [search]")
        _req(search, "qvalue", float, f"{w} [search]")
        _req(search, "requests", list, f"{w} [search]")
    return Preset(
        id=pid, title=_req(doc, "title", str, w), platform=platform,
        acquisition=_req(doc, "acquisition", str, w), sample=_req(doc, "sample", str, w),
        peptides=_req(doc, "peptides", int, w), gradient_min=_req(doc, "gradient_min", float, w),
        summary=str(doc.get("summary", "")).strip(), assets=assets, replicate_key=rkey,
        replicate_offset=int(reps.get("offset", 0)), replicates_min=rmin, replicates_max=rmax, job=job,
        requests=list(_req(_req(doc, "requests", dict, w), "generate", list, w)), search=search,
        footprint=fp, evidence=ev, source_sha256=hashlib.sha256(raw).hexdigest(), path=path,
    )


def load_presets(directory: Path) -> dict[str, Preset]:
    out: dict[str, Preset] = {}
    for p in sorted(Path(directory).glob("*.toml")):
        pr = load_preset(p)
        out[pr.id] = pr
    return out
