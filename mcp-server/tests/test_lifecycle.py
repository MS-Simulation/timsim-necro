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
    pid = a.store.get(jid)["worker_pid"]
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
    job = svc.store.get(jid)
    os.killpg(job["worker_pid"], signal.SIGKILL)   # no exit.json can be written
    wait_for(lambda: state(svc, jid) == "interrupted")
    assert "without an exit record" in svc.store.get(jid)["exit_reason"]


def test_crash_during_submit_is_reprepared(make_service):
    a = make_service()
    tok = a.plan(PRESET, 1)["plan_token"]
    jid = a.submit(tok, "k")["job_id"]
    job_dir = Path(a.store.get(jid)["job_dir"])
    shutil.rmtree(job_dir)                         # as if we died after the INSERT, before the files
    a.store.update(jid, prepared=0)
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
