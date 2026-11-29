"""09:35 晨间自动化：订单先行、行情/行业刷新在后，失败互不掩盖。

所有实时行情、批量快照与单股信息均以桩替换，测试绝不访问网络。
"""
from __future__ import annotations

import json
import logging
import sqlite3

import pytest

from backend import pipeline
from backend.config import Settings
from backend.data_sources import akshare_source, info
from backend.data_sources.baostock_source import DataSourceError
from backend.db import SCHEMA
from backend.pipeline import run_morning
from backend.simulation.broker import create_order


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    c.executemany("INSERT INTO trade_calendar VALUES (?,?)",
                  [("2026-11-09", 1), ("2026-11-10", 1), ("2026-11-11", 1)])
    c.executemany(
        "INSERT INTO stocks(code,code_num,name,industry,type,status,updated_at) "
        "VALUES (?,?,?,?,?,?,'now')",
        [("sh.600000", "600000", "浦发银行", "银行", "1", "1"),
         ("sh.600001", "600001", "邯郸钢铁", "", "1", "1"),
         ("sh.600002", "600002", "齐鲁石化", "化工", "1", "1"),
         ("sh.600003", "600003", "东北高速", "", "1", "1")])
    c.commit()
    yield c
    c.close()


@pytest.fixture
def cfg(tmp_path):
    s = Settings()
    s.data_dir = tmp_path
    s.reports_dir = tmp_path / "reports"
    s.logs_dir = tmp_path / "logs"
    s.max_position_weight = 0.2
    return s


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """默认禁止真实实时行情：未显式替换时返回 None。"""
    monkeypatch.setattr(akshare_source, "fetch_realtime", lambda code: None)


def seed_ai_priority(conn, codes, run_id_status="ok"):
    raw = json.dumps({"audit": {"wakeup_id": 1},
                      "output": {"actions": [],
                                 "data_priority": {"codes": list(codes),
                                                   "reason": "优先"}}},
                     ensure_ascii=False)
    conn.execute(
        "INSERT INTO ai_review_runs(wakeup_id,run_at,trigger,input_json,"
        "input_sha256,raw_output,output_sha256,status,error,next_review_at,"
        "created_at) VALUES (1,'2026-11-09T20:00:00+08:00','wakeup','{}','h',"
        "?,'h',?,'','',datetime('now'))",
        (raw, run_id_status))
    conn.commit()


class TestMorningOrderThenInfo:
    def test_morning_refreshes_market_caps_after_orders(self, conn, cfg, monkeypatch):
        calls = []

        def fake_orders(*a, **k):
            calls.append("orders")
            return []

        def fake_info(*a, **k):
            calls.append("info")
            return {"status": "ok"}

        monkeypatch.setattr(pipeline, "process_pending_orders", fake_orders)
        monkeypatch.setattr(pipeline, "refresh_market_info", fake_info)
        res = run_morning(conn, cfg, today="2026-11-10")
        assert calls == ["orders", "info"]
        assert res["status"] == "success"

    def test_order_failure_marks_job_failed_and_skips_market_info(
            self, conn, cfg, monkeypatch):
        called = {"info": 0}

        def broken_orders(*a, **k):
            raise RuntimeError("撮合异常")

        def fake_info(*a, **k):
            called["info"] += 1
            return {"status": "ok"}

        monkeypatch.setattr(pipeline, "process_pending_orders", broken_orders)
        monkeypatch.setattr(pipeline, "refresh_market_info", fake_info)
        with pytest.raises(RuntimeError, match="撮合异常"):
            run_morning(conn, cfg, today="2026-11-10")
        assert called["info"] == 0
        job = conn.execute(
            "SELECT * FROM job_runs WHERE job_name='morning' AND biz_date=?",
            ("2026-11-10",)).fetchone()
        assert job["status"] == "failed"
        assert "撮合异常" in job["message"]

    def test_market_info_failure_keeps_successful_fills_and_job_success(
            self, conn, cfg, monkeypatch, caplog):
        order_id = create_order(conn, "2026-11-09", "sh.600000", "浦发", "buy",
                                0.1, 1000, 10.0, "测试")
        monkeypatch.setattr(
            akshare_source, "fetch_realtime",
            lambda code: {"latest": 10.2, "open": 10.0, "preclose": 10.0,
                          "high": 10.3, "low": 9.9})

        def broken_info(*a, **k):
            raise RuntimeError("批量快照超时")

        monkeypatch.setattr(pipeline, "refresh_market_info", broken_info)
        with caplog.at_level(logging.WARNING, logger="nine-quarter.pipeline"):
            res = run_morning(conn, cfg, today="2026-11-10")

        assert res["status"] == "success"
        assert res["fills"] == 1
        assert res["market_info"]["status"] == "failed"
        order = conn.execute("SELECT * FROM orders WHERE id=?",
                             (order_id,)).fetchone()
        assert order["status"] == "filled"
        assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
        job = conn.execute(
            "SELECT * FROM job_runs WHERE job_name='morning' AND biz_date=?",
            ("2026-11-10",)).fetchone()
        assert job["status"] == "success"
        assert "行情" in job["message"] and "降级" in job["message"]
        assert "行情信息" in caplog.text

    def test_market_info_degraded_result_is_reported_without_failure(
            self, conn, cfg, monkeypatch):
        monkeypatch.setattr(pipeline, "process_pending_orders",
                            lambda *a, **k: [])
        monkeypatch.setattr(pipeline, "refresh_market_info", lambda *a, **k: {
            "status": "degraded", "message": "批量快照失败，已降级为优先代码单股更新"})
        res = run_morning(conn, cfg, today="2026-11-10")
        assert res["status"] == "success"
        assert res["market_info"]["status"] == "degraded"
        job = conn.execute(
            "SELECT * FROM job_runs WHERE job_name='morning' AND biz_date=?",
            ("2026-11-10",)).fetchone()
        assert job["status"] == "success"
        assert "降级" in job["message"]


class TestRefreshMarketInfo:
    def test_batch_failure_falls_back_to_priority_codes_only(
            self, conn, monkeypatch, caplog):
        # 持仓 sh.600000；AI 指定 sh.600001；sh.600002 不在优先集且行业完整。
        conn.execute("INSERT INTO position_lots(code,buy_date,shares,cost_amount) "
                     "VALUES ('sh.600000','2026-11-06',100,1000)")
        conn.execute("UPDATE stocks SET industry='化工' WHERE code='sh.600003'")
        conn.commit()
        seed_ai_priority(conn, ["sh.600001"])
        calls = []

        def broken_snapshot():
            raise DataSourceError("快照失败")

        def fake_stock_info(code):
            calls.append(code)
            return {"industry": "银行", "total_mv": 111.0, "name": "x"}

        monkeypatch.setattr(info, "fetch_market_snapshot", broken_snapshot)
        monkeypatch.setattr(info, "fetch_stock_info", fake_stock_info)
        with caplog.at_level(logging.WARNING, logger="nine-quarter.info"):
            res = info.refresh_market_info(conn, sleep=0)

        assert res["status"] == "degraded"
        assert res["batch"]["status"] == "failed"
        assert calls == ["sh.600001", "sh.600000"]
        assert res["fallback"]["codes"] == ["sh.600001", "sh.600000"]
        assert "降级" in caplog.text
        assert conn.execute(
            "SELECT total_mv FROM stocks WHERE code='sh.600000'").fetchone()[0] == 111.0
        assert conn.execute(
            "SELECT total_mv FROM stocks WHERE code='sh.600002'").fetchone()[0] is None

    def test_batch_success_updates_existing_market_caps_and_skips_new_codes(
            self, conn, monkeypatch):
        def fake_snapshot():
            return [
                {"code": "sh.600000", "name": "浦发银行", "total_mv": 1000.0,
                 "circulating_mv": 900.0},
                {"code": "sz.000001", "name": "平安银行", "total_mv": 2000.0,
                 "circulating_mv": 1800.0},
                {"code": "sh.600099", "name": "未入库", "total_mv": 3000.0,
                 "circulating_mv": 2500.0},
            ]

        monkeypatch.setattr(info, "fetch_market_snapshot", fake_snapshot)
        monkeypatch.setattr(info, "fetch_stock_info",
                            lambda code: {"industry": "银行", "total_mv": None})
        res = info.refresh_market_info(conn, sleep=0)

        assert res["status"] == "ok"
        assert res["batch"]["matched"] == 1
        assert res["batch"]["unmatched"] == 2
        assert res["fallback"] is None
        assert conn.execute(
            "SELECT total_mv FROM stocks WHERE code='sh.600000'").fetchone()[0] == 1000.0
        assert conn.execute(
            "SELECT COUNT(*) FROM stocks WHERE code='sh.600099'").fetchone()[0] == 0

    def test_industry_refresh_is_missing_only_and_priority_first(
            self, conn, monkeypatch):
        calls = []

        def fake_stock_info(code):
            calls.append(code)
            return {"industry": "补全", "total_mv": 5.0}

        monkeypatch.setattr(info, "fetch_market_snapshot", lambda: [])
        monkeypatch.setattr(info, "fetch_stock_info", fake_stock_info)
        res = info.refresh_market_info(conn, priority_codes=["sh.600003"],
                                       sleep=0)

        # sh.600000 已有行业不重复请求；优先代码 sh.600003 先于其余缺失股票。
        assert calls == ["sh.600003", "sh.600001"]
        assert res["industry"]["attempted"] == 2
        assert res["industry"]["updated"] == 2
        assert conn.execute(
            "SELECT industry FROM stocks WHERE code='sh.600001'").fetchone()[0] == "补全"

    def test_batch_failure_with_failed_individual_refresh_never_raises(
            self, conn, monkeypatch):
        monkeypatch.setattr(info, "fetch_market_snapshot",
                            lambda: (_ for _ in ()).throw(DataSourceError("down")))
        monkeypatch.setattr(info, "fetch_stock_info", lambda code: None)
        res = info.refresh_market_info(conn, priority_codes=["sh.600001"], sleep=0)
        assert res["status"] == "degraded"
        assert res["fallback"]["failed"] == 1
        assert res["message"]
