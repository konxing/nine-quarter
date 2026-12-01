"""V2-to-V3 database migration and release version regression tests."""
import sqlite3

import pytest

from backend.db import SCHEMA, connect, init_db


def create_v2_fixture(db_path, duplicate_order_id=False):
    """Create the old file shape independently of the current SCHEMA constant."""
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
            updated_at TEXT NOT NULL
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
        PRAGMA user_version=0;
    """)
    conn.execute(
        "INSERT INTO orders(id,decision_date,code,side,created_at,updated_at) "
        "VALUES (1,'2026-11-09','sh.600000','buy','old-order','old-order')")
    trade_ids = (1, 2) if duplicate_order_id else (1,)
    for trade_id in trade_ids:
        conn.execute(
            "INSERT INTO trades(id,order_id,code,side,trade_date,price,shares,amount,created_at) "
            "VALUES (?,1,'sh.600000','buy','2026-11-10',10,100,1000,'old-trade')",
            (trade_id,))
    conn.execute(
        "INSERT INTO job_runs(id,job_name,biz_date,started_at,status,message) "
        "VALUES (1,'daily','2026-11-09','old-start','success','old-message')")
    conn.execute(
        "INSERT INTO news(id,title,publish_time,fetched_at,scope,title_hash) "
        "VALUES (1,'old news','2026-11-09 08:00:00','old-fetch','market','old-hash')")
    conn.commit()
    conn.close()


def columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def tables(conn):
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def schema_objects(conn):
    return conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "ORDER BY type,name,tbl_name").fetchall()


def test_v2_database_is_backed_up_and_migrated(tmp_path):
    db = tmp_path / "nine-quarter.db"
    create_v2_fixture(db)

    init_db(db)
    conn = connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        assert {"pick_id", "decision_at", "limit_price"} <= columns(conn, "orders")
        assert "trade_at" in columns(conn, "trades")
        assert {"owner", "lease_until", "heartbeat_at", "attempt"} <= columns(conn, "job_runs")
        assert {
            "decision_attempts", "review_attempts", "order_attempts",
            "ai_wakeups", "ai_review_runs", "quote_marks",
        } <= tables(conn)
        assert {
            "id", "run_date", "attempt_no", "rule_version", "model",
            "prompt_version", "schema_version", "ai_temperature", "screen_json",
            "input_json", "input_sha256", "raw_output", "output_sha256",
            "status", "error", "created_at",
        } == columns(conn, "decision_attempts")
        assert {
            "review_date", "target_date", "attempt_no", "input_json",
            "input_sha256", "raw_output", "output_sha256", "status",
            "side_effects_status",
        } <= columns(conn, "review_attempts")
        assert conn.execute("SELECT code,created_at FROM orders").fetchone()[:] == (
            "sh.600000", "old-order")
        assert conn.execute("SELECT id,order_id,created_at FROM trades").fetchall()[0][:] == (
            1, 1, "old-trade")
        assert conn.execute("SELECT message FROM job_runs").fetchone()[0] == "old-message"
        indexes = {row[1] for row in conn.execute(
            "SELECT type,name FROM sqlite_master WHERE type='index'")}
        assert {
            "idx_job_runs_lease", "idx_orders_pick_id", "idx_trades_order_id",
            "idx_trades_date", "idx_news_publish_time",
        } <= indexes
        unique_trade_indexes = [row for row in conn.execute("PRAGMA index_list(trades)")
                                if row[2] and row[1] == "idx_trades_order_id"]
        assert len(unique_trade_indexes) == 1
        backups = list((tmp_path / "backups").glob("*.db"))
        assert len(backups) == 1
        assert "v0" in backups[0].name
        original_objects = schema_objects(conn)
    finally:
        conn.close()

    backup = sqlite3.connect(backups[0])
    try:
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 0
        assert "pick_id" not in columns(backup, "orders")
        assert "lease_until" not in columns(backup, "job_runs")
        assert "decision_attempts" not in tables(backup)
        assert "order_attempts" not in tables(backup)
        assert backup.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
        assert backup.execute("SELECT message FROM job_runs").fetchone()[0] == "old-message"
    finally:
        backup.close()

    init_db(db)
    conn = connect(db)
    try:
        assert len(list((tmp_path / "backups").glob("*.db"))) == 1
        assert schema_objects(conn) == original_objects
    finally:
        conn.close()


def test_duplicate_trade_order_id_aborts_without_data_loss(tmp_path):
    db = tmp_path / "nine-quarter.db"
    create_v2_fixture(db, duplicate_order_id=True)

    with pytest.raises(sqlite3.IntegrityError):
        init_db(db)

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert conn.execute("SELECT id,order_id FROM trades ORDER BY id").fetchall() == [
            (1, 1), (2, 1)]
        assert "pick_id" not in columns(conn, "orders")
        assert "lease_until" not in columns(conn, "job_runs")
        assert "decision_attempts" not in tables(conn)
        assert "order_attempts" not in tables(conn)
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM news").fetchone()[0] == 1
    finally:
        conn.close()

    backups = list((tmp_path / "backups").glob("*.db"))
    assert len(backups) == 1
    backup = sqlite3.connect(backups[0])
    try:
        assert backup.execute("SELECT id,order_id FROM trades ORDER BY id").fetchall() == [
            (1, 1), (2, 1)]
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 0
    finally:
        backup.close()


def test_fresh_in_memory_schema_contains_all_v5_objects():
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        assert {"pick_id", "decision_at", "limit_price"} <= columns(conn, "orders")
        assert "trade_at" in columns(conn, "trades")
        assert {"owner", "lease_until", "heartbeat_at", "attempt"} <= columns(conn, "job_runs")
        assert {
            "decision_attempts", "review_attempts", "order_attempts",
            "ai_wakeups", "ai_review_runs", "quote_marks",
        } <= tables(conn)
        indexes = {row[1] for row in conn.execute(
            "SELECT type,name FROM sqlite_master WHERE type='index'")}
        assert {
            "idx_job_runs_lease", "idx_orders_pick_id", "idx_trades_order_id",
            "idx_trades_date", "idx_news_publish_time",
            "idx_ai_wakeups_status_scheduled_at", "idx_ai_review_runs_wakeup_id_run_at",
            "idx_orders_decision_at", "idx_trades_trade_at",
            "idx_quote_marks_trade_date",
        } <= indexes
    finally:
        conn.close()


def test_fresh_file_database_is_v5_without_a_backup(tmp_path):
    db = tmp_path / "nine-quarter.db"
    init_db(db)
    conn = connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        assert {
            "decision_attempts", "review_attempts", "order_attempts",
            "ai_wakeups", "ai_review_runs", "quote_marks",
        } <= tables(conn)
    finally:
        conn.close()
    assert not (tmp_path / "backups").exists()


def test_v3_database_upgrades_to_v4_with_order_attempts(tmp_path):
    db = tmp_path / "nine-quarter.db"
    create_v2_fixture(db)
    init_db(db)
    conn = connect(db)
    conn.execute("DROP TABLE order_attempts")
    conn.execute("PRAGMA user_version=3")
    conn.commit()
    conn.close()

    init_db(db)
    conn = connect(db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        assert "order_attempts" in tables(conn)
        assert {"ai_wakeups", "ai_review_runs", "quote_marks"} <= tables(conn)
    finally:
        conn.close()
    assert len(list((tmp_path / "backups").glob("*.db"))) == 2


def test_release_version_and_schema_version_interfaces():
    from backend.migrations import SCHEMA_VERSION
    from backend.version import APP_VERSION, app_version

    assert SCHEMA_VERSION == 7
    assert APP_VERSION == "3.1.0"
    assert app_version() == "3.1.0"
