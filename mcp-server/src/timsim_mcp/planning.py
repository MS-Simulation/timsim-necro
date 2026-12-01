"""plan(): resolve a preset request into the exact job TOMLs that will run, and bind them to a token.

Planning has no side effects beyond a temporary directory (MCP_PLAN.md principle 6): no downloads, no
predictor calls, no signing, no writes to the shared node store. The job TOMLs are checked by the flow's
own contract (`timsim_flow.py:job`) through `necroflow outputs --json`, which builds the pipeline without
running a rule. It runs from the same necroflow, flow file and environment the job will use.

The plan token is a hash over everything that decides the run (principle 7): the preset file, the
resolved job values, every asset fingerprint (nested ones included), the flow file, and the server
version. `submit` recomputes it and refuses a plan whose inputs moved.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path

from . import __version__
from .assets import AssetError, AssetRegistry
from .config import ServerConfig
from .presets import Preset

OUTPUTS_TIMEOUT_S = 300


class PlanError(ValueError):
    pass


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            raise PlanError(f"non-finite value {v!r}")
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v)  # a JSON string is a valid TOML basic string
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    raise PlanError(f"unsupported job value {v!r}")


def job_toml(flow: Path, requests: list[str], values: dict) -> str:
    lines = [f'".pipeline" = {_toml_value(f"{flow}:job")}', f'".requests" = {_toml_value(requests)}', ""]
    for k in sorted(values):
        lines.append(f"{k} = {_toml_value(values[k])}")
    return "\n".join(lines) + "\n"


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def compose(cfg: ServerConfig, registry: AssetRegistry, preset: Preset, replicates: int,
            include_search: bool) -> dict:
    """Everything that decides the run, without touching necroflow. Deterministic for fixed inputs."""
    if isinstance(replicates, bool) or not isinstance(replicates, int):
        raise PlanError("replicates must be an integer")
    if not preset.replicates_min <= replicates <= preset.replicates_max:
        raise PlanError(f"preset {preset.id!r} is tested for {preset.replicates_min}..{preset.replicates_max} "
                        f"replicates; {replicates} is outside that range")
    if include_search:
        if not cfg.allow_search:
            raise PlanError("search is not enabled on this server (start it with --allow-search; search "
                            "engine licences are per machine)")
        if preset.search is None:
            raise PlanError(f"preset {preset.id!r} has no validated search configuration")
    slots = dict(preset.assets)
    if include_search:
        slots["search_fasta"] = preset.search["search_fasta"]
    assets, paths = {}, {}
    try:
        for key, aid in sorted(slots.items()):
            ra = registry.resolve(aid)
            assets[aid] = ra.fingerprint
            paths[key] = str(ra.path)
            for sub in ra.nested:
                assets[sub] = registry.resolve(sub).fingerprint
    except AssetError as e:
        raise PlanError(str(e)) from e
    requests = list(preset.requests) + (list(preset.search["requests"]) if include_search else [])
    jobs = []
    for r in range(1, replicates + 1):
        values = dict(preset.job)
        values.update(paths)
        values[preset.replicate_key] = r + preset.replicate_offset
        values["sign"] = False          # timsim-mcp generates; mzprov-mcp signs (MCP_PLAN.md "Boundary")
        if include_search:
            values["qvalue"] = float(preset.search["qvalue"])
        jobs.append({"label": f"rep{r}", "toml": job_toml(cfg.flow, requests, values)})
    plan = {
        "server_version": __version__,
        "preset_id": preset.id,
        "preset_sha256": preset.source_sha256,
        "replicates": replicates,
        "include_search": include_search,
        "requests": requests,
        "assets": assets,
        "flow": str(cfg.flow),
        "flow_sha256": sha256_file(cfg.flow),
        "execution": execution_identity(cfg),
        "jobs": jobs,
        "reserved_disk": preset.disk_bytes(replicates),
        "reserved_ram": preset.ram_bytes(),
    }
    return plan


# The programs the flow runs by name: the Rust binaries under $TIMSIM_BIN (timsim-*) and the Python
# prediction/evaluation tools it finds on PATH.
PATH_TOOLS = ("timsim-ccs", "timsim-rt", "timsim-fragments", "timsim-eval")
_exe_cache: dict[tuple, str] = {}


def _exe_sha256(p: Path) -> str:
    """Content hash of an executable, cached by (device, inode, size, mtime, ctime): replacing or
    rebuilding a binary changes the key, so a stale hash is never reused."""
    st = p.stat()
    key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if key not in _exe_cache:
        _exe_cache[key] = sha256_file(p)
    return _exe_cache[key]


def execution_identity(cfg: ServerConfig) -> dict:
    """What decides which programs run the plan, by CONTENT: the necroflow executable, every simulator
    binary in the effective $TIMSIM_BIN (the operator's [env] override, else the inherited value), and the
    prediction tools the effective PATH resolves. Part of the token, so a plan made before a binary was
    rebuilt or swapped is refused at submit and at dispatch."""
    import shutil as _sh
    env = cfg.child_env()                              # exactly what necroflow and the flow will see
    nf = Path(_sh.which(cfg.necroflow, path=env.get("PATH")) or cfg.necroflow)
    tb = env.get("TIMSIM_BIN")
    bins = {}
    if tb and Path(tb).is_dir():
        for b in sorted(Path(tb).glob("timsim-*")):
            if b.is_file() and os.access(b, os.X_OK):
                bins[b.name] = _exe_sha256(b)
    tools = {}
    for t in PATH_TOOLS:
        w = _sh.which(t, path=env.get("PATH"))
        tools[t] = _exe_sha256(Path(w)) if w else None
    return {
        "necroflow": str(nf.resolve()) if nf.exists() else str(nf),
        "necroflow_sha256": _exe_sha256(nf) if nf.is_file() else None,
        "nodes_dir": str(cfg.nodes_dir),
        "timsim_bin": tb,
        "timsim_binaries": bins,
        "path_tools": tools,
        "env": dict(sorted(cfg.env.items())),
        "path_prepend": list(cfg.path_prepend),
    }


def token_of(plan: dict) -> str:
    keys = ("server_version", "preset_id", "preset_sha256", "replicates", "include_search", "requests",
            "assets", "flow", "flow_sha256", "jobs", "execution")
    return "plan-" + hashlib.sha256(json.dumps({k: plan[k] for k in keys}, sort_keys=True).encode()).hexdigest()[:32]


def write_job_tomls(directory: Path, plan: dict) -> list[Path]:
    out = []
    for j in plan["jobs"]:
        p = directory / f"{j['label']}.toml"
        p.write_text(j["toml"], encoding="utf-8")
        out.append(p)
    return out


def necroflow_outputs(cfg: ServerConfig, tomls: list[Path], nodes_dir: Path, results_dir: Path,
                      cwd: Path) -> dict:
    """`necroflow outputs --json`: build every job's pipeline (the flow's job() contract runs) and list
    the requested outputs, without executing a rule."""
    cmd = [cfg.necroflow, "outputs", "--json", "--nodes-dir", str(nodes_dir), "--results-dir",
           str(results_dir), *map(str, tomls)]
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=cfg.child_env(), capture_output=True, text=True,
                              timeout=OUTPUTS_TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        raise PlanError(f"necroflow outputs timed out after {OUTPUTS_TIMEOUT_S}s") from e
    except OSError as e:
        raise PlanError(f"cannot run necroflow ({cfg.necroflow}): {e}") from e
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).strip().splitlines()
        raise PlanError("the flow refused this job: " + (msg[-1] if msg else f"exit {proc.returncode}"))
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise PlanError(f"necroflow outputs returned non-JSON output: {e}") from e


def check_with_flow(cfg: ServerConfig, plan: dict) -> list[dict]:
    """Run the flow's job contract on the plan in a throwaway directory; return the expected outputs."""
    with tempfile.TemporaryDirectory(prefix="timsim-mcp-plan-") as d:
        d = Path(d)
        tomls = write_job_tomls(d, plan)
        payload = necroflow_outputs(cfg, tomls, d / "nodes", d / "results", cwd=d)
    expected = []
    for job in payload.get("jobs", []):
        for r in job.get("requested", []):
            expected.append({"job": job["label"], "label": r["label"], "relative_path": r["relative_path"]})
    labels = {j["label"] for j in plan["jobs"]}
    got = {e["job"] for e in expected}
    if got != labels:
        raise PlanError(f"the flow resolved jobs {sorted(got)}, expected {sorted(labels)}")
    for job in labels:
        have = {e["label"] for e in expected if e["job"] == job}
        missing = [r for r in plan["requests"] if r not in have]
        if missing:
            raise PlanError(f"{job}: the flow does not produce requested output(s) {missing}")
    return expected
