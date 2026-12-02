"""盘中快照执行测试：盘中不依赖当日完整日线，用实时快照撮合挂单并刷新估值。"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from backend import pipeline
from backend.config import Settings
from backend.db import SCHEMA
from backend.simulation.account import ensure_account, get_account
from backend.simulation.broker import create_order


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    c.executemany("INSERT INTO trade_calendar VALUES (?,?)",
                  [("2026-11-06", 1), ("2026-11-07", 0), ("2026-11-08", 0),
                   ("2026-11-09", 1), ("2026-11-10", 1), ("2026-11-11", 1)])
    ensure_account(c, 100000)
    yield c
    c.close()


@pytest.fixture
def cfg(tmp_path):
    s = Settings()
    s.reports_dir = tmp_path
    s.data_dir = tmp_path
    return s


def _rt(latest=10.2, preclose=10.0):
    return {"latest": latest, "open": 10.0, "preclose": preclose,
            "high": 10.3, "low": 9.9, "volume": 1_000_000}


def _feed(latest=10.2, preclose=10.0):
    return lambda codes: {code: _rt(latest, preclose) for code in codes}


class TestIntraday:
    def test_fills_prior_day_order_with_realtime_snapshot(self, conn, cfg, monkeypatch):
        oid = create_order(conn, "2026-11-09", "sh.600000", "浦发", "buy",
                           0.1, 1000, 10.0, "昨日决策")
        monkeypatch.setattr(pipeline, "capture_quotes", _feed())
        now = datetime(2026, 11, 10, 9, 35, tzinfo=ZoneInfo("Asia/Shanghai"))
        res = pipeline.run_intraday(conn, cfg, today="2026-11-10", now=now)
        assert res["status"] == "success"
        assert res["fills"] == 1
        assert res["quotes"] == 1
        assert res["missing_quotes"] == []
        assert res["quote_at"] == now.isoformat()
        order = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        assert order["status"] == "filled"
        assert order["filled_price"] == 10.2
        trade = conn.execute("SELECT * FROM trades WHERE order_id=?", (oid,)).fetchone()
        assert trade["price_source"] == "realtime_snapshot"
        assert trade["trade_at"]
        snap = conn.execute("SELECT * FROM account_daily WHERE date=?",
                            ("2026-11-10",)).fetchone()
        assert snap is not None and snap["market_value"] > 0
        job = conn.execute("SELECT * FROM job_runs WHERE job_name='intraday'").fetchone()
        assert job["status"] == "success"

    def test_same_day_order_fills_when_quote_after_decision(self, conn, cfg, monkeypatch):
        decision_at = "2026-11-10T10:00:00+08:00"
        oid = create_order(conn, "2026-11-10", "sh.600000", "浦发", "buy",
                           0.1, 1000, 10.0, "盘中决策", decision_at=decision_at)
        monkeypatch.setattr(pipeline, "capture_quotes", _feed())
        now = datetime(2026, 11, 10, 10, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
        res = pipeline.run_intraday(conn, cfg, today="2026-11-10", now=now)
        assert res["status"] == "success"
        assert res["fills"] == 1
        trade = conn.execute("SELECT * FROM trades WHERE order_id=?", (oid,)).fetchone()
        assert trade["trade_at"] == now.isoformat()

    def test_missing_quote_recorded_without_fabrication(self, conn, cfg, monkeypatch):
        create_order(conn, "2026-11-09", "sh.600000", "浦发", "buy",
                     0.1, 1000, 10.0, "昨日决策")
        monkeypatch.setattr(pipeline, "capture_quotes", lambda codes: {})
        res = pipeline.run_intraday(conn, cfg, today="2026-11-10")
        assert res["status"] == "success"
        assert res["fills"] == 0
        assert res["missing_quotes"] == ["sh.600000"]
        assert conn.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 0
        assert conn.execute(
            "SELECT wait_days FROM orders WHERE decision_date='2026-11-09'"
        ).fetchone()[0] == 0

    def test_non_trading_day_skipped(self, conn, cfg):
        res = pipeline.run_intraday(conn, cfg, today="2026-11-08")
        assert res["status"] == "skipped"
        assert res["reason"] == "非交易日"

    def test_calendar_uncovered_skipped(self, conn, cfg):
        res = pipeline.run_intraday(conn, cfg, today="2026-11-20")
        assert res["status"] == "skipped"
        assert res["reason"] == "日历未覆盖"

    def test_concurrent_second_run_skipped(self, conn, cfg):
        conn.execute(
            "INSERT INTO job_runs(job_name,biz_date,started_at,status,owner,lease_until,"
            "heartbeat_at) VALUES ('intraday','2026-11-10','now','running','other',"
            "'2999-01-01','now')")
        conn.commit()
        res = pipeline.run_intraday(conn, cfg, today="2026-11-10")
        assert res == {"status": "skipped", "reason": "任务正在运行",
                       "date": "2026-11-10"}


class TestMorningValuation:
    def test_morning_missing_quote_does_not_consume_wait_day(
            self, conn, cfg, monkeypatch):
        oid = create_order(conn, "2026-11-09", "sh.600000", "浦发", "buy",
                           0.1, 1000, 10.0, "昨日决策")
        monkeypatch.setattr(pipeline, "capture_quotes", lambda codes: {})
        monkeypatch.setattr(pipeline, "refresh_market_info",
                            lambda *a, **k: {"status": "ok"})
        res = pipeline.run_morning(conn, cfg, today="2026-11-10")
        assert res["status"] == "success"
        row = conn.execute(
            "SELECT status,wait_days FROM orders WHERE id=?", (oid,)).fetchone()
        assert (row["status"], row["wait_days"]) == ("pending", 0)

    def test_morning_marks_positions_with_realtime_quote_and_snapshot(
            self, conn, cfg, monkeypatch):
        conn.execute(
            "INSERT INTO position_lots(code,buy_date,shares,cost_amount) "
            "VALUES ('sh.600000','2026-11-06',1000,10000)")
        conn.commit()
        monkeypatch.setattr(pipeline, "capture_quotes", _feed(latest=10.5))
        monkeypatch.setattr(pipeline, "refresh_market_info",
                            lambda *a, **k: {"status": "ok"})

        res = pipeline.run_morning(conn, cfg, today="2026-11-10")

        assert res["status"] == "success"
        quote = conn.execute(
            "SELECT * FROM quote_marks WHERE code='sh.600000' AND trade_date='2026-11-10'"
        ).fetchone()
        assert quote["price"] == 10.5
        snap = conn.execute(
            "SELECT * FROM account_daily WHERE date='2026-11-10'").fetchone()
        assert snap["market_value"] == 10500
        assert snap["total_assets"] == 110500

    def test_morning_falls_back_to_close_when_quote_missing(
            self, conn, cfg, monkeypatch):
        conn.execute(
            "INSERT INTO position_lots(code,buy_date,shares,cost_amount) "
            "VALUES ('sh.600000','2026-11-06',1000,10000)")
        conn.execute(
            "INSERT INTO daily_bars(code,date,close) VALUES ('sh.600000','2026-11-09',9.0)")
        conn.commit()
        monkeypatch.setattr(pipeline, "capture_quotes", lambda codes: {})
        monkeypatch.setattr(pipeline, "refresh_market_info",
                            lambda *a, **k: {"status": "ok"})

        res = pipeline.run_morning(conn, cfg, today="2026-11-10")

        assert res["status"] == "success"
        assert conn.execute(
            "SELECT COUNT(*) FROM quote_marks").fetchone()[0] == 0
        snap = conn.execute(
            "SELECT * FROM account_daily WHERE date='2026-11-10'").fetchone()
        assert snap["market_value"] == 9000
