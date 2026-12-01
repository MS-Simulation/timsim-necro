"""Server configuration: one operator-owned TOML file. Nothing in it comes from an MCP client.

    templates_dir  = "/data/timsim-templates"       # optional: register every public template from
                                                    # templates/manifest.toml (fetch with templates/fetch.py)
    state_dir      = "/data/timsim-mcp"             # job store (SQLite), job directories
    nodes_dir      = "/data/timsim-mcp/nodes"       # necroflow's shared, content-addressed cache
    flow           = "/opt/timsim-necro/flow/timsim_flow.py"
    necroflow      = "/opt/flow-venv/bin/necroflow" # the flow's environment, not this server's
    disk_reserve_gb = 20                            # never let a job eat into this
    max_queued     = 4                              # queued jobs beyond the one running
    asset_roots    = ["/data/assets"]               # every registered asset must resolve inside one

    [env]                                           # passed to necroflow (and so to the flow)
    TIMSIM_BIN = "/opt/timsim-cli/target/release"
    PATH_PREPEND = ["/opt/flow-venv/bin"]

    [assets.blank-diapasef-g241217]
    kind = "bruker_d"
    path = "/data/raw/blanks/G241217_011_Slot2-2_1_16312.d"
    description = "timsTOF Pro 2 dia-PASEF blank, 36 windows"
"""
from __future__ import annotations

import os
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ASSET_KINDS = ("bruker_d", "fasta", "proteome_spec", "design_spec", "mods", "charge_table")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AssetDecl:
    id: str
    kind: str
    path: Path
    description: str = ""


@dataclass
class ServerConfig:
    state_dir: Path
    nodes_dir: Path
    flow: Path
    necroflow: str
    presets_dir: Path
    disk_reserve_bytes: int
    max_queued: int
    asset_roots: list[Path]
    assets: dict[str, AssetDecl]
    env: dict[str, str] = field(default_factory=dict)
    path_prepend: list[str] = field(default_factory=list)
    allow_run: bool = False
    allow_search: bool = False
    plan_ttl_s: int = 24 * 3600
    tick_s: float = 2.0
    kill_grace_s: float = 15.0
    heartbeat_stale_s: float = 120.0

    @property
    def jobs_dir(self) -> Path:
        return self.state_dir / "jobs"

    @property
    def db_path(self) -> Path:
        return self.state_dir / "jobs.sqlite"

    def child_env(self) -> dict[str, str]:
        """The environment necroflow runs in: this process's, plus the operator's [env] table."""
        env = dict(os.environ)
        env.update(self.env)
        if self.path_prepend:
            env["PATH"] = os.pathsep.join([*self.path_prepend, env.get("PATH", "")])
        return env


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _repo_flow() -> Path:
    return _repo_root() / "flow" / "timsim_flow.py"


def manifest_assets(templates_dir: Path) -> tuple[dict[str, AssetDecl], list[Path]]:
    """Assets from the repository's public-template manifest (templates/manifest.toml), at the paths
    `templates/fetch.py --dest <templates_dir>` puts them. Returns the assets and the roots they live in."""
    import importlib.util
    fetch_py = _repo_root() / "templates" / "fetch.py"
    spec = importlib.util.spec_from_file_location("timsim_templates_fetch", fetch_py)
    if spec is None or spec.loader is None:
        raise ConfigError(f"templates_dir needs {fetch_py}, which is missing")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    m = mod.load_manifest()
    out = {}
    for aid, a in m["asset"].items():
        if a["kind"] in ASSET_KINDS:
            out[aid] = AssetDecl(aid, a["kind"], mod.asset_path(m, aid, templates_dir),
                                 str(a.get("description", "")))
    roots = [templates_dir, (_repo_root() / "templates" / "vendored").resolve(),
             (_repo_root() / "flow" / "configs").resolve()]
    return out, roots


def default_presets_dir() -> Path:
    return Path(__file__).resolve().parent / "presets"


def load_config(path: str | Path, *, allow_run: bool = False, allow_search: bool = False) -> ServerConfig:
    path = Path(path)
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from e
    return config_from_dict(doc, base=path.parent, allow_run=allow_run, allow_search=allow_search)


def config_from_dict(doc: dict, *, base: Path, allow_run: bool = False, allow_search: bool = False) -> ServerConfig:
    def p(v) -> Path:
        q = Path(v).expanduser()
        return q if q.is_absolute() else (base / q)

    known = {"templates_dir", "state_dir", "nodes_dir", "flow", "necroflow", "presets_dir", "disk_reserve_gb", "max_queued",
             "asset_roots", "assets", "env", "plan_ttl_s", "tick_s", "kill_grace_s", "heartbeat_stale_s"}
    unknown = sorted(set(doc) - known)
    if unknown:
        raise ConfigError(f"unknown config key(s) {unknown}")
    if "state_dir" not in doc:
        raise ConfigError("state_dir is required")
    state_dir = p(doc["state_dir"]).resolve()
    nf = doc.get("necroflow") or shutil.which("necroflow")
    if not nf:
        raise ConfigError("necroflow not found on PATH; set `necroflow` to the flow environment's executable")
    env_tbl = dict(doc.get("env", {}))
    prepend = env_tbl.pop("PATH_PREPEND", [])
    if not isinstance(prepend, list) or not all(isinstance(x, str) for x in prepend):
        raise ConfigError("env.PATH_PREPEND must be a list of strings")
    if not all(isinstance(v, str) for v in env_tbl.values()):
        raise ConfigError("env values must be strings")
    roots = [p(r).resolve() for r in doc.get("asset_roots", [])]
    assets: dict[str, AssetDecl] = {}
    if "templates_dir" in doc:
        # Public templates (templates/manifest.toml); explicit [assets] entries below override by ID.
        assets, troots = manifest_assets(p(doc["templates_dir"]).resolve())
        roots += [r for r in troots if r not in roots]
    for aid, a in doc.get("assets", {}).items():
        if not isinstance(a, dict) or a.get("kind") not in ASSET_KINDS or "path" not in a:
            raise ConfigError(f"asset {aid!r}: needs `kind` (one of {list(ASSET_KINDS)}) and `path`")
        assets[aid] = AssetDecl(aid, a["kind"], p(a["path"]), str(a.get("description", "")))
    cfg = ServerConfig(
        state_dir=state_dir,
        nodes_dir=p(doc.get("nodes_dir", state_dir / "nodes")).resolve(),
        flow=p(doc["flow"]).resolve() if "flow" in doc else _repo_flow(),
        necroflow=str(nf),
        presets_dir=p(doc["presets_dir"]).resolve() if "presets_dir" in doc else default_presets_dir(),
        disk_reserve_bytes=int(float(doc.get("disk_reserve_gb", 20)) * 1024**3),
        max_queued=int(doc.get("max_queued", 4)),
        asset_roots=roots,
        assets=assets,
        env=env_tbl,
        path_prepend=prepend,
        allow_run=allow_run,
        allow_search=allow_search,
        plan_ttl_s=int(doc.get("plan_ttl_s", 24 * 3600)),
        tick_s=float(doc.get("tick_s", 2.0)),
        kill_grace_s=float(doc.get("kill_grace_s", 15.0)),
        heartbeat_stale_s=float(doc.get("heartbeat_stale_s", 120.0)),
    )
    if cfg.max_queued < 1:
        # Every job passes through `queued` on its way to the worker, so 0 would refuse all work.
        raise ConfigError("max_queued must be >= 1")
    if not cfg.flow.is_file():
        raise ConfigError(f"flow {cfg.flow} is not a file")
    return cfg
