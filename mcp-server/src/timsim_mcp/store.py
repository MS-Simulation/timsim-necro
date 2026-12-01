"""Transactional job store (SQLite, WAL). Every state change is a guarded UPDATE, so two actors (the
dispatcher and a cancel request, say) cannot both move one job.

States: queued -> running -> succeeded | failed | cancelled | interrupted; queued -> cancelled.
`prepared` marks a queued job whose directory is fully written: a crash between the INSERT and the
file writes leaves an unprepared row, which startup re-prepares from the stored plan.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

TERMINAL = ("succeeded", "failed", "cancelled", "interrupted")
ACTIVE = ("queued", "running")

SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    token TEXT PRIMARY KEY,
    created REAL NOT NULL,
    expires REAL NOT NULL,
    plan_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    plan_token TEXT NOT NULL REFERENCES plans(token),
    preset_id TEXT NOT NULL,
    replicates INTEGER NOT NULL,
    state TEXT NOT NULL,
    prepared INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    started REAL,
    finished REAL,
    worker_pid INTEGER,
    worker_start_ticks INTEGER,
    launch_token TEXT,
    cancel_requested REAL,
    kill_sent REAL,
    exit_code INTEGER,
    exit_reason TEXT,
    reserved_disk INTEGER NOT NULL,
    reserved_ram INTEGER NOT NULL,
    job_dir TEXT NOT NULL,
    artifacts_json TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
"""


class StoreError(ValueError):
    pass


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(jobs)")}
            if "launch_token" not in cols:
                self._conn.execute("ALTER TABLE jobs ADD COLUMN launch_token TEXT")

    def close(self):
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self):
        """BEGIN IMMEDIATE: takes the write lock up front, so check-then-act inside is atomic."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    # -- plans ------------------------------------------------------------------------------------------

    def put_plan(self, token: str, plan: dict, ttl_s: int) -> float:
        now = time.time()
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO plans(token, created, expires, plan_json) VALUES (?,?,?,?)",
                      (token, now, now + ttl_s, json.dumps(plan, sort_keys=True)))
            c.execute("UPDATE plans SET expires = MAX(expires, ?) WHERE token = ?", (now + ttl_s, token))
            return c.execute("SELECT expires FROM plans WHERE token = ?", (token,)).fetchone()[0]

    def get_plan(self, token: str) -> tuple[dict, float] | None:
        with self._lock:
            r = self._conn.execute("SELECT plan_json, expires FROM plans WHERE token = ?", (token,)).fetchone()
        return (json.loads(r["plan_json"]), r["expires"]) if r else None

    # -- jobs -------------------------------------------------------------------------------------------

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(r) if r else None

    def by_idempotency_key(self, c, key: str) -> dict | None:
        r = c.execute("SELECT * FROM jobs WHERE idempotency_key = ?", (key,)).fetchone()
        return dict(r) if r else None

    def list(self, states: tuple[str, ...] | None = None, limit: int = 50) -> list[dict]:
        q, args = "SELECT * FROM jobs", []
        if states:
            q += f" WHERE state IN ({','.join('?' * len(states))})"
            args += list(states)
        q += " ORDER BY created DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            return [dict(r) for r in self._conn.execute(q, args).fetchall()]

    def active_reservations(self, c) -> tuple[int, int, int]:
        r = c.execute("SELECT COUNT(*), COALESCE(SUM(reserved_disk),0), "
                      "COALESCE(SUM(CASE WHEN state='queued' THEN 1 ELSE 0 END),0) "
                      "FROM jobs WHERE state IN ('queued','running')").fetchone()
        return int(r[0]), int(r[1]), int(r[2])

    def insert_job(self, c, *, idempotency_key: str, plan_token: str, preset_id: str, replicates: int,
                   reserved_disk: int, reserved_ram: int, jobs_dir: Path) -> dict:
        jid = "job-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        c.execute("INSERT INTO jobs(id, idempotency_key, plan_token, preset_id, replicates, state, created, "
                  "reserved_disk, reserved_ram, job_dir) VALUES (?,?,?,?,?,'queued',?,?,?,?)",
                  (jid, idempotency_key, plan_token, preset_id, replicates, time.time(), reserved_disk,
                   reserved_ram, str(jobs_dir / jid)))
        return dict(c.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone())

    def transition(self, job_id: str, frm: tuple[str, ...], to: str, **fields) -> bool:
        """Move a job only if it is still in one of `frm`. Returns whether this call moved it."""
        sets = ["state = ?"] + [f"{k} = ?" for k in fields]
        args = [to, *fields.values(), job_id, *frm]
        if to in TERMINAL and "finished" not in fields:
            sets.append("finished = ?")
            args.insert(len(fields) + 1, time.time())
        with self.tx() as c:
            cur = c.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id = ? AND state IN "
                            f"({','.join('?' * len(frm))})", args)
            return cur.rowcount == 1

    def claim(self, job_id: str, *, started: float, launch_token: str) -> bool:
        """queued -> running, only if no job is running: the check and the claim are one statement, so two
        dispatchers can never both start a job."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE jobs SET state = 'running', started = ?, launch_token = ?, worker_pid = NULL, "
                "worker_start_ticks = NULL, kill_sent = NULL, note = NULL WHERE id = ? AND state = 'queued' "
                "AND NOT EXISTS (SELECT 1 FROM jobs WHERE state = 'running')", (started, launch_token, job_id))
            return cur.rowcount == 1

    def update(self, job_id: str, **fields) -> None:
        if not fields:
            return
        with self.tx() as c:
            c.execute(f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                      [*fields.values(), job_id])
