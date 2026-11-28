"""跨进程任务租约：竞争、过期接管、心跳和旧 owner 防护。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sqlite3
import threading
from zoneinfo import ZoneInfo

import pytest

from backend.config import Settings
from backend.db import SCHEMA, connect
from backend.runtime.jobs import (
    JobHeartbeat,
    LeaseLostError,
    acquire_job,
    active_job,
    finish_job,
    heartbeat_job,
    owns_job,
)
from backend.scheduler.jobs import should_catchup


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    yield c
    c.close()


def expire_lease(conn, owner):
    conn.execute(
        "UPDATE job_runs SET lease_until=? WHERE owner=?",
        ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), owner))
    conn.commit()


def test_only_one_valid_lease_and_stale_owner_cannot_finish(conn):
    assert acquire_job(conn, "daily", "2026-11-10", "owner-a") is True
    assert acquire_job(conn, "daily", "2026-11-10", "owner-b") is False
    assert active_job(conn, "daily", "2026-11-10") is True
    assert owns_job(conn, "daily", "2026-11-10", "owner-a") is True

    expire_lease(conn, "owner-a")
    assert acquire_job(conn, "daily", "2026-11-10", "owner-b") is True
    assert owns_job(conn, "daily", "2026-11-10", "owner-a") is False
    with pytest.raises(LeaseLostError):
        finish_job(conn, "daily", "2026-11-10", "owner-a", "failed")

    finish_job(conn, "daily", "2026-11-10", "owner-b", "failed", "boom")
    row = conn.execute("SELECT * FROM job_runs").fetchone()
    assert row["status"] == "failed"
    assert row["message"] == "boom"
    assert row["finished_at"]
    assert row["attempt"] == 2
    assert active_job(conn, "daily", "2026-11-10") is False


def test_legacy_running_row_without_lease_can_be_recovered(conn):
    conn.execute(
        "INSERT INTO job_runs(job_name,biz_date,started_at,status) "
        "VALUES ('daily','2026-11-10','old','running')")
    conn.commit()

    assert active_job(conn, "daily", "2026-11-10") is False
    assert acquire_job(conn, "daily", "2026-11-10", "new-owner") is True


def test_heartbeat_renews_an_unclaimed_expired_lease(tmp_path):
    db = tmp_path / "nine-quarter.db"
    setup = connect(db)
    setup.executescript(SCHEMA)
    setup.close()
    conn = connect(db)
    try:
        assert acquire_job(conn, "daily", "2026-11-10", "owner", lease_seconds=1)
        expire_lease(conn, "owner")
        assert heartbeat_job(db, "daily", "2026-11-10", "owner", lease_seconds=30)
        assert active_job(conn, "daily", "2026-11-10")
        assert owns_job(conn, "daily", "2026-11-10", "owner")
    finally:
        conn.close()


def test_job_heartbeat_context_is_safe_for_memory_database(conn):
    assert acquire_job(conn, "daily", "2026-11-10", "owner")
    with JobHeartbeat(None, "daily", "2026-11-10", "owner", interval=0.01):
        assert owns_job(conn, "daily", "2026-11-10", "owner")
    assert owns_job(conn, "daily", "2026-11-10", "owner")


def test_startup_catchup_only_uses_current_trading_day_after_first_slot(conn):
    cfg = Settings()
    cfg.daily_times = "18:00,19:30"
    conn.execute("INSERT INTO trade_calendar VALUES ('2026-11-10',1)")
    conn.commit()
    tz = ZoneInfo("Asia/Shanghai")

    assert should_catchup(conn, cfg, datetime(2026, 11, 10, 18, 5, tzinfo=tz))
    assert not should_catchup(conn, cfg, datetime(2026, 11, 10, 17, 59, tzinfo=tz))
    assert not should_catchup(conn, cfg, datetime(2026, 11, 11, 18, 5, tzinfo=tz))

    conn.execute(
        "INSERT INTO job_runs(job_name,biz_date,started_at,status) "
        "VALUES ('daily','2026-11-10','now','success')")
    conn.commit()
    assert not should_catchup(conn, cfg, datetime(2026, 11, 10, 18, 5, tzinfo=tz))


def test_two_connections_can_acquire_only_one_lease(tmp_path):
    db = tmp_path / "nine-quarter.db"
    setup = connect(db)
    setup.executescript(SCHEMA)
    setup.close()
    barrier = threading.Barrier(2)

    def acquire(owner):
        c = connect(db)
        try:
            barrier.wait(timeout=5)
            return acquire_job(c, "daily", "2026-11-10", owner)
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(acquire, ["owner-a", "owner-b"]))

    assert sorted(results) == [False, True]
