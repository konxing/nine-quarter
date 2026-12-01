"""Versioned, additive SQLite migrations with pre-migration backups."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 7

# Keep these statements free of semicolons so each can run inside the explicit
# migration transaction as well as in the fresh-install SCHEMA script.
V3_DDL = (
    """
    CREATE TABLE IF NOT EXISTS decision_attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_date TEXT NOT NULL,
        attempt_no INTEGER NOT NULL,
        rule_version TEXT NOT NULL,
        model TEXT DEFAULT '',
        prompt_version TEXT DEFAULT '',
        schema_version TEXT DEFAULT '',
        ai_temperature REAL,
        screen_json TEXT NOT NULL,
        input_json TEXT NOT NULL,
        input_sha256 TEXT NOT NULL,
        raw_output TEXT DEFAULT '',
        output_sha256 TEXT DEFAULT '',
        status TEXT NOT NULL,
        error TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        UNIQUE(run_date, attempt_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS review_attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        review_date TEXT NOT NULL,
        target_date TEXT NOT NULL,
        attempt_no INTEGER NOT NULL,
        model TEXT DEFAULT '',
        prompt_version TEXT DEFAULT '',
        schema_version TEXT DEFAULT '',
        ai_temperature REAL,
        input_json TEXT NOT NULL,
        input_sha256 TEXT NOT NULL,
        raw_output TEXT DEFAULT '',
        output_sha256 TEXT DEFAULT '',
        status TEXT NOT NULL,
        error TEXT DEFAULT '',
        side_effects_status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL,
        UNIQUE(review_date, attempt_no)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_job_runs_lease ON job_runs(status, lease_until)",
    "CREATE INDEX IF NOT EXISTS idx_orders_pick_id ON orders(pick_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_trades_order_id ON trades(order_id)",
    "CREATE INDEX IF NOT EXISTS idx_trades_date ON trades(trade_date)",
    "CREATE INDEX IF NOT EXISTS idx_news_publish_time ON news(publish_time)",
)

V4_DDL = (
    """
    CREATE TABLE IF NOT EXISTS order_attempts (
        order_id INTEGER NOT NULL,
        attempt_date TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (order_id, attempt_date)
    )
    """,
)

V5_DDL = (
    """
    CREATE TABLE IF NOT EXISTS ai_wakeups (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scheduled_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        source TEXT NOT NULL DEFAULT '',
        reason TEXT DEFAULT '',
        last_error TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        completed_at TEXT DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ai_review_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        wakeup_id INTEGER NOT NULL,
        run_at TEXT NOT NULL,
        trigger TEXT NOT NULL DEFAULT '',
        input_json TEXT NOT NULL,
        input_sha256 TEXT NOT NULL,
        raw_output TEXT DEFAULT '',
        output_sha256 TEXT DEFAULT '',
        status TEXT NOT NULL,
        error TEXT DEFAULT '',
        next_review_at TEXT DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_wakeups_status_scheduled_at "
    "ON ai_wakeups(status, scheduled_at)",
    "CREATE INDEX IF NOT EXISTS idx_ai_review_runs_wakeup_id_run_at "
    "ON ai_review_runs(wakeup_id, run_at)",
    "CREATE INDEX IF NOT EXISTS idx_orders_decision_at ON orders(decision_at)",
    "CREATE INDEX IF NOT EXISTS idx_trades_trade_at ON trades(trade_at)",
)

V6_DDL = (
    """
    CREATE TABLE IF NOT EXISTS quote_marks (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        price REAL NOT NULL,
        captured_at TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (code, trade_date)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_quote_marks_trade_date "
    "ON quote_marks(trade_date)",
)

MIGRATION_DDL = V3_DDL + V4_DDL + V5_DDL + V6_DDL
V3_SCHEMA = ";\n\n".join(V3_DDL) + ";"
V4_SCHEMA = ";\n\n".join(V4_DDL) + ";"
V5_SCHEMA = ";\n\n".join(V5_DDL) + ";"
V6_SCHEMA = ";\n\n".join(V6_DDL) + ";"


def _ensure_column(conn, table, column, ddl):
    names = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in names:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _has_user_tables(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' LIMIT 1").fetchone() is not None


def _backup_database(conn: sqlite3.Connection, db_path: Path, version: int) -> Path:
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = backup_dir / f"{db_path.stem}.v{version}.{timestamp}.db"
    backup = sqlite3.connect(str(backup_path))
    try:
        conn.backup(backup)
    finally:
        backup.close()
    return backup_path


def migrate_database(db_path: Path) -> None:
    """Back up and migrate an existing pre-V5 file database, exactly once."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION or not _has_user_tables(conn):
            return

        # No write, including WAL configuration, is performed before this backup.
        backup_path = _backup_database(conn, db_path, version)
        try:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_column(conn, "orders", "pick_id", "INTEGER")
            _ensure_column(conn, "orders", "decision_at", "TEXT")
            _ensure_column(conn, "orders", "limit_price", "REAL")
            _ensure_column(conn, "trades", "trade_at", "TEXT")
            _ensure_column(conn, "job_runs", "owner", "TEXT DEFAULT ''")
            _ensure_column(conn, "job_runs", "lease_until", "TEXT DEFAULT ''")
            _ensure_column(conn, "job_runs", "heartbeat_at", "TEXT DEFAULT ''")
            _ensure_column(conn, "job_runs", "attempt", "INTEGER NOT NULL DEFAULT 0")
            for statement in MIGRATION_DDL:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
        except Exception as exc:
            conn.rollback()
            exc.add_note(f"Pre-migration backup preserved at: {backup_path}")
            raise
    finally:
        conn.close()
