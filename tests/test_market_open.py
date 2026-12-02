"""09:35 晨间自动化：订单先行、行情/行业刷新在后，失败互不掩盖。

所有实时行情、批量快照与单股信息均以桩替换，测试绝不访问网络。
"""
from __future__ import annotations

import json
import logging
import sqlite3

import pandas as pd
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
    monkeypatch.setattr(pipeline, "capture_quotes", lambda codes: {})


def seed_ai_priority(conn, codes, run_id_status="ok", audit_codes=None):
    """raw output 与唤醒审计并列写入；默认两者一致（审计是唯一可信来源）。"""
    raw = json.dumps({
        "audit": {"wakeup_id": 1,
                  "data_priority": list(codes if audit_codes is None
                                        else audit_codes)},
        "output": {"actions": [],
                   "data_priority": {"codes": list(codes), "reason": "优先"}}},
        ensure_ascii=False)
    conn.execute(
        "INSERT INTO ai_review_runs(wakeup_id,run_at,trigger,input_json,"
        "input_sha256,raw_output,output_sha256,status,error,next_review_at,"
        "created_at) VALUES (1,'2026-11-09T20:00:00+08:00','wakeup','{}','h',"
        "?,'h',?,'','',datetime('now'))",
        (raw, run_id_status))
    conn.commit()


def _add_missing_industry_stocks(conn, codes):
    conn.executemany(
        "INSERT INTO stocks(code,code_num,name,industry,type,status,updated_at) "
        "VALUES (?,?,?,'','1','1','now')",
        [(c, c.split(".")[-1], c) for c in codes])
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
            pipeline, "capture_quotes",
            lambda codes: {code: {"latest": 10.2, "open": 10.0, "preclose": 10.0,
                                  "high": 10.3, "low": 9.9,
                                  "volume": 1_000_000} for code in codes})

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

        # 批量快照有可用市值 -> batch ok；行业补全不受降级范围限制。
        monkeypatch.setattr(info, "fetch_market_snapshot", lambda: [
            {"code": "sh.600000", "name": "浦发银行", "total_mv": 10000.0,
             "circulating_mv": 9000.0}])
        monkeypatch.setattr(info, "fetch_stock_info", fake_stock_info)
        res = info.refresh_market_info(conn, priority_codes=["sh.600003"],
                                       sleep=0)

        # sh.600000 已有行业不重复请求；优先代码 sh.600003 先于其余缺失股票。
        assert calls == ["sh.600003", "sh.600001"]
        assert res["status"] == "ok"
        assert res["industry"]["attempted"] == 2
        assert res["industry"]["updated"] == 2
        assert res["industry"]["deferred"] == 0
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

    def test_empty_snapshot_degrades_and_bounds_fallback_to_priorities(
            self, conn, monkeypatch, caplog):
        calls = []

        def fake_stock_info(code):
            calls.append(code)
            return {"industry": "银行", "total_mv": 110.0}

        monkeypatch.setattr(info, "fetch_market_snapshot", lambda: [])
        monkeypatch.setattr(info, "fetch_stock_info", fake_stock_info)
        with caplog.at_level(logging.WARNING, logger="nine-quarter.info"):
            res = info.refresh_market_info(conn, priority_codes=["sh.600001"],
                                           sleep=0, industry_limit=10)

        assert res["status"] == "degraded"
        assert res["batch"]["status"] == "empty"
        assert res["batch"]["rows"] == 0
        # 只对优先代码做单股兜底，绝不扫全市场。
        assert res["fallback"]["codes"] == ["sh.600001"]
        assert calls == ["sh.600001"]
        assert "降级" in caplog.text
        # 非优先缺失（sh.600003）被延后而不是静默消失。
        assert res["industry"]["deferred"] == 1
        assert res["industry"]["remaining"] == 1
        assert "行业延后 1只" in res["message"]

    def test_all_none_caps_with_rows_degrades_instead_of_ok(
            self, conn, monkeypatch, caplog):
        monkeypatch.setattr(info, "fetch_market_snapshot", lambda: [
            {"code": "sh.600000", "name": "浦发银行", "total_mv": None},
            {"code": "sh.600002", "name": "齐鲁石化", "total_mv": None}])
        monkeypatch.setattr(info, "fetch_stock_info",
                            lambda code: {"industry": "x", "total_mv": None})
        with caplog.at_level(logging.WARNING, logger="nine-quarter.info"):
            res = info.refresh_market_info(conn, priority_codes=[], sleep=0,
                                           industry_limit=5)

        assert res["status"] == "degraded"
        assert res["batch"]["status"] == "empty"
        assert res["batch"]["updated"] == 0
        assert res["batch"]["skipped"] == 2
        assert "降级" in caplog.text
        assert res["industry"]["deferred"] == 2  # sh.600001 / sh.600003 均延后

    def test_drifted_snapshot_columns_degrade(self, conn, monkeypatch):
        # 列漂移：缺少“代码”列时解析器不产出任何行，必须显式降级。
        drifted = pd.DataFrame({"名称": ["浦发银行"], "总市值": [10000.0]})
        monkeypatch.setattr(
            info, "fetch_market_snapshot",
            lambda: akshare_source.rows_from_market_snapshot(drifted))
        monkeypatch.setattr(info, "fetch_stock_info",
                            lambda code: {"industry": "银行", "total_mv": 50.0})
        res = info.refresh_market_info(conn, priority_codes=["sh.600000"],
                                       sleep=0, industry_limit=10)

        assert res["status"] == "degraded"
        assert res["batch"]["status"] == "empty"
        assert res["batch"]["rows"] == 0
        assert res["fallback"]["codes"] == ["sh.600000"]

    def test_partial_valid_caps_stay_ok_and_report_skipped(
            self, conn, monkeypatch):
        calls = []
        monkeypatch.setattr(info, "fetch_market_snapshot", lambda: [
            {"code": "sh.600000", "name": "浦发银行", "total_mv": 1230.0},
            {"code": "sh.600002", "name": "齐鲁石化", "total_mv": None}])

        def fake_stock_info(code):
            calls.append(code)
            return {"industry": "补全", "total_mv": None}

        monkeypatch.setattr(info, "fetch_stock_info", fake_stock_info)
        res = info.refresh_market_info(conn, priority_codes=[], sleep=0,
                                       industry_limit=10)

        assert res["status"] == "ok"
        assert res["batch"]["status"] == "ok"
        assert res["batch"]["updated"] == 1
        assert res["batch"]["skipped"] == 1
        assert res["fallback"] is None
        assert "批量市值更新 1只" in res["message"]
        assert "行业延后" not in res["message"]  # 缺失行业均在本轮补齐，无延后
        assert calls == ["sh.600001", "sh.600003"]

    def test_industry_limit_first_run_caps_and_second_run_advances(
            self, conn, monkeypatch):
        _add_missing_industry_stocks(conn, ["sh.600004", "sh.600005",
                                            "sh.600006"])
        calls = []

        def fake_stock_info(code):
            calls.append(code)
            return {"industry": "补全", "total_mv": None}

        monkeypatch.setattr(info, "fetch_market_snapshot", lambda: [
            {"code": "sh.600000", "name": "浦发银行", "total_mv": 10000.0}])
        monkeypatch.setattr(info, "fetch_stock_info", fake_stock_info)

        first = info.refresh_market_info(conn, priority_codes=["sh.600005"],
                                         sleep=0, industry_limit=2)
        # 缺失：600001/600003/600004/600005/600006；优先 600005 最先，仅取 2 只。
        assert calls == ["sh.600005", "sh.600001"]
        assert first["status"] == "ok"  # 有剩余未补不算降级
        assert first["industry"]["attempted"] == 2
        assert first["industry"]["deferred"] == 3
        assert first["industry"]["remaining"] == 3
        assert "行业延后 3只" in first["message"]

        second = info.refresh_market_info(conn, priority_codes=["sh.600005"],
                                          sleep=0, industry_limit=2)
        # 第二轮跳过已补代码，继续推进后续缺失，而不是原地重复。
        assert calls[2:] == ["sh.600003", "sh.600004"]
        assert second["status"] == "ok"
        assert second["industry"]["attempted"] == 2
        assert second["industry"]["deferred"] == 1
        assert second["industry"]["remaining"] == 1
        assert "行业延后 1只" in second["message"]

    def test_degraded_industry_refresh_is_limited_to_priority_codes(
            self, conn, monkeypatch):
        calls = []

        def fake_stock_info(code):
            calls.append(code)
            return {"industry": "银行", "total_mv": 10.0}

        monkeypatch.setattr(
            info, "fetch_market_snapshot",
            lambda: (_ for _ in ()).throw(DataSourceError("快照失败")))
        monkeypatch.setattr(info, "fetch_stock_info", fake_stock_info)
        res = info.refresh_market_info(conn, priority_codes=["sh.600000"],
                                       sleep=0, industry_limit=10)

        # 降级只补持仓/候选（sh.600000 已有行业，仅兜底市值）；
        # 其余缺失行业（sh.600001 / sh.600003）绝不逐股扫。
        assert calls == ["sh.600000"]
        assert res["status"] == "degraded"
        assert res["industry"]["attempted"] == 0
        assert res["industry"]["deferred"] == 2
        assert "行业延后 2只" in res["message"]

    def test_raw_ai_code_rejected_at_wake_never_reaches_market_info(
            self, conn, monkeypatch):
        _add_missing_industry_stocks(conn, ["sh.600005"])
        seed_ai_priority(conn, ["sh.600005"], audit_codes=[])
        monkeypatch.setattr(
            info, "fetch_market_snapshot",
            lambda: (_ for _ in ()).throw(DataSourceError("快照失败")))
        calls = []

        def fake_stock_info(code):
            calls.append(code)
            return {"industry": "补全", "total_mv": None}

        monkeypatch.setattr(info, "fetch_stock_info", fake_stock_info)
        res = info.refresh_market_info(conn, sleep=0, industry_limit=10)

        # 唤醒时已拒绝的 raw 代码绝不能进入优先集或兜底请求。
        assert res["priority_codes"] == []
        assert "sh.600005" not in calls
        assert calls == []  # 无持仓/候选；降级范围为空，不扫全市场


class TestMorningIndustryLimitSetting:
    def test_default_and_sane_bounds(self, monkeypatch):
        monkeypatch.delenv("MORNING_INDUSTRY_LIMIT", raising=False)
        assert Settings().morning_industry_limit == 100
        monkeypatch.setenv("MORNING_INDUSTRY_LIMIT", "7")
        assert Settings().morning_industry_limit == 7
        monkeypatch.setenv("MORNING_INDUSTRY_LIMIT", "-5")
        assert Settings().morning_industry_limit == 0
        monkeypatch.setenv("MORNING_INDUSTRY_LIMIT", "999999")
        assert Settings().morning_industry_limit == 1000
        monkeypatch.setenv("MORNING_INDUSTRY_LIMIT", "not-a-number")
        assert Settings().morning_industry_limit == 100


class TestMorningBoundedIndustry:
    @pytest.mark.parametrize("value,expected", [
        (7, 7), (0, 0), (10 ** 9, 1000), (None, 100), ("bad", 100)])
    def test_morning_passes_bounded_industry_limit(
            self, conn, cfg, monkeypatch, value, expected):
        captured = {}

        def fake_info(*a, **k):
            captured.update(k)
            return {"status": "ok"}

        monkeypatch.setattr(pipeline, "process_pending_orders",
                            lambda *a, **k: [])
        monkeypatch.setattr(pipeline, "refresh_market_info", fake_info)
        cfg.morning_industry_limit = value
        res = run_morning(conn, cfg, today="2026-11-10")
        assert res["status"] == "success"
        assert captured.get("industry_limit") == expected

    def test_morning_reports_deferred_industry_in_job_message(
            self, conn, cfg, monkeypatch):
        monkeypatch.setattr(pipeline, "process_pending_orders",
                            lambda *a, **k: [])
        monkeypatch.setattr(pipeline, "refresh_market_info", lambda *a, **k: {
            "status": "ok", "message": "批量市值更新 3只；行业补齐 1只；行业延后 9只",
            "industry": {"deferred": 9}})
        res = run_morning(conn, cfg, today="2026-11-10")
        assert res["status"] == "success"
        job = conn.execute(
            "SELECT * FROM job_runs WHERE job_name='morning' AND biz_date=?",
            ("2026-11-10",)).fetchone()
        assert job["status"] == "success"
        assert "行业延后 9只" in job["message"]
