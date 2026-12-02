"""Cross-process SQLite job leases shared by scheduler, API, CLI, and launcher."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading

from ..db import connect


class LeaseLostError(RuntimeError):
    """The current worker no longer owns the job lease."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def database_path(conn: sqlite3.Connection) -> Path | None:
    row = conn.execute("PRAGMA database_list").fetchone()
    if row is None or not row["file"]:
        return None
    return Path(row["file"])


def active_job(conn: sqlite3.Connection, job_name: str, biz_date: str) -> bool:
    row = conn.execute(
        "SELECT status,lease_until FROM job_runs WHERE job_name=? AND biz_date=?",
        (job_name, biz_date)).fetchone()
    if row is None or row["status"] != "running":
        return False
    expires = _parse_time(row["lease_until"])
    return expires is not None and expires > _now()


def owns_job(conn: sqlite3.Connection, job_name: str, biz_date: str,
             owner: str) -> bool:
    row = conn.execute(
        "SELECT status,owner,lease_until FROM job_runs "
        "WHERE job_name=? AND biz_date=?", (job_name, biz_date)).fetchone()
    if row is None or row["status"] != "running" or row["owner"] != owner:
        return False
    expires = _parse_time(row["lease_until"])
    return expires is not None and expires > _now()


def ensure_job_owner(conn: sqlite3.Connection, job_name: str, biz_date: str,
                     owner: str) -> None:
    if not owns_job(conn, job_name, biz_date, owner):
        raise LeaseLostError(f"任务租约已丢失：{job_name} {biz_date}")


def acquire_job(conn: sqlite3.Connection, job_name: str, biz_date: str,
                owner: str, lease_seconds: int = 1800) -> bool:
    """Atomically acquire or take over an expired lease."""
    if conn.in_transaction:
        raise RuntimeError("acquire_job 要求在事务边界调用")
    now = _now()
    lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status,lease_until,attempt FROM job_runs "
            "WHERE job_name=? AND biz_date=?", (job_name, biz_date)).fetchone()
        if row is not None and row["status"] == "running":
            expires = _parse_time(row["lease_until"])
            if expires is not None and expires > now:
                conn.rollback()
                return False
        attempt = (row["attempt"] if row is not None else 0) + 1
        conn.execute(
            "INSERT INTO job_runs(job_name,biz_date,started_at,finished_at,status,"
            "message,owner,lease_until,heartbeat_at,attempt) "
            "VALUES (?,?,?, '', 'running', '', ?,?,?,?) "
            "ON CONFLICT(job_name,biz_date) DO UPDATE SET "
            "started_at=excluded.started_at, finished_at='', status='running', "
            "message='', owner=excluded.owner, lease_until=excluded.lease_until, "
            "heartbeat_at=excluded.heartbeat_at, attempt=excluded.attempt",
            (job_name, biz_date, now.isoformat(), owner, lease_until,
             now.isoformat(), attempt))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def finish_job(conn: sqlite3.Connection, job_name: str, biz_date: str,
               owner: str, status: str, message: str = "") -> None:
    now = _now().isoformat()
    cur = conn.execute(
        "UPDATE job_runs SET status=?, finished_at=?, message=?, lease_until='', "
        "heartbeat_at=? WHERE job_name=? AND biz_date=? AND owner=? AND status='running'",
        (status, now, message[:1000], now, job_name, biz_date, owner))
    if cur.rowcount != 1:
        conn.rollback()
        raise LeaseLostError(f"任务租约已丢失：{job_name} {biz_date}")
    conn.commit()


def heartbeat_job(db_path: Path | str, job_name: str, biz_date: str,
                  owner: str, lease_seconds: int = 1800) -> bool:
    conn = connect(db_path)
    try:
        now = _now()
        lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
        cur = conn.execute(
            "UPDATE job_runs SET lease_until=?, heartbeat_at=? "
            "WHERE job_name=? AND biz_date=? AND owner=? AND status='running'",
            (lease_until, now.isoformat(), job_name, biz_date, owner))
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


class JobHeartbeat:
    """Renew a file-backed lease from a separate connection until exited."""

    def __init__(self, db_path: Path | str | None, job_name: str, biz_date: str,
                 owner: str, lease_seconds: int = 1800, interval: float = 60.0):
        self.db_path = db_path
        self.job_name = job_name
        self.biz_date = biz_date
        self.owner = owner
        self.lease_seconds = lease_seconds
        self.interval = interval
        self.lost = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                ok = heartbeat_job(self.db_path, self.job_name, self.biz_date,
                                   self.owner, self.lease_seconds)
            except sqlite3.Error:
                # 瞬时锁/IO 错误不结束心跳线程，下一周期继续续租。
                continue
            if not ok:
                self.lost = True
                return

    def start(self) -> "JobHeartbeat":
        if self.db_path is not None and self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False
