"""The supervised worker: `python -m timsim_mcp.runner <job_dir>`.

The server starts it in its own session (process group), so a cancel can signal the whole tree. It
outlives the server: if the server restarts, it finds the runner by PID and start time, and the
runner's own files say how the job ended. It:

1. touches `heartbeat` every few seconds;
2. runs `necroflow run` with the job's TOMLs, writing results into `staging/`;
3. on exit 0, checks every requested output with `necroflow outputs --json` and builds an artifact
   manifest; only then renames `staging/` to `results/` (publish after integrity checks);
4. writes `exit.json` atomically, as its last act.

A failed or interrupted job keeps `staging/` as an incomplete result. necroflow's node store is
content-addressed, so a re-submitted plan reuses every stage that finished.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HEARTBEAT_S = 5.0
HASH_LIMIT = 256 * 1024**2   # hash files up to this size; record size only above it (e.g. analysis.tdf_bin)


def atomic_write_json(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest_entry(path: Path, rel_to: Path) -> dict:
    """One requested output: a file, or a directory (a Bruker .d) listed file by file."""
    def one(f: Path) -> dict:
        st = f.stat()
        e = {"path": f.relative_to(rel_to).as_posix(), "bytes": st.st_size}
        e["sha256" if st.st_size <= HASH_LIMIT else "sha256_skipped"] = (
            _sha256(f) if st.st_size <= HASH_LIMIT else "larger than hash limit")
        return e
    if path.is_dir():
        files = sorted(f for f in path.rglob("*") if f.is_file())
        return {"kind": "directory", "files": [one(f) for f in files],
                "bytes": sum(f.stat().st_size for f in files)}
    return {"kind": "file", **one(path)}


def child_env(job: dict) -> dict:
    env = dict(os.environ)
    # Undo the server's PYTHONPATH prepend (see service._runner_env): necroflow gets the original.
    was_set = env.pop("TIMSIM_MCP_ORIG_PYTHONPATH_SET", None)
    orig = env.pop("TIMSIM_MCP_ORIG_PYTHONPATH", "")
    if was_set == "1":
        env["PYTHONPATH"] = orig
    elif was_set == "0":
        env.pop("PYTHONPATH", None)
    env.update(job.get("env_set", {}))
    if job.get("path_prepend"):
        env["PATH"] = os.pathsep.join([*job["path_prepend"], env.get("PATH", "")])
    return env


def verify(job: dict, job_dir: Path) -> tuple[bool, str, list[dict]]:
    staging = job_dir / "staging"
    cmd = [job["necroflow"], "outputs", "--json", "--nodes-dir", job["nodes_dir"], "--results-dir",
           str(staging), *job["tomls"]]
    proc = subprocess.run(cmd, cwd=job_dir, env=child_env(job), capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        return False, "integrity: necroflow outputs failed: " + (proc.stderr.strip()[-500:] or "?"), []
    payload = json.loads(proc.stdout)
    artifacts, missing = [], []
    for j in payload.get("jobs", []):
        for r in j.get("requested", []):
            p = Path(r["result_path"])
            empty = p.is_dir() and not any(p.iterdir())
            if not p.exists() or empty or (p.is_file() and p.stat().st_size == 0):
                missing.append(f"{j['label']}/{r['label']}")
                continue
            artifacts.append({"job": j["label"], "label": r["label"], **manifest_entry(p, staging)})
    if missing:
        return False, f"integrity: requested output(s) missing or empty: {missing}", artifacts
    return True, "", artifacts


def _own_start_ticks() -> int:
    stat = Path("/proc/self/stat").read_text()
    return int(stat[stat.rfind(")") + 2:].split()[19])


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    job_dir = Path(argv[0]).resolve()
    token = argv[1] if len(argv) > 1 else ""
    # Fence: one worker per job directory, ever at a time. A second launch exits before touching anything.
    lock = open(job_dir / "worker.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another worker holds this job directory; exiting", file=sys.stderr)
        return 75
    # Identity first, so a server that restarts mid-launch can adopt this worker.
    atomic_write_json(job_dir / "worker.json", {"pid": os.getpid(), "ticks": _own_start_ticks(), "token": token})
    job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    hb = job_dir / "heartbeat"
    stop = threading.Event()

    def beat():
        while not stop.is_set():
            hb.write_text(f"{time.time()}\n")
            stop.wait(HEARTBEAT_S)

    threading.Thread(target=beat, daemon=True).start()
    cmd = [job["necroflow"], "run", "--nodes-dir", job["nodes_dir"], "--results-dir",
           str(job_dir / "staging"), *job.get("run_args", []), *job["tomls"]]
    terminated = {"sig": None}
    with open(job_dir / "necroflow.log", "ab") as log:
        child = subprocess.Popen(cmd, cwd=job_dir, env=child_env(job), stdout=log, stderr=subprocess.STDOUT,
                                 pass_fds=())   # the lock stays with this process only

        def on_term(signum, _frame):
            terminated["sig"] = signum
            try:
                child.send_signal(signum)
            except ProcessLookupError:
                pass

        signal.signal(signal.SIGTERM, on_term)
        signal.signal(signal.SIGINT, on_term)
        code = child.wait()
    result = {"exit_code": code, "finished": time.time(), "artifacts": [], "token": token}
    if terminated["sig"] is not None:
        result.update(status="cancelled", reason=f"terminated by signal {terminated['sig']}")
    elif code != 0:
        result.update(status="failed", reason=f"necroflow run exited {code} (see necroflow.log)")
    else:
        try:
            ok, why, artifacts = verify(job, job_dir)
        except Exception as e:  # verification must never leave the job without an exit record
            ok, why, artifacts = False, f"integrity: verification crashed: {e}", []
        if ok and terminated["sig"] is not None:
            # Cancelled while verifying: keep the outputs as incomplete, never publish them.
            result.update(status="cancelled", reason=f"terminated by signal {terminated['sig']} during verification",
                          artifacts=artifacts)
        elif ok:
            os.replace(job_dir / "staging", job_dir / "results")
            for a in artifacts:
                a["root"] = "results"
            result.update(status="succeeded", reason="", artifacts=artifacts)
        else:
            result.update(status="failed", reason=why, artifacts=artifacts)
    stop.set()
    atomic_write_json(job_dir / "exit.json", result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
