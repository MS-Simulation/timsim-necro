"""The service behind the MCP tools: planning, admission control, the job lifecycle and its supervisor.

One heavy job runs at a time (MCP_PLAN.md principle 4); `max_queued` more may wait. Disk is reserved
transactionally at submit and re-checked at dispatch; RAM is checked at dispatch (principle 5). While a
job runs, the supervisor watches free disk and cancels it before the reserve is used.
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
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


def group_members(pgid: int | None) -> list[int]:
    """Live processes of the worker's process group. The runner is started with start_new_session, so it
    leads a session and group whose IDs equal its PID; requiring both IDs to match keeps an unrelated
    group from being targeted after PID reuse. Zombies are excluded."""
    if not pgid:
        return []
    out = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            stat = (d / "stat").read_text()
        except OSError:
            continue
        f = stat[stat.rfind(")") + 2:].split()
        if f[0] != "Z" and int(f[2]) == pgid and int(f[3]) == pgid:
            out.append(int(d.name))
    return out


def mem_available() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def _runner_env() -> dict:
    """The worker needs this package importable, so its source directory is PREPENDED to PYTHONPATH. The
    original value travels in TIMSIM_MCP_ORIG_PYTHONPATH and the runner restores it for necroflow, so the
    flow runs with exactly the environment the plan was checked in."""
    env = dict(os.environ)
    orig = env.get("PYTHONPATH")
    mine = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = mine + (os.pathsep + orig if orig else "")
    env["TIMSIM_MCP_ORIG_PYTHONPATH_SET"] = "1" if orig is not None else "0"
    env["TIMSIM_MCP_ORIG_PYTHONPATH"] = orig or ""
    return env


def disk_free(path: Path) -> int:
    path.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(path).free


LAUNCH_GRACE_S = 30.0
UNPREPARED_GRACE_S = 30.0


class Service:
    def __init__(self, cfg: ServerConfig):
        self.cfg = cfg
        cfg.jobs_dir.mkdir(parents=True, exist_ok=True)
        cfg.nodes_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(cfg.db_path)
        self.registry = AssetRegistry(cfg)
        self._children: dict[str, subprocess.Popen] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tick_lock = threading.Lock()
        self._sup_lock = None
        if self._acquire_supervisor():
            self.reconcile()

    @property
    def presets(self) -> dict[str, Preset]:
        """Read from disk on every use, so an edited preset file is what plan and submit see (and a plan
        made from the old file no longer matches its token)."""
        return load_presets(self.cfg.presets_dir)

    # -- the single supervisor ------------------------------------------------------------------------
    # Several server processes may share one state directory (e.g. one stdio server per client). Only the
    # holder of state_dir/supervisor.lock reconciles and dispatches; the others serve tools and enqueue.
    # If the holder exits, the next tick of another server takes over.

    def _acquire_supervisor(self) -> bool:
        if self._sup_lock is not None:
            return True
        if not self.cfg.allow_run:
            return False      # a read-only server never supervises, so it can't hold the lock from one that can
        f = open(self.cfg.state_dir / "supervisor.lock", "a")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.close()
            return False
        self._sup_lock = f
        return True

    def _release_supervisor(self) -> None:
        if self._sup_lock is not None:
            self._sup_lock.close()
            self._sup_lock = None

    @property
    def supervising(self) -> bool:
        return self._sup_lock is not None

    def filesystems(self) -> list[Path]:
        """Every filesystem a job writes to: the job directories and necroflow's node store, which holds
        the large outputs (results are links into it). One entry per device."""
        seen, out = set(), []
        for p in (self.cfg.state_dir, self.cfg.nodes_dir):
            p.mkdir(parents=True, exist_ok=True)
            dev = p.stat().st_dev
            if dev not in seen:
                seen.add(dev)
                out.append(p)
        return out

    def disk_shortfall(self, others_reserved: int, need: int) -> str | None:
        """Why `need` more bytes do not fit on some job filesystem above the reserve, or None if they do."""
        for fs in self.filesystems():
            free = disk_free(fs)
            if free - others_reserved - need < self.cfg.disk_reserve_bytes:
                return (f"not enough disk on {fs}: {free / 1024**3:.1f} GB free, {others_reserved / 1024**3:.1f} GB "
                        f"reserved by active jobs, this job needs {need / 1024**3:.1f} GB, and "
                        f"{self.cfg.disk_reserve_bytes / 1024**3:.1f} GB must stay free")
        return None

    # -- discovery ----------------------------------------------------------------------------------------

    def preset(self, preset_id: str) -> Preset:
        presets = self.presets
        if preset_id not in presets:
            raise ServiceError(f"unknown preset {preset_id!r}; available: {sorted(presets)}")
        return presets[preset_id]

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
        all_presets = self.presets
        for p in all_presets.values():
            ready, problems = self.preset_ready(p)
            presets.append({"id": p.id, "platform": p.platform, "acquisition": p.acquisition,
                            "runnable_here": ready, "problems": problems})
        return {
            "server_version": __version__,
            "permissions": {"run": self.cfg.allow_run, "search": self.cfg.allow_search, "sign": False},
            "necroflow": {"path": self.cfg.necroflow, "found": nf_ok},
            "flow": str(self.cfg.flow),
            "timsim_bin": {"path": tb, "found": bool(tb) and Path(tb).is_dir()},
            "platforms_with_presets": sorted({p.platform for p in all_presets.values()}),
            "supervising": self.supervising,
            "presets": presets,
            "resources": {
                "disk_free_gb": {str(fs): round(disk_free(fs) / 1024**3, 1) for fs in self.filesystems()},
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
        self.verify_plan(plan, plan_token, when="since planning")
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
            short = self.disk_shortfall(reserved, need)
            if short:
                raise ServiceError(short)
            job = self.store.insert_job(c, idempotency_key=idempotency_key, plan_token=plan_token,
                                        preset_id=plan["preset_id"], replicates=plan["replicates"],
                                        reserved_disk=need, reserved_ram=int(plan["reserved_ram"]),
                                        jobs_dir=self.cfg.jobs_dir)
        self._prepare(job, plan)
        return self._submitted(self.store.get(job["id"]), replay=False)

    def verify_plan(self, plan: dict, plan_token: str, *, when: str) -> None:
        """Re-resolve everything the plan was made from and refuse if anything moved (MCP_PLAN.md
        principle 7). Used at submit and again at dispatch, since a job may wait in the queue."""
        try:
            p = self.preset(plan["preset_id"])
            now = compose(self.cfg, self.registry, p, plan["replicates"], plan["include_search"])
        except (PlanError, ServiceError) as e:
            raise ServiceError(f"plan no longer resolves: {e}") from e
        if token_of(now) != plan_token:
            changed = [k for k in ("preset_sha256", "assets", "flow_sha256", "jobs", "execution",
                                   "server_version") if now.get(k) != plan.get(k)]
            raise ServiceError(f"inputs changed {when} ({', '.join(changed) or 'plan'}); plan again")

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
        try:
            while not self._stop.is_set():
                try:
                    self.tick()
                except Exception as e:  # the supervisor must survive anything one tick throws
                    print(f"timsim-mcp supervisor: {e!r}", file=sys.stderr)
                self._stop.wait(self.cfg.tick_s)
        finally:
            self._release_supervisor()

    def reconcile(self) -> None:
        """Startup: re-prepare half-submitted jobs, adopt surviving workers, mark lost ones interrupted."""
        self._recover_unprepared(min_age_s=0.0)
        for job in self.store.list(states=("running",), limit=10_000):
            self._check_running(job)

    def _recover_unprepared(self, min_age_s: float) -> None:
        """Re-prepare queued jobs whose submitter died between the INSERT and writing the job directory.
        Run at startup and on every tick (a submitter in ANOTHER server process may die while this one
        supervises). min_age_s leaves a live submitter time to finish; preparing is idempotent anyway."""
        now = time.time()
        for job in self.store.list(states=("queued",), limit=10_000):
            if job["prepared"] or now - job["created"] < min_age_s:
                continue
            got = self.store.get_plan(job["plan_token"])
            if got is None:
                self.store.transition(job["id"], ("queued",), "failed", exit_reason="plan missing")
            else:
                self._prepare(job, got[0])

    def tick(self) -> None:
        if not self.supervising:
            if not self._acquire_supervisor():
                return                     # another server process supervises this state directory
            self.reconcile()
        with self._tick_lock:
            for jid, ch in list(self._children.items()):
                if ch.poll() is not None:          # reap our children so they don't linger as zombies
                    self._children.pop(jid, None)
            for job in self.store.list(states=("running",), limit=100):
                self._check_running(job)
            self._recover_unprepared(min_age_s=UNPREPARED_GRACE_S)
            if not self.store.list(states=("running",), limit=1):
                self._dispatch_next()

    def _finish(self, job: dict, state: str, **fields) -> None:
        """Make a running job terminal, but only once its whole process group is gone: a job whose
        descendants still run keeps its reservation and blocks the next dispatch."""
        survivors = group_members(job["worker_pid"])
        if survivors:
            now = time.time()
            if job["kill_sent"] is None:
                self._killpg(job, signal.SIGTERM)
                self.store.update(job["id"], kill_sent=now,
                                  note=f"worker gone; terminating {len(survivors)} surviving process(es)")
            elif now - job["kill_sent"] > self.cfg.kill_grace_s:
                self._killpg(job, signal.SIGKILL)
            return
        self.store.transition(job["id"], ("running",), state, **fields)

    def _check_running(self, job: dict) -> None:
        d = Path(job["job_dir"])
        if job["worker_pid"] is None:
            # Launch intent is recorded before the worker starts; the worker records its identity first thing.
            try:
                w = json.loads((d / "worker.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                w = None
            if w and w.get("token") == job["launch_token"]:
                self.store.update(job["id"], worker_pid=w["pid"], worker_start_ticks=w["ticks"])
                job = self.store.get(job["id"])
            elif time.time() - (job["started"] or 0) < LAUNCH_GRACE_S:
                return
            else:
                self.store.transition(job["id"], ("running",), "interrupted",
                                      exit_reason="the worker never started (server stopped during launch); "
                                                  "resubmit to run it")
                return
        ex = d / "exit.json"
        res = None
        if ex.exists():
            res = json.loads(ex.read_text(encoding="utf-8"))
            if res.get("token") != job["launch_token"]:
                res = None                         # a record from an earlier launch of this directory
        if res is not None:
            state = res["status"] if res["status"] in TERMINAL else "failed"
            if job["cancel_requested"] and state != "succeeded":
                state = "cancelled"
            self._finish(job, state, exit_code=res.get("exit_code"), exit_reason=res.get("reason", ""),
                         artifacts_json=json.dumps(res.get("artifacts", [])))
            return
        if not alive(job["worker_pid"], job["worker_start_ticks"]):
            if job["cancel_requested"]:
                self._finish(job, "cancelled", exit_reason="killed on cancel")
            else:
                self._finish(job, "interrupted",
                             exit_reason="worker vanished without an exit record (crash, OOM kill or reboot); "
                                         "partial outputs kept in staging/; resubmit to resume from the cache")
            return
        # Still running: enforce cancel escalation and the disk reserve.
        if job["cancel_requested"]:
            if job["kill_sent"] is None and time.time() - job["cancel_requested"] > self.cfg.kill_grace_s:
                self._killpg(job, signal.SIGKILL)
                self.store.update(job["id"], kill_sent=time.time())
            return
        for fs in self.filesystems():
            free = disk_free(fs)
            if free < self.cfg.disk_reserve_bytes:
                self.store.update(job["id"], note=f"stopped: free disk on {fs} ({free / 1024**3:.1f} GB) fell below "
                                                  f"the {self.cfg.disk_reserve_bytes / 1024**3:.1f} GB reserve")
                self._request_cancel(job)
                return

    def _dispatch_next(self) -> None:
        if not self.cfg.allow_run:
            return          # a server started without run permission never starts work, even work queued earlier
        queued = [j for j in reversed(self.store.list(states=("queued",), limit=10_000)) if j["prepared"]]
        if not queued:
            return
        job = queued[0]                     # oldest first
        got = self.store.get_plan(job["plan_token"])
        if got is None:
            self.store.transition(job["id"], ("queued",), "failed", exit_reason="plan record missing")
            return
        try:
            self.verify_plan(got[0], job["plan_token"], when="while the job was queued")
        except ServiceError as e:
            self.store.transition(job["id"], ("queued",), "failed", exit_reason=str(e))
            return
        if got[0].get("include_search") and not self.cfg.allow_search:
            self.store.update(job["id"], note="waiting: this job includes search, and the server was started "
                                              "without --allow-search")
            return
        with self.store.tx() as c:
            _, reserved, _ = self.store.active_reservations(c)
        short = self.disk_shortfall(reserved - job["reserved_disk"], job["reserved_disk"])
        if short:
            self.store.update(job["id"], note="waiting: " + short)
            return
        if mem_available() < job["reserved_ram"]:
            self.store.update(job["id"], note="waiting: not enough available RAM at dispatch")
            return
        d = Path(job["job_dir"])
        for stale in ("exit.json", "heartbeat", "worker.json"):
            (d / stale).unlink(missing_ok=True)
        token = uuid.uuid4().hex
        # Durable launch intent first: if we die after Popen, restart finds a running job with this token and
        # adopts the worker through worker.json instead of launching a second one.
        if not self.store.claim(job["id"], started=time.time(), launch_token=token):
            return                          # cancelled, or another job started, between our read and now
        log = open(d / "runner.log", "ab")
        try:
            ch = subprocess.Popen([sys.executable, "-m", "timsim_mcp.runner", str(d), token], cwd=d,
                                  stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                  env=_runner_env())
        except (OSError, ValueError) as e:   # e.g. a missing interpreter, or an invalid environment value
            self.store.transition(job["id"], ("running",), "failed", exit_reason=f"could not start worker: {e}")
            return
        finally:
            log.close()
        self._children[job["id"]] = ch
        ticks = None
        for _ in range(100):
            ticks = proc_start_ticks(ch.pid)
            if ticks is not None:
                break
            time.sleep(0.01)
        self.store.update(job["id"], worker_pid=ch.pid, worker_start_ticks=ticks)

    def _killpg(self, job: dict, sig: int) -> None:
        """Signal the worker's whole process group, whether or not its leader is still alive."""
        if group_members(job["worker_pid"]):
            try:
                os.killpg(job["worker_pid"], sig)
            except ProcessLookupError:
                pass

    def _request_cancel(self, job: dict) -> None:
        self.store.update(job["id"], cancel_requested=time.time())
        self._killpg(job, signal.SIGTERM)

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
