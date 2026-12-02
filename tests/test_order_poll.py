"""交易时段限价委托轮询：时段边界、动态间隔、成交与缺行情处理。"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from backend import pipeline
from backend.config import Settings
from backend.db import SCHEMA
from backend.simulation.account import ensure_account
from backend.simulation.broker import create_order
from backend.simulation.polling import interval_for_distance, is_trading_session

SH = ZoneInfo("Asia/Shanghai")


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    c.executemany("INSERT INTO trade_calendar VALUES (?,?)",
                  [("2026-11-09", 1), ("2026-11-10", 1), ("2026-11-11", 1)])
    ensure_account(c, 100000)
    yield c
    c.close()


@pytest.fixture
def cfg(tmp_path):
    s = Settings()
    s.data_dir = tmp_path
    s.reports_dir = tmp_path / "reports"
    s.logs_dir = tmp_path / "logs"
    return s


def _rt(latest=10.2, preclose=10.0):
    return {"latest": latest, "open": 10.0, "preclose": preclose,
            "high": max(latest, 10.3), "low": min(latest, 9.9),
            "volume": 1_000_000}


def _feed(latest=10.2, preclose=10.0):
    return lambda codes: {code: _rt(latest, preclose) for code in codes}


class TestTradingSession:
    @pytest.mark.parametrize("moment,expected", [
        (datetime(2026, 11, 10, 9, 29, tzinfo=SH), False),
        (datetime(2026, 11, 10, 9, 30, tzinfo=SH), True),
        (datetime(2026, 11, 10, 11, 30, tzinfo=SH), True),
        (datetime(2026, 11, 10, 11, 31, tzinfo=SH), False),
        (datetime(2026, 11, 10, 13, 0, tzinfo=SH), True),
        (datetime(2026, 11, 10, 15, 0, tzinfo=SH), True),
        (datetime(2026, 11, 10, 15, 1, tzinfo=SH), False),
        (datetime(2026, 11, 7, 10, 0, tzinfo=SH), False),
    ])
    def test_session_boundaries(self, moment, expected):
        assert is_trading_session(moment) is expected


class TestDynamicInterval:
    def test_near_limit_is_fast_and_far_limit_is_slow(self):
        near = interval_for_distance(10.01, 10.0)
        far = interval_for_distance(10.5, 10.0)
        assert near < 3.0
        assert far == pytest.approx(15.0)
        assert 2.0 <= near <= 15.0

    def test_missing_limit_or_quote_falls_back_to_max(self):
        from backend.simulation.polling import next_poll_interval
        assert next_poll_interval([], {}) == pytest.approx(15.0)
        assert next_poll_interval(
            [{"code": "sh.600000", "limit_price": None}],
            {"sh.600000": {"latest": 10.0}}) == pytest.approx(15.0)
        assert next_poll_interval(
            [{"code": "sh.600000", "limit_price": 10.0}], {}) == pytest.approx(15.0)


class TestRunOrderPoll:
    def test_no_pending_orders_does_not_call_quote_api(self, conn, cfg, monkeypatch):
        def forbidden(code):
            raise AssertionError("无待成交委托时不应请求行情")
        monkeypatch.setattr(pipeline, "capture_quotes", forbidden)
        now = datetime(2026, 11, 10, 10, 0, tzinfo=SH)
        result = pipeline.run_order_poll(conn, cfg, now=now)
        assert result["status"] == "idle"
        assert result["fills"] == 0
        assert result["next_interval"] == pytest.approx(15.0)

    def test_off_session_does_not_call_quote_api(self, conn, cfg, monkeypatch):
        monkeypatch.setattr(pipeline, "capture_quotes",
                            lambda codes: (_ for _ in ()).throw(AssertionError))
        create_order(conn, "2026-11-09", "sh.600000", "浦发", "buy",
                     0.1, 1000, 10.0, "等待")
        result = pipeline.run_order_poll(
            conn, cfg, now=datetime(2026, 11, 10, 16, 0, tzinfo=SH))
        assert result["status"] == "skipped"

    def test_limit_not_reached_keeps_order_pending(self, conn, cfg, monkeypatch):
        oid = create_order(conn, "2026-11-09", "sh.600000", "浦发", "buy",
                           0.1, 1000, 10.0, "等待", limit_price=9.8)
        monkeypatch.setattr(pipeline, "capture_quotes", _feed())
        result = pipeline.run_order_poll(
            conn, cfg, now=datetime(2026, 11, 10, 10, 0, tzinfo=SH))
        assert result["status"] == "success"
        assert result["fills"] == 0
        assert result["next_interval"] == pytest.approx(15.0)
        order = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        assert order["status"] == "pending"
        assert order["wait_days"] == 0

    def test_near_limit_shortens_next_interval(self, conn, cfg, monkeypatch):
        create_order(conn, "2026-11-09", "sh.600000", "浦发", "buy",
                     0.1, 1000, 10.0, "等待", limit_price=10.0)
        monkeypatch.setattr(pipeline, "capture_quotes", _feed(latest=10.01))
        result = pipeline.run_order_poll(
            conn, cfg, now=datetime(2026, 11, 10, 10, 0, tzinfo=SH))
        assert result["fills"] == 0
        assert 2.0 <= result["next_interval"] < 3.0

    def test_limit_reached_fills_at_snapshot(self, conn, cfg, monkeypatch):
        oid = create_order(conn, "2026-11-09", "sh.600000", "浦发", "buy",
                           0.1, 1000, 10.0, "等待", limit_price=10.5)
        monkeypatch.setattr(pipeline, "capture_quotes", _feed())
        result = pipeline.run_order_poll(
            conn, cfg, now=datetime(2026, 11, 10, 10, 0, tzinfo=SH))
        assert result["fills"] == 1
        assert result["next_interval"] == pytest.approx(15.0)
        order = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        assert order["status"] == "filled"
        trade = conn.execute("SELECT * FROM trades WHERE order_id=?",
                             (oid,)).fetchone()
        assert trade["price"] == pytest.approx(10.2)
        assert trade["price_source"] == "realtime_snapshot"

    def test_missing_quote_keeps_order_pending(self, conn, cfg, monkeypatch):
        oid = create_order(conn, "2026-11-09", "sh.600000", "浦发", "buy",
                           0.1, 1000, 10.0, "等待", limit_price=10.5)
        monkeypatch.setattr(pipeline, "capture_quotes", lambda codes: {})
        result = pipeline.run_order_poll(
            conn, cfg, now=datetime(2026, 11, 10, 10, 0, tzinfo=SH))
        assert result["missing_quotes"] == ["sh.600000"]
        assert result["fills"] == 0
        assert conn.execute("SELECT status FROM orders WHERE id=?",
                            (oid,)).fetchone()[0] == "pending"
        assert conn.execute("SELECT wait_days FROM orders WHERE id=?",
                            (oid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0


def test_scheduler_registers_order_poll_job(tmp_path, monkeypatch):
    from backend.scheduler import jobs
    cfg = Settings()
    cfg.data_dir = tmp_path
    cfg.reports_dir = tmp_path / "reports"
    cfg.logs_dir = tmp_path / "logs"
    cfg.order_poll_min_seconds = 3600
    cfg.order_poll_max_seconds = 3600
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.setattr(jobs, "schedule_startup_catchup", lambda cfg: False)
    jobs.shutdown_scheduler()
    try:
        sched = jobs.start_scheduler(cfg)
        job = sched.get_job("order-poll")
        assert job is not None
        assert job.trigger.interval.total_seconds() <= 1.0
    finally:
        jobs.shutdown_scheduler()
