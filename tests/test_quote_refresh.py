"""账户盘中行情刷新：限流、来源、过期保护与总资产估值一致性。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from backend.ai_analysis import wakeup
from backend.db import SCHEMA
from backend.simulation import quote_refresh
from backend.simulation.quotes import position_price, save_quotes

SH = ZoneInfo("Asia/Shanghai")


@pytest.fixture
def conn():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    db.execute(
        "INSERT INTO account(id,initial_capital,cash,realized_pnl,updated_at) "
        "VALUES(1,100000,90000,0,'2026-12-01 09:00:00')")
    db.execute(
        "INSERT INTO position_lots(code,buy_date,shares,cost_amount) "
        "VALUES('sh.600000','2026-11-30',1000,10000)")
    db.execute("INSERT INTO trade_calendar VALUES('2026-12-01',1)")
    db.commit()
    yield db
    db.close()


def test_refresh_updates_held_quote_once_and_marks_provider(conn, monkeypatch):
    now = datetime(2026, 12, 1, 10, 0, tzinfo=SH)
    monkeypatch.setattr(quote_refresh, "_last_attempt", 0)
    hits = []

    def feed(codes):
        hits.append(codes)
        return {"sh.600000": {
            "latest": 10.5, "quote_date": "2026-12-01",
            "quote_time": "09:59:50", "source": "tencent_realtime"}}
    monkeypatch.setattr(wakeup, "capture_quotes", feed)
    assert quote_refresh.refresh_held_quotes(conn, now=now) == 1
    assert quote_refresh.refresh_held_quotes(conn, now=now + timedelta(seconds=5)) == 0
    assert hits == [["sh.600000"]]
    assert position_price(conn, "sh.600000") == (
        10.5, "realtime_snapshot", "2026-12-01T09:59:50+08:00", "2026-12-01")
    row = conn.execute("SELECT * FROM quote_marks").fetchone()
    assert row["source"] == "tencent_realtime"


def test_unverified_quote_cannot_reprice_account(conn, monkeypatch):
    now = datetime(2026, 12, 1, 10, 0, tzinfo=SH)
    monkeypatch.setattr(quote_refresh, "_last_attempt", 0)
    monkeypatch.setattr(wakeup, "capture_quotes", lambda codes: {"sh.600000": {
        "latest": 9999, "source": "akshare_bulk_snapshot", "timestamp_unverified": True}})
    assert quote_refresh.refresh_held_quotes(conn, now=now) == 0
    assert conn.execute("SELECT COUNT(*) FROM quote_marks").fetchone()[0] == 0


def test_stale_and_future_quotes_are_not_saved(conn, monkeypatch):
    now = datetime(2026, 12, 1, 10, 0, tzinfo=SH)
    monkeypatch.setattr(quote_refresh, "_last_attempt", 0)
    monkeypatch.setattr(wakeup, "capture_quotes", lambda codes: {"sh.600000": {
        "latest": 10, "quote_date": "2026-12-01",
        "quote_time": "09:30:00", "source": "sina_realtime"}})
    assert quote_refresh.refresh_held_quotes(conn, now=now) == 0
    assert conn.execute("SELECT COUNT(*) FROM quote_marks").fetchone()[0] == 0


def test_only_newer_quote_overwrites_existing(conn):
    save_quotes(conn, [("sh.600000", "2026-12-01", 10.5,
                        "2026-12-01T10:00:00+08:00", "tencent_realtime")])
    save_quotes(conn, [("sh.600000", "2026-12-01", 9.9,
                        "2026-12-01T09:59:00+08:00", "sina_realtime")])
    row = conn.execute("SELECT price,source FROM quote_marks").fetchone()
    assert row["price"] == 10.5
    assert row["source"] == "tencent_realtime"


def test_portfolio_refresh_skips_weekend_without_fetching(conn, monkeypatch):
    monkeypatch.setattr(
        wakeup, "capture_quotes",
        lambda codes: (_ for _ in ()).throw(AssertionError("must not fetch")))
    assert quote_refresh.refresh_held_quotes(
        conn, now=datetime(2026, 12, 13, 10, 0, tzinfo=SH)) == 0
