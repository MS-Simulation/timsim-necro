"""The service behind the MCP tools: planning, admission control, the job lifecycle and its supervisor.

One heavy job runs at a time (MCP_PLAN.md principle 4); `max_queued` more may wait. Disk is reserved
transactionally at submit and re-checked at dispatch; RAM is checked at dispatch (principle 5). While a
job runs, the supervisor watches free disk and cancels it before the reserve is used.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .assets import AssetError, AssetRegistry
from .config import ServerConfig
from .planning import PlanError, check_with_flow, compose, token_of, write_job_tomls
from .presets import Preset, load_presets
from .store import ACTIVE, TERMINAL, Store

LOG_TAIL_BYTES = 4096
RETRY_QUEUED_S = 30
RETRY_RUNNING_S = 60


class ServiceError(ValueError):
    """A refusal with an actionable message; surfaced to the client as a tool error."""


# -- process identity -----------------------------------------------------------------------------------

def proc_start_ticks(pid: int) -> int | None:
    """Field 22 of /proc/<pid>/stat: start time in clock ticks since boot. With the PID it identifies a
    process across server restarts (a PID alone can be reused)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    fields = stat[stat.rfind(")") + 2:].split()
    if fields[0] == "Z":      # a zombie has exited
        return None
    return int(fields[19])


def alive(pid: int | None, ticks: int | None) -> bool:
    return pid is not None and ticks is not None and proc_start_ticks(pid) == ticks


def mem_available() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def disk_free(path: Path) -> int:
    path.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(path).free


class Service:
    def __init__(self, cfg: ServerConfig):
        self.cfg = cfg
        cfg.jobs_dir.mkdir(parents=True, exist_ok=True)
        cfg.nodes_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(cfg.db_path)
        self.registry = AssetRegistry(cfg)
        self.presets: dict[str, Preset] = load_presets(cfg.presets_dir)
        self._children: dict[str, subprocess.Popen] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tick_lock = threading.Lock()
        self.reconcile()

    # -- discovery ----------------------------------------------------------------------------------------

    def preset(self, preset_id: str) -> Preset:
        if preset_id not in self.presets:
            raise ServiceError(f"unknown preset {preset_id!r}; available: {sorted(self.presets)}")
        return self.presets[preset_id]

    def preset_ready(self, p: Preset) -> tuple[bool, list[str]]:
        problems = []
        for aid in sorted(set(p.assets.values())):
            try:
                self.registry.resolve(aid)
            except AssetError as e:
                problems.append(str(e))
        return not problems, problems

    def capabilities(self) -> dict:
        nf_ok = shutil.which(self.cfg.necroflow) is not None or Path(self.cfg.necroflow).is_file()
        tb = self.cfg.env.get("TIMSIM_BIN")
        presets = []
        for p in self.presets.values():
            ready, problems = self.preset_ready(p)
            presets.append({"id": p.id, "platform": p.platform, "acquisition": p.acquisition,
                            "runnable_here": ready, "problems": problems})
        return {
            "server_version": __version__,
            "permissions": {"run": self.cfg.allow_run, "search": self.cfg.allow_search, "sign": False},
            "necroflow": {"path": self.cfg.necroflow, "found": nf_ok},
            "flow": str(self.cfg.flow),
            "timsim_bin": {"path": tb, "found": bool(tb) and Path(tb).is_dir()},
            "platforms_with_presets": sorted({p.platform for p in self.presets.values()}),
            "presets": presets,
            "resources": {
                "disk_free_gb": round(disk_free(self.cfg.state_dir) / 1024**3, 1),
                "disk_reserve_gb": round(self.cfg.disk_reserve_bytes / 1024**3, 1),
                "ram_available_gb": round(mem_available() / 1024**3, 1),
                "concurrent_jobs": 1,
                "max_queued": self.cfg.max_queued,
            },
            "signing": "never; sign finished artifacts with mzprov (mzprov-mcp)",
        }

    # -- planning -----------------------------------------------------------------------------------------

    def plan(self, preset_id: str, replicates: int, include_search: bool = False) -> dict:
        p = self.preset(preset_id)
        try:
            plan = compose(self.cfg, self.registry, p, replicates, include_search)
            expected = check_with_flow(self.cfg, plan)
        except PlanError as e:
            raise ServiceError(str(e)) from e
        plan["expected_outputs"] = expected
        token = token_of(plan)
        expires = self.store.put_plan(token, plan, self.cfg.plan_ttl_s)
        warnings = []
        lv = p.evidence_levels
        if not lv["validated"]:
            warnings.append("NOT scientifically validated: " + p.evidence["validated"]["record"])
        if not lv["resource_tested"]:
            warnings.append("NOT resource-tested; admission uses conservative bounds: "
                            + p.evidence["resource_tested"]["record"])
        return {
            "plan_token": token,
            "expires_at": expires,
            "preset_id": p.id,
            "replicates": replicates,
            "include_search": include_search,
            "evidence_levels": lv,
            "warnings": warnings,
            "requests": plan["requests"],
            "expected_outputs": expected,
            "budget": {"disk_gb": round(plan["reserved_disk"] / 1024**3, 2),
                       "ram_gb": round(plan["reserved_ram"] / 1024**3, 2)},
            "assets": plan["assets"],
        }

    # -- submission (admission control) ------------------------------------------------------------------

    def submit(self, plan_token: str, idempotency_key: str) -> dict:
        if not self.cfg.allow_run:
            raise ServiceError("this server was started without run permission (--allow-run)")
        if not idempotency_key or len(idempotency_key) > 200:
            raise ServiceError("idempotency_key must be a non-empty string of at most 200 characters")
        got = self.store.get_plan(plan_token)
        if got is None:
            raise ServiceError(f"unknown plan token {plan_token!r}; call plan first")
        plan, expires = got
        # Idempotent replay first: the same key and token return the same job even after the plan expired.
        with self.store.tx() as c:
            prior = self.store.by_idempotency_key(c, idempotency_key)
        if prior is not None:
            if prior["plan_token"] != plan_token:
                raise ServiceError("idempotency_key was already used for a different plan")
            return self._submitted(prior, replay=True)
        if time.time() > expires:
            raise ServiceError("plan expired; call plan again")
        # Bind to complete inputs: re-resolve everything and refuse if anything moved.
        p = self.preset(plan["preset_id"])
        try:
            now = compose(self.cfg, self.registry, p, plan["replicates"], plan["include_search"])
        except PlanError as e:
            raise ServiceError(f"plan no longer resolves: {e}") from e
        if token_of(now) != plan_token:
            changed = [k for k in ("preset_sha256", "assets", "flow_sha256", "jobs", "server_version")
                       if now[k] != plan[k]]
            raise ServiceError(f"inputs changed since planning ({', '.join(changed) or 'plan'}); plan again")
        need = int(plan["reserved_disk"])
        with self.store.tx() as c:
            prior = self.store.by_idempotency_key(c, idempotency_key)   # lost a race with ourselves
            if prior is not None:
                if prior["plan_token"] != plan_token:
                    raise ServiceError("idempotency_key was already used for a different plan")
                return self._submitted(prior, replay=True)
            n_active, reserved, n_queued = self.store.active_reservations(c)
            if n_queued >= self.cfg.max_queued:
                raise ServiceError(f"queue full ({n_queued} queued, max {self.cfg.max_queued}); "
                                   f"retry after {RETRY_QUEUED_S * 4}s")
            free = disk_free(self.cfg.state_dir)
            if free - reserved - need < self.cfg.disk_reserve_bytes:
                raise ServiceError(
                    f"not enough disk: {free / 1024**3:.1f} GB free, {reserved / 1024**3:.1f} GB reserved by "
                    f"active jobs, this job needs {need / 1024**3:.1f} GB, and "
                    f"{self.cfg.disk_reserve_bytes / 1024**3:.1f} GB must stay free")
            job = self.store.insert_job(c, idempotency_key=idempotency_key, plan_token=plan_token,
                                        preset_id=plan["preset_id"], replicates=plan["replicates"],
                                        reserved_disk=need, reserved_ram=int(plan["reserved_ram"]),
                                        jobs_dir=self.cfg.jobs_dir)
        self._prepare(job, plan)
        return self._submitted(self.store.get(job["id"]), replay=False)

    def _submitted(self, job: dict, *, replay: bool) -> dict:
        return {"job_id": job["id"], "state": job["state"], "replayed": replay,
                "retry_after": RETRY_QUEUED_S if job["state"] == "queued" else None}

    def _prepare(self, job: dict, plan: dict) -> None:
        """Write the job directory. Idempotent; a crash before `prepared=1` is redone at startup."""
        d = Path(job["job_dir"])
        d.mkdir(parents=True, exist_ok=True)
        tomls = write_job_tomls(d, plan)
        spec = {
            "job_id": job["id"],
            "necroflow": self.cfg.necroflow,
            "nodes_dir": str(self.cfg.nodes_dir),
            "tomls": [str(t) for t in tomls],
            # Only the operator's overrides go to disk, never this process's whole environment.
            "env_set": dict(self.cfg.env),
            "path_prepend": list(self.cfg.path_prepend),
            "plan_token": job["plan_token"],
        }
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps(spec, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, d / "job.json")
        (d / "plan.json").write_text(json.dumps(plan, indent=2, sort_keys=True), encoding="utf-8")
        self.store.update(job["id"], prepared=1)

    # -- supervisor -----------------------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="timsim-mcp-supervisor", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
        self.store.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:  # the supervisor must survive anything one tick throws
                print(f"timsim-mcp supervisor: {e!r}", file=sys.stderr)
            self._stop.wait(self.cfg.tick_s)

    def reconcile(self) -> None:
        """Startup: re-prepare half-submitted jobs, adopt surviving workers, mark lost ones interrupted."""
        for job in self.store.list(states=("queued",), limit=10_000):
            if not job["prepared"]:
                got = self.store.get_plan(job["plan_token"])
                if got is None:
                    self.store.transition(job["id"], ("queued",), "failed", exit_reason="plan missing")
                else:
                    self._prepare(job, got[0])
        for job in self.store.list(states=("running",), limit=10_000):
            self._check_running(job)

    def tick(self) -> None:
        with self._tick_lock:
            for jid, ch in list(self._children.items()):
                if ch.poll() is not None:          # reap our children so they don't linger as zombies
                    self._children.pop(jid, None)
            running = self.store.list(states=("running",), limit=100)
            for job in running:
                self._check_running(job)
            if not self.store.list(states=("running",), limit=1):
                self._dispatch_next()

    def _check_running(self, job: dict) -> None:
        d = Path(job["job_dir"])
        ex = d / "exit.json"
        if ex.exists():
            res = json.loads(ex.read_text(encoding="utf-8"))
            state = res["status"] if res["status"] in TERMINAL else "failed"
            if job["cancel_requested"]:
                state = "cancelled" if state != "succeeded" else state
            self.store.transition(job["id"], ("running",), state, exit_code=res.get("exit_code"),
                                  exit_reason=res.get("reason", ""),
                                  artifacts_json=json.dumps(res.get("artifacts", [])))
            return
        if not alive(job["worker_pid"], job["worker_start_ticks"]):
            if job["cancel_requested"]:
                self.store.transition(job["id"], ("running",), "cancelled", exit_reason="killed on cancel")
            else:
                self.store.transition(job["id"], ("running",), "interrupted",
                                      exit_reason="worker vanished without an exit record (crash or reboot); "
                                                  "partial outputs kept in staging/; resubmit to resume from "
                                                  "the cache")
            return
        # Still running: enforce cancel escalation and the disk reserve.
        if job["cancel_requested"]:
            if job["kill_sent"] is None and time.time() - job["cancel_requested"] > self.cfg.kill_grace_s:
                self._signal(job, signal.SIGKILL)
                self.store.update(job["id"], kill_sent=time.time())
            return
        free = disk_free(self.cfg.state_dir)
        if free < self.cfg.disk_reserve_bytes:
            self.store.update(job["id"], note=f"stopped: free disk {free / 1024**3:.1f} GB fell below the "
                                              f"{self.cfg.disk_reserve_bytes / 1024**3:.1f} GB reserve")
            self._request_cancel(job)

    def _dispatch_next(self) -> None:
        queued = [j for j in reversed(self.store.list(states=("queued",), limit=10_000)) if j["prepared"]]
        if not queued:
            return
        job = queued[0]                     # oldest first
        free = disk_free(self.cfg.state_dir)
        with self.store.tx() as c:
            _, reserved, _ = self.store.active_reservations(c)
        others = reserved - job["reserved_disk"]
        if free - others - job["reserved_disk"] < self.cfg.disk_reserve_bytes:
            self.store.update(job["id"], note="waiting: not enough free disk at dispatch")
            return
        if mem_available() < job["reserved_ram"]:
            self.store.update(job["id"], note="waiting: not enough available RAM at dispatch")
            return
        d = Path(job["job_dir"])
        for stale in ("exit.json", "heartbeat"):
            (d / stale).unlink(missing_ok=True)
        log = open(d / "runner.log", "ab")
        try:
            ch = subprocess.Popen([sys.executable, "-m", "timsim_mcp.runner", str(d)], cwd=d,
                                  stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                  env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
        finally:
            log.close()
        ticks = None
        for _ in range(50):
            ticks = proc_start_ticks(ch.pid)
            if ticks is not None:
                break
            time.sleep(0.01)
        if not self.store.transition(job["id"], ("queued",), "running", started=time.time(), worker_pid=ch.pid,
                                     worker_start_ticks=ticks, note=None):
            os.killpg(ch.pid, signal.SIGKILL)      # cancelled between our read and the launch
            ch.wait()
            return
        self._children[job["id"]] = ch

    def _signal(self, job: dict, sig: int) -> None:
        if alive(job["worker_pid"], job["worker_start_ticks"]):
            try:
                os.killpg(job["worker_pid"], sig)   # the runner leads its own process group
            except ProcessLookupError:
                pass

    def _request_cancel(self, job: dict) -> None:
        self.store.update(job["id"], cancel_requested=time.time())
        self._signal(job, signal.SIGTERM)

    # -- client operations ------------------------------------------------------------------------------

    def _job(self, job_id: str) -> dict:
        job = self.store.get(job_id)
        if job is None:
            raise ServiceError(f"unknown job {job_id!r}; list_jobs shows the known ones")
        return job

    def cancel(self, job_id: str) -> dict:
        if not self.cfg.allow_run:
            raise ServiceError("this server was started without run permission (--allow-run)")
        job = self._job(job_id)
        if job["state"] == "queued" and self.store.transition(job_id, ("queued",), "cancelled",
                                                                exit_reason="cancelled before start"):
            return {"job_id": job_id, "state": "cancelled"}
        job = self._job(job_id)
        if job["state"] == "running":
            if not job["cancel_requested"]:
                self._request_cancel(job)
            return {"job_id": job_id, "state": "running", "cancel_requested": True,
                    "retry_after": int(self.cfg.kill_grace_s) + 5}
        return {"job_id": job_id, "state": job["state"], "note": "already finished; nothing to cancel"}

    def status(self, job_id: str) -> dict:
        job = self._job(job_id)
        d = Path(job["job_dir"])
        hb_age = None
        try:
            hb_age = round(time.time() - float((d / "heartbeat").read_text().strip()), 1)
        except (OSError, ValueError):
            pass
        out = {
            "job_id": job["id"], "state": job["state"], "preset_id": job["preset_id"],
            "replicates": job["replicates"], "created": job["created"], "started": job["started"],
            "finished": job["finished"], "heartbeat_age_s": hb_age, "exit_code": job["exit_code"],
            "reason": job["exit_reason"], "note": job["note"],
            "cancel_requested": bool(job["cancel_requested"]),
            "stage": _last_stage(d / "necroflow.log"),
            "log_tail": _tail(d / "necroflow.log", LOG_TAIL_BYTES),
            "retry_after": {"queued": RETRY_QUEUED_S, "running": RETRY_RUNNING_S}.get(job["state"]),
        }
        if job["state"] == "running" and hb_age is not None and hb_age > self.cfg.heartbeat_stale_s:
            out["warning"] = f"no heartbeat for {hb_age:.0f}s"
        return out

    def list_jobs(self, state: str | None = None, limit: int = 20) -> list[dict]:
        if state is not None and state not in (*ACTIVE, *TERMINAL):
            raise ServiceError(f"state must be one of {[*ACTIVE, *TERMINAL]}")
        limit = max(1, min(int(limit), 200))
        return [{"job_id": j["id"], "state": j["state"], "preset_id": j["preset_id"],
                 "replicates": j["replicates"], "created": j["created"], "finished": j["finished"],
                 "idempotency_key": j["idempotency_key"]}
                for j in self.store.list(states=(state,) if state else None, limit=limit)]

    def results(self, job_id: str) -> dict:
        job = self._job(job_id)
        d = Path(job["job_dir"])
        if job["state"] == "succeeded":
            root = d / "results"
            complete = True
        elif job["state"] in ("failed", "cancelled", "interrupted"):
            root = d / "staging"
            complete = False
        else:
            raise ServiceError(f"job is {job['state']}; results exist once it has finished "
                               f"(retry after {RETRY_RUNNING_S}s)")
        arts = json.loads(job["artifacts_json"] or "[]")
        return {
            "job_id": job_id, "state": job["state"], "complete": complete,
            "server_root": str(root),
            "note": ("paths are relative to server_root, on the server's filesystem; artifacts are not "
                     "copied into this response") if complete else
                    ("INCOMPLETE: the job did not succeed; whatever necroflow published is in server_root "
                     "and is not integrity-checked"),
            "artifacts": arts,
            "sign_with": "mzprov sign <server_root>/<artifact path> (signing is not done by this server)",
        }


def _tail(p: Path, n: int) -> str:
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _last_stage(p: Path) -> str | None:
    for line in reversed(_tail(p, LOG_TAIL_BYTES).splitlines()):
        s = line.strip()
        if s:
            return s[:200]
    return None
