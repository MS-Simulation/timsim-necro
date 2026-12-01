"""Durable job lifecycle and its fault cases (MCP_PLAN.md principles 4-5)."""
import json
import os
import shutil
import signal
import time
from pathlib import Path

import pytest

from timsim_mcp import service as service_mod
from timsim_mcp.service import ServiceError, alive

from conftest import PRESET, wait_for


def state(svc, jid):
    return svc.store.get(jid)["state"]


def worker_pid(svc, jid):
    """The worker PID, once recorded (the job is `running` a moment before its PID is)."""
    return wait_for(lambda: svc.store.get(jid)["worker_pid"])


def submit(svc, key="k1", replicates=1):
    tok = svc.plan(PRESET, replicates)["plan_token"]
    return svc.submit(tok, key)["job_id"]


def test_success_publishes_checked_artifacts(make_service):
    svc = make_service(start=True)
    jid = submit(svc, replicates=2)
    wait_for(lambda: state(svc, jid) == "succeeded")
    res = svc.results(jid)
    assert res["complete"] is True
    root = Path(res["server_root"])
    assert root.name == "results" and not (root.parent / "staging").exists()
    labels = {(a["job"], a["label"]) for a in res["artifacts"]}
    assert labels == {("rep1", "raw"), ("rep1", "truth"), ("rep2", "raw"), ("rep2", "truth")}
    d = next(a for a in res["artifacts"] if a["label"] == "raw")
    assert d["kind"] == "directory" and all("sha256" in f for f in d["files"])
    assert all((root / f["path"]).is_file() for a in res["artifacts"] if a["kind"] == "directory"
               for f in a["files"])


def test_failed_run_keeps_partial_outputs_as_incomplete(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "fail")
    svc = make_service(start=True)
    jid = submit(svc)
    wait_for(lambda: state(svc, jid) == "failed")
    st = svc.status(jid)
    assert st["exit_code"] == 3 and "exited 3" in st["reason"]
    assert svc.results(jid)["complete"] is False


def test_missing_output_fails_integrity_and_is_not_published(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "missing")
    svc = make_service(start=True)
    jid = submit(svc)
    wait_for(lambda: state(svc, jid) == "failed")
    job = svc.store.get(jid)
    assert "integrity" in job["exit_reason"] and "rep1/truth" in job["exit_reason"]
    assert not (Path(job["job_dir"]) / "results").exists()


def test_idempotent_submit(make_service):
    svc = make_service()
    tok = svc.plan(PRESET, 1)["plan_token"]
    a = svc.submit(tok, "same")
    b = svc.submit(tok, "same")
    assert a["job_id"] == b["job_id"] and b["replayed"] is True
    tok2 = svc.plan(PRESET, 2)["plan_token"]
    with pytest.raises(ServiceError, match="different plan"):
        svc.submit(tok2, "same")


def test_submit_refuses_changed_inputs(make_service, assets_root):
    svc = make_service()
    tok = svc.plan(PRESET, 1)["plan_token"]
    (assets_root / "hela.fasta").write_text(">changed\nK\n")
    with pytest.raises(ServiceError, match="inputs changed since planning"):
        svc.submit(tok, "k")


def test_submit_needs_run_permission(make_service):
    svc = make_service(allow_run=False)
    tok = svc.plan(PRESET, 1)["plan_token"]
    with pytest.raises(ServiceError, match="without run permission"):
        svc.submit(tok, "k")


def test_queue_is_bounded(make_service):
    svc = make_service(max_queued=1)          # supervisor not started: jobs stay queued
    submit(svc, "a")
    with pytest.raises(ServiceError, match="queue full"):
        submit(svc, "b")


def test_disk_admission_counts_reservations(make_service, monkeypatch):
    svc = make_service()
    per_job = svc.presets[PRESET].disk_bytes(1)
    # Room for exactly one job above the reserve.
    monkeypatch.setattr(service_mod, "disk_free", lambda _p: svc.cfg.disk_reserve_bytes + per_job + 1)
    submit(svc, "a")
    with pytest.raises(ServiceError, match="not enough disk"):
        submit(svc, "b")


def test_cancel_queued(make_service):
    svc = make_service()
    jid = submit(svc)
    assert svc.cancel(jid)["state"] == "cancelled"
    assert svc.cancel(jid)["note"].startswith("already finished")


def test_cancel_running_kills_the_process_tree(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "sleep")
    svc = make_service(start=True)
    jid = submit(svc)
    wait_for(lambda: state(svc, jid) == "running")
    job_dir = Path(svc.store.get(jid)["job_dir"])
    gc_pid = int(wait_for(lambda: (job_dir / "grandchild.pid").exists() and
                          (job_dir / "grandchild.pid").read_text()))
    svc.cancel(jid)
    wait_for(lambda: state(svc, jid) == "cancelled")
    wait_for(lambda: not Path(f"/proc/{gc_pid}").exists() or
             Path(f"/proc/{gc_pid}/stat").read_text().split(") ")[1].startswith("Z"))
    assert svc.results(jid)["complete"] is False


def test_server_restart_adopts_a_running_worker(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "sleep")
    monkeypatch.setenv("FAKE_NF_SLEEP", "1.5")
    a = make_service(start=True)
    jid = submit(a)
    wait_for(lambda: state(a, jid) == "running")
    pid = worker_pid(a, jid)
    a._stop.set()
    a._thread.join(timeout=5)                 # the "server" is gone; the worker is not
    b = make_service(start=True)              # same state_dir: reconcile at startup
    assert state(b, jid) == "running" and b.store.get(jid)["worker_pid"] == pid
    wait_for(lambda: state(b, jid) == "succeeded")
    assert not b.store.list(states=("queued",), limit=10)


def test_worker_crash_is_marked_interrupted(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "sleep")
    svc = make_service(start=True)
    jid = submit(svc)
    wait_for(lambda: state(svc, jid) == "running")
    os.killpg(worker_pid(svc, jid), signal.SIGKILL)   # no exit.json can be written
    wait_for(lambda: state(svc, jid) == "interrupted")
    assert "without an exit record" in svc.store.get(jid)["exit_reason"]


def test_crash_during_submit_is_reprepared(make_service):
    a = make_service()
    tok = a.plan(PRESET, 1)["plan_token"]
    jid = a.submit(tok, "k")["job_id"]
    job_dir = Path(a.store.get(jid)["job_dir"])
    shutil.rmtree(job_dir)                         # as if we died after the INSERT, before the files
    a.store.update(jid, prepared=0)
    a._release_supervisor()                        # ... and the process is gone
    b = make_service(start=True)
    wait_for(lambda: state(b, jid) == "succeeded")
    assert json.loads((job_dir / "job.json").read_text())["plan_token"] == tok


def test_low_disk_during_run_stops_the_job(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "sleep")
    svc = make_service(start=True)
    jid = submit(svc)
    wait_for(lambda: state(svc, jid) == "running")
    monkeypatch.setattr(service_mod, "disk_free", lambda _p: 0)
    wait_for(lambda: state(svc, jid) == "cancelled")
    assert "below the" in svc.store.get(jid)["note"]


def test_only_one_job_runs_at_a_time(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "sleep")
    monkeypatch.setenv("FAKE_NF_SLEEP", "1.0")
    svc = make_service(start=True)
    j1, j2 = submit(svc, "a"), submit(svc, "b", replicates=2)
    seen_both = False
    end = time.time() + 15
    while time.time() < end and state(svc, j2) != "succeeded":
        running = svc.store.list(states=("running",), limit=10)
        seen_both |= len(running) > 1
        time.sleep(0.05)
    assert not seen_both
    assert state(svc, j1) == "succeeded" and state(svc, j2) == "succeeded"


# -- regressions for the Codex review of PR #21 -------------------------------------------------------------

def test_restart_without_run_permission_does_not_dispatch(make_service):
    a = make_service()                         # allowed to run, but no supervisor: the job stays queued
    jid = submit(a)
    a._release_supervisor()
    b = make_service(start=True, allow_run=False)
    time.sleep(1.0)
    assert state(b, jid) == "queued"
    assert not b.store.get(jid)["worker_pid"]


def test_survivors_of_a_dead_runner_are_killed_before_release(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "sleep")
    svc = make_service(start=True)
    jid = submit(svc)
    wait_for(lambda: state(svc, jid) == "running")
    job_dir = Path(svc.store.get(jid)["job_dir"])
    gc_pid = int(wait_for(lambda: (job_dir / "grandchild.pid").exists() and
                          (job_dir / "grandchild.pid").read_text()))
    os.kill(worker_pid(svc, jid), signal.SIGKILL)   # only the runner dies (e.g. OOM kill)
    wait_for(lambda: state(svc, jid) == "interrupted")
    assert service_mod.group_members(svc.store.get(jid)["worker_pid"]) == []
    assert not Path(f"/proc/{gc_pid}").exists() or \
        Path(f"/proc/{gc_pid}/stat").read_text().split(") ")[1].startswith("Z")


def test_crash_after_launch_intent_adopts_the_worker(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "sleep")
    monkeypatch.setenv("FAKE_NF_SLEEP", "1.0")
    a = make_service(start=True)
    jid = submit(a)
    wait_for(lambda: state(a, jid) == "running" and (Path(a.store.get(jid)["job_dir"]) / "worker.json").exists())
    a._stop.set()
    a._thread.join(timeout=5)
    a.store.update(jid, worker_pid=None, worker_start_ticks=None)   # as if we died right after Popen
    b = make_service(start=True)
    wait_for(lambda: state(b, jid) == "succeeded")
    assert b.store.get(jid)["worker_pid"] is not None


def test_launch_intent_without_a_worker_is_interrupted_not_relaunched(make_service, monkeypatch):
    svc = make_service()
    jid = submit(svc)
    svc.store.transition(jid, ("queued",), "running", started=time.time() - 3600, launch_token="t")
    svc.tick()
    job = svc.store.get(jid)
    assert job["state"] == "interrupted" and "never started" in job["exit_reason"]


def test_a_second_runner_on_the_same_job_exits_untouched(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "sleep")
    svc = make_service(start=True)
    jid = submit(svc)
    wait_for(lambda: state(svc, jid) == "running" and (Path(svc.store.get(jid)["job_dir"]) / "worker.json").exists())
    d = Path(svc.store.get(jid)["job_dir"])
    import subprocess, sys
    r = subprocess.run([sys.executable, "-m", "timsim_mcp.runner", str(d), "other"], capture_output=True, text=True)
    assert r.returncode == 75
    assert json.loads((d / "worker.json").read_text())["token"] != "other"


def test_node_store_filesystem_is_checked(make_service, tmp_path, monkeypatch):
    svc = make_service()
    nodes = svc.cfg.nodes_dir
    monkeypatch.setattr(svc, "filesystems", lambda: [svc.cfg.state_dir, nodes])
    monkeypatch.setattr(service_mod, "disk_free", lambda p: 0 if p == nodes else 10**15)
    with pytest.raises(ServiceError, match=f"not enough disk on {nodes}"):
        submit(svc)


def test_only_one_supervisor_per_state_dir(make_service, monkeypatch):
    monkeypatch.setenv("FAKE_NF_MODE", "sleep")
    monkeypatch.setenv("FAKE_NF_SLEEP", "1.0")
    a = make_service(start=True)
    b = make_service(start=True)                 # a second server process on the same state directory
    assert a.supervising and not b.supervising
    j1, j2 = submit(b, "a"), submit(b, "b")      # b enqueues; a runs them, one at a time
    seen_both = False
    end = time.time() + 15
    while time.time() < end and state(a, j2) != "succeeded":
        seen_both |= len(a.store.list(states=("running",), limit=10)) > 1
        time.sleep(0.05)
    assert not seen_both and state(a, j1) == "succeeded" and state(a, j2) == "succeeded"
    a._stop.set()
    a._thread.join(timeout=5)                    # a exits; b takes over supervision
    wait_for(lambda: b.supervising)


def test_claim_refuses_while_another_job_runs(make_service):
    svc = make_service()
    j1, j2 = submit(svc, "a"), submit(svc, "b")
    assert svc.store.claim(j1, started=time.time(), launch_token="x")
    assert not svc.store.claim(j2, started=time.time(), launch_token="y")


def test_edited_preset_invalidates_the_plan(make_service, tmp_path):
    import shutil as sh
    from timsim_mcp.config import default_presets_dir
    pdir = tmp_path / "presets"
    sh.copytree(default_presets_dir(), pdir)
    svc = make_service(presets_dir=str(pdir))
    tok = svc.plan(PRESET, 1)["plan_token"]
    f = pdir / f"{PRESET}.toml"
    f.write_text(f.read_text().replace("ms2_gain = 1.6", "ms2_gain = 1.7"))
    with pytest.raises(ServiceError, match="inputs changed since planning"):
        svc.submit(tok, "k")


def test_max_queued_zero_is_refused(tmp_path, assets_root, fake_nf):
    from timsim_mcp.config import ConfigError
    from conftest import make_cfg
    with pytest.raises(ConfigError, match="max_queued must be >= 1"):
        make_cfg(tmp_path, assets_root, fake_nf, max_queued=0)


# -- Codex review round 3 ------------------------------------------------------------------------------------

def test_read_only_server_never_holds_the_supervisor_lock(make_service):
    ro = make_service(start=True, allow_run=False)
    rw = make_service(start=True)
    assert not ro.supervising and rw.supervising


def test_inputs_changed_while_queued_fail_at_dispatch(make_service, assets_root):
    svc = make_service()
    jid = submit(svc)
    (assets_root / "hela.fasta").write_text(">changed\nK\n")
    svc.tick()
    job = svc.store.get(jid)
    assert job["state"] == "failed" and "while the job was queued" in job["exit_reason"]
    assert job["worker_pid"] is None


def test_execution_config_is_bound_into_the_token(make_service, tmp_path):
    a = make_service()
    tok = a.plan(PRESET, 1)["plan_token"]
    a._release_supervisor()
    b = make_service(env={"TIMSIM_BIN": str(tmp_path / "other-binaries")})
    with pytest.raises(ServiceError, match="execution"):
        b.submit(tok, "k")


# -- Codex review round 4 ------------------------------------------------------------------------------------

def test_supervisor_recovers_unprepared_jobs_without_restarting(make_service, monkeypatch):
    sup = make_service(start=True)                 # alive the whole time
    other = make_service()                         # a second server process that submits, then dies
    tok = other.plan(PRESET, 1)["plan_token"]
    jid = other.submit(tok, "k")["job_id"]
    shutil.rmtree(Path(other.store.get(jid)["job_dir"]))
    other.store.update(jid, prepared=0, created=time.time() - 3600)
    wait_for(lambda: state(sup, jid) == "succeeded")


def test_rebuilt_simulator_binary_invalidates_the_plan(make_service, tmp_path):
    bin_dir = tmp_path / "bin-timsim"
    bin_dir.mkdir()
    exe = bin_dir / "timsim-render"
    exe.write_text("#!/bin/sh\\necho v1\\n")
    exe.chmod(0o755)
    svc = make_service(env={"TIMSIM_BIN": str(bin_dir)})
    tok = svc.plan(PRESET, 1)["plan_token"]
    exe.write_text("#!/bin/sh\\necho v2\\n")       # same path, different program
    with pytest.raises(ServiceError, match="execution"):
        svc.submit(tok, "k")


def test_inherited_timsim_bin_is_part_of_the_identity(make_service, tmp_path, monkeypatch):
    from timsim_mcp.planning import execution_identity
    svc = make_service()
    monkeypatch.setenv("TIMSIM_BIN", str(tmp_path / "a"))
    a = execution_identity(svc.cfg)
    monkeypatch.setenv("TIMSIM_BIN", str(tmp_path / "b"))
    assert execution_identity(svc.cfg) != a


# -- Codex review round 5 ------------------------------------------------------------------------------------

def test_necroflow_sees_the_inherited_pythonpath(make_service, monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "flow-src"))
    svc = make_service(start=True)
    jid = submit(svc)
    wait_for(lambda: state(svc, jid) == "succeeded")
    seen = json.loads((Path(svc.store.get(jid)["job_dir"]) / "necroflow_env.json").read_text())
    assert seen["PYTHONPATH"] == str(tmp_path / "flow-src")


def test_cancel_during_verification_does_not_publish(make_service, monkeypatch):
    from timsim_mcp import runner
    svc = make_service()                          # no supervisor: run the worker in-process
    jid = submit(svc)
    job_dir = Path(svc.store.get(jid)["job_dir"])
    real_verify = runner.verify

    def verify_then_cancelled(job, d):
        out = real_verify(job, d)
        os.kill(os.getpid(), signal.SIGTERM)      # the cancel lands while outputs are being checked
        return out

    monkeypatch.setattr(runner, "verify", verify_then_cancelled)
    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    try:
        assert runner.main([str(job_dir), "tok"]) == 0
    finally:
        signal.signal(signal.SIGTERM, old[0])
        signal.signal(signal.SIGINT, old[1])
    res = json.loads((job_dir / "exit.json").read_text())
    assert res["status"] == "cancelled" and "during verification" in res["reason"]
    assert not (job_dir / "results").exists() and (job_dir / "staging").exists()
