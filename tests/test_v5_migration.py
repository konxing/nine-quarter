"""V4-to-V5 additive migration, rollback, and fresh-schema regression tests."""
import sqlite3

import pytest

from backend.db import SCHEMA, connect, init_db


V5_INDEXES = {
    "idx_ai_wakeups_status_scheduled_at": ("status", "scheduled_at"),
    "idx_ai_review_runs_wakeup_id_run_at": ("wakeup_id", "run_at"),
    "idx_orders_decision_at": ("decision_at",),
    "idx_trades_trade_at": ("trade_at",),
}


def create_v4_fixture(db_path):
    """Create the pre-V5 file shape independently of the current SCHEMA."""
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            decision_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT DEFAULT '',
            side TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            target_weight REAL DEFAULT 0,
            planned_shares INTEGER DEFAULT 0,
            ref_price REAL DEFAULT 0,
            filled_date TEXT DEFAULT '',
            filled_price REAL DEFAULT 0,
            filled_shares INTEGER DEFAULT 0,
            fees REAL DEFAULT 0,
            reason TEXT DEFAULT '',
            wait_days INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            pick_id INTEGER
        );
        CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            side TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            price REAL NOT NULL,
            shares INTEGER NOT NULL,
            amount REAL NOT NULL,
            commission REAL DEFAULT 0,
            stamp_tax REAL DEFAULT 0,
            transfer_fee REAL DEFAULT 0,
            price_source TEXT DEFAULT 'daily_open',
            created_at TEXT NOT NULL
        );
        CREATE TABLE job_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_name TEXT NOT NULL,
            biz_date TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'running',
            message TEXT DEFAULT '',
            owner TEXT DEFAULT '',
            lease_until TEXT DEFAULT '',
            heartbeat_at TEXT DEFAULT '',
            attempt INTEGER NOT NULL DEFAULT 0,
            UNIQUE(job_name, biz_date)
        );
        CREATE TABLE news (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            summary TEXT DEFAULT '',
            source TEXT DEFAULT '',
            url TEXT DEFAULT '',
            publish_time TEXT DEFAULT '',
            fetched_at TEXT NOT NULL,
            scope TEXT NOT NULL,
            stock_code TEXT DEFAULT '',
            category TEXT DEFAULT 'news',
            sentiment TEXT DEFAULT '',
            horizon TEXT DEFAULT '',
            affected_codes TEXT DEFAULT '',
            verified INTEGER DEFAULT 0,
            relevant INTEGER DEFAULT 1,
            title_hash TEXT NOT NULL,
            ai_analyzed INTEGER DEFAULT 0,
            UNIQUE(title_hash, publish_time)
        );
        CREATE TABLE order_attempts (
            order_id INTEGER NOT NULL,
            attempt_date TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (order_id, attempt_date)
        );
        PRAGMA user_version=4;
    """)
    conn.execute(
        "INSERT INTO orders(id,decision_date,code,side,created_at,updated_at,pick_id) "
        "VALUES (7,'2026-11-09','sh.600000','buy','old-order','old-order',3)")
    conn.execute(
        "INSERT INTO trades(id,order_id,code,side,trade_date,price,shares,amount,created_at) "
        "VALUES (9,7,'sh.600000','buy','2026-11-10',10,100,1000,'old-trade')")
    conn.execute(
        "INSERT INTO order_attempts(order_id,attempt_date,reason) "
        "VALUES (7,'2026-11-10','old-attempt')")
    conn.execute(
        "INSERT INTO job_runs(id,job_name,biz_date,started_at,status,message) "
        "VALUES (5,'daily','2026-11-09','old-start','success','old-message')")
    conn.execute(
        "INSERT INTO news(id,title,publish_time,fetched_at,scope,title_hash,ai_analyzed,verified) "
        "VALUES (2,'old news','2026-11-09 08:00:00','old-fetch','market','old-hash',1,1)")
    conn.commit()
    conn.close()


def columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def tables(conn):
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def indexes(conn):
    return {row[1]: tuple(item[2] for item in conn.execute(
        f"PRAGMA index_info({row[1]})")) for row in conn.execute(
        "SELECT type,name FROM sqlite_master WHERE type='index'")}


def schema_objects(conn):
    return conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "ORDER BY type,name,tbl_name").fetchall()


def assert_v5_schema(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    assert "decision_at" in columns(conn, "orders")
    assert "limit_price" in columns(conn, "orders")
    assert "trade_at" in columns(conn, "trades")
    assert {"ai_wakeups", "ai_review_runs", "quote_marks"} <= tables(conn)
    assert columns(conn, "ai_wakeups") == {
        "id", "scheduled_at", "status", "source", "reason", "last_error",
        "created_at", "completed_at",
    }
    assert columns(conn, "ai_review_runs") == {
        "id", "wakeup_id", "run_at", "trigger", "input_json", "input_sha256",
        "raw_output", "output_sha256", "status", "error", "next_review_at",
        "created_at",
    }
    actual_indexes = indexes(conn)
    for name, expected_columns in V5_INDEXES.items():
        assert actual_indexes[name] == expected_columns


def test_v4_database_upgrades_to_v5_with_one_preserving_backup(tmp_path):
    db = tmp_path / "nine-quarter.db"
    create_v4_fixture(db)

    init_db(db)
    conn = connect(db)
    try:
        assert_v5_schema(conn)
        assert conn.execute(
            "SELECT id,decision_date,code,created_at,decision_at FROM orders"
        ).fetchall()[0][:] == (7, "2026-11-09", "sh.600000", "old-order", None)
        assert conn.execute(
            "SELECT id,order_id,trade_date,created_at,trade_at FROM trades"
        ).fetchall()[0][:] == (9, 7, "2026-11-10", "old-trade", None)
        assert conn.execute(
            "SELECT order_id,attempt_date,reason FROM order_attempts"
        ).fetchall()[0][:] == (7, "2026-11-10", "old-attempt")
        assert conn.execute("SELECT message FROM job_runs").fetchone()[0] == "old-message"
        original_objects = schema_objects(conn)
    finally:
        conn.close()

    backups = list((tmp_path / "backups").glob("*.db"))
    assert len(backups) == 1
    assert ".v4." in backups[0].name
    backup = sqlite3.connect(backups[0])
    try:
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 4
        assert "decision_at" not in columns(backup, "orders")
        assert "trade_at" not in columns(backup, "trades")
        assert "ai_wakeups" not in tables(backup)
        assert "ai_review_runs" not in tables(backup)
        assert "quote_marks" not in tables(backup)
        assert backup.execute("SELECT id,created_at FROM orders").fetchall() == [
            (7, "old-order")]
        assert backup.execute("SELECT id,created_at FROM trades").fetchall() == [
            (9, "old-trade")]
        assert backup.execute("SELECT message FROM job_runs").fetchone()[0] == "old-message"
    finally:
        backup.close()

    init_db(db)
    conn = connect(db)
    try:
        assert_v5_schema(conn)
        assert schema_objects(conn) == original_objects
        assert len(list((tmp_path / "backups").glob("*.db"))) == 1
    finally:
        conn.close()


def test_failed_v5_migration_rolls_back_and_preserves_backup(tmp_path, monkeypatch):
    from backend import migrations

    db = tmp_path / "nine-quarter.db"
    create_v4_fixture(db)
    monkeypatch.setattr(
        migrations, "MIGRATION_DDL",
        migrations.MIGRATION_DDL + (
            "CREATE INDEX idx_force_failure ON missing_table(missing_column)",
        ),
    )

    with pytest.raises(sqlite3.OperationalError, match="missing_table"):
        init_db(db)

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert "decision_at" not in columns(conn, "orders")
        assert "trade_at" not in columns(conn, "trades")
        assert "ai_wakeups" not in tables(conn)
        assert "ai_review_runs" not in tables(conn)
        assert "quote_marks" not in tables(conn)
        assert conn.execute("SELECT id,created_at FROM orders").fetchall() == [
            (7, "old-order")]
        assert conn.execute("SELECT id,created_at FROM trades").fetchall() == [
            (9, "old-trade")]
    finally:
        conn.close()

    backups = list((tmp_path / "backups").glob("*.db"))
    assert len(backups) == 1
    backup = sqlite3.connect(backups[0])
    try:
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 4
        assert backup.execute("SELECT id,created_at FROM orders").fetchall() == [
            (7, "old-order")]
    finally:
        backup.close()


def test_fresh_in_memory_schema_contains_v5_objects():
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA)
        assert_v5_schema(conn)
        assert conn.execute(
            "INSERT INTO orders(decision_date,code,side,created_at,updated_at) "
            "VALUES ('2026-11-10','sh.600000','buy','now','now')"
        ).lastrowid == 1
        assert conn.execute("SELECT decision_at FROM orders").fetchone()[0] is None
    finally:
        conn.close()


def test_frontend_release_metadata_matches_v3_1():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    package = json.loads((root / "frontend" / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((root / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    assert package["version"] == "3.1.0"
    assert lock["version"] == "3.1.0"
    assert lock["packages"][""]["version"] == "3.1.0"
