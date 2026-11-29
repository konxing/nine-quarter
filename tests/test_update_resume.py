"""数据更新断点续传测试：中断后重跑跳过已完成股票（任务中断恢复）。"""
import sqlite3

import pytest

from backend.data_sources import update
from backend.data_sources.update import update_bars
from backend.config import Settings
from backend.db import SCHEMA


class FakeBS:
    def __init__(self):
        self.calls = []

    def daily(self, code, start, end):
        self.calls.append(code)
        return [dict(code=code, date=end, open=10, high=10.5, low=9.8, close=10.2,
                     preclose=10, volume=1000, amount=10000, turn=0.5,
                     trade_status=1, pct_chg=1.0, pe_ttm=5, pb_mrq=0.6, is_st=0)]


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    c.executemany(
        "INSERT INTO stocks(code,code_num,name,type,status,updated_at) VALUES (?,?,?,'1','1','now')",
        [("sh.600000", "600000", "A"), ("sz.000001", "000001", "B")])
    c.commit()
    yield c
    c.close()


class _BS:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _stub_initial(monkeypatch, end="2026-11-09"):
    monkeypatch.setattr(update, "BaoStockSource", _BS)
    monkeypatch.setattr(update, "ensure_calendar", lambda *a: 0)
    monkeypatch.setattr(update, "refresh_stock_pool", lambda *a: 0)
    monkeypatch.setattr(update, "latest_available_date", lambda *a: end)
    monkeypatch.setattr(update, "update_bars", lambda *a: {})
    monkeypatch.setattr(update, "update_indices", lambda *a: 0)


class TestInitialReadiness:
    def test_rejects_incomplete_coverage(self, conn, monkeypatch):
        from backend.data_sources.baostock_source import DataSourceError

        _stub_initial(monkeypatch)
        conn.execute(
            "INSERT INTO daily_bars(code,date,close,trade_status) "
            "VALUES ('sh.600000','2026-11-09',10.0,1)")
        conn.commit()
        with pytest.raises(DataSourceError, match="覆盖率"):
            update.run_initial(conn, Settings(), today="2026-11-09")

    def test_rejects_missing_benchmark_index(self, conn, monkeypatch):
        from backend.data_sources.baostock_source import DataSourceError

        _stub_initial(monkeypatch)
        conn.executemany(
            "INSERT INTO daily_bars(code,date,close,trade_status) "
            "VALUES (?, '2026-11-09',10.0,1)",
            [("sh.600000",), ("sz.000001",)])
        conn.commit()
        with pytest.raises(DataSourceError, match="指数"):
            update.run_initial(conn, Settings(), today="2026-11-09")

    def test_returns_stats_when_ready(self, conn, monkeypatch):
        _stub_initial(monkeypatch)
        conn.executemany(
            "INSERT INTO daily_bars(code,date,close,trade_status) "
            "VALUES (?, '2026-11-09',10.0,1)",
            [("sh.600000",), ("sz.000001",)])
        conn.executemany(
            "INSERT INTO index_bars(code,date,close) VALUES (?, '2026-11-09',4000)",
            [("sh.000001",), ("sh.000300",), ("sz.399006",)])
        conn.commit()
        stats = update.run_initial(conn, Settings(), today="2026-11-09")
        assert stats["readiness"]["ready"] is True


class TestResume:
    def test_skips_completed_stock(self, conn):
        # A 已有目标日 bar，B 没有
        conn.execute("INSERT INTO daily_bars(code,date,close,trade_status) "
                     "VALUES ('sh.600000','2026-11-09',10.0,1)")
        conn.commit()
        bs = FakeBS()
        stats = update_bars(conn, bs, "2026-06-01", "2026-11-09")
        assert bs.calls == ["sz.000001"]  # 只更新 B
        assert stats["skipped"] == 1
        assert stats["updated"] == 1

    def test_rerun_all_skipped(self, conn):
        bs = FakeBS()
        update_bars(conn, bs, "2026-06-01", "2026-11-09")
        bs.calls.clear()
        stats = update_bars(conn, bs, "2026-06-01", "2026-11-09")
        assert bs.calls == []  # 全部已完成，重跑不重复拉取
        assert stats["skipped"] == 2

    def test_empty_pool_raises(self, conn):
        conn.execute("DELETE FROM stocks")
        conn.commit()
        from backend.data_sources.baostock_source import DataSourceError
        with pytest.raises(DataSourceError):
            update_bars(conn, FakeBS(), "2026-06-01", "2026-11-09")


# ---------------------------------------------------------------- priority update / AI priority

import json as _json


class FailingBS(FakeBS):
    def __init__(self, fail_codes=("sh.600000",)):
        super().__init__()
        self.fail_codes = set(fail_codes)

    def daily(self, code, start, end):
        self.calls.append(code)
        if code in self.fail_codes:
            raise RuntimeError("network down")
        return [dict(code=code, date=end, open=10, high=10.5, low=9.8, close=10.2,
                     preclose=10, volume=1000, amount=10000, turn=0.5,
                     trade_status=1, pct_chg=1.0, pe_ttm=5, pb_mrq=0.6, is_st=0)]


def _add_stocks(conn, codes):
    conn.executemany(
        "INSERT INTO stocks(code,code_num,name,industry,type,status,updated_at) "
        "VALUES (?,?,?,'','1','1','now')",
        [(c, c.split(".")[-1], c) for c in codes])
    conn.commit()


def _seed_ai_run(conn, codes, status="ok", run_at="2026-11-09T20:00:00+08:00",
                 audit_codes=None):
    """raw output 照旧携带 AI 自述代码；审计区单独控制（默认与自述一致）。"""
    audit = {"data_priority": list(codes if audit_codes is None else audit_codes)}
    raw = _json.dumps({"audit": audit, "output": {
        "actions": [],
        "data_priority": {"codes": list(codes), "reason": "AI 指定顺序"}}},
        ensure_ascii=False)
    conn.execute(
        "INSERT INTO ai_review_runs(wakeup_id,run_at,trigger,input_json,"
        "input_sha256,raw_output,output_sha256,status,error,next_review_at,"
        "created_at) VALUES (1,?,'wakeup','{}','h',?,'h',?,'','',datetime('now'))",
        (run_at, raw, status))
    conn.commit()


def _seed_raw_run(conn, raw_output: str, status="ok",
                  run_at="2026-11-09T20:00:00+08:00"):
    conn.execute(
        "INSERT INTO ai_review_runs(wakeup_id,run_at,trigger,input_json,"
        "input_sha256,raw_output,output_sha256,status,error,next_review_at,"
        "created_at) VALUES (1,?,'wakeup','{}','h',?,'h',?,'','',datetime('now'))",
        (run_at, raw_output, status))
    conn.commit()


class TestUpdateBarsPriority:
    def test_priority_codes_are_fetched_first_then_everything_else(self, conn):
        _add_stocks(conn, ["sh.600002", "sh.600003"])
        bs = FakeBS()
        stats = update_bars(conn, bs, "2026-06-01", "2026-11-09",
                            priority_codes=["sh.600002", "sz.000001"])
        assert bs.calls[:2] == ["sh.600002", "sz.000001"]
        assert set(bs.calls[2:]) == {"sh.600000", "sh.600003"}
        assert stats["total"] == 4
        assert stats["priority_total"] == 2
        assert stats["priority_updated"] == 2
        assert stats["priority_skipped"] == 0
        assert stats["priority_failed"] == 0
        assert stats["priority_missing"] == []
        # 所有股票仍然增量更新，不只是优先集
        assert stats["updated"] == 4

    def test_unknown_or_inactive_priority_codes_are_skipped_and_recorded(self, conn):
        _add_stocks(conn, ["sh.600002"])
        conn.execute("UPDATE stocks SET status='0' WHERE code='sh.600002'")
        conn.commit()
        bs = FakeBS()
        stats = update_bars(conn, bs, "2026-06-01", "2026-11-09",
                            priority_codes=["sz.999999", "sh.600002",
                                            "sh.600000"])
        assert stats["priority_missing"] == ["sz.999999", "sh.600002"]
        assert bs.calls[0] == "sh.600000"
        assert "sh.600002" not in bs.calls

    def test_priority_failure_is_counted_but_remaining_codes_still_update(self, conn):
        _add_stocks(conn, ["sh.600002", "sh.600003", "sh.600004", "sh.600005"])
        bs = FailingBS(fail_codes=("sh.600000",))
        stats = update_bars(conn, bs, "2026-06-01", "2026-11-09",
                            priority_codes=["sh.600000"])
        assert stats["priority_total"] == 1
        assert stats["priority_failed"] == 1
        assert stats["failed"] == 1
        assert stats["updated"] == 5  # 其余 5 只继续更新（失败率 1/6 < 20%）
        assert stats["fail_codes"] == ["sh.600000"]

    def test_priority_does_not_bypass_failure_ratio_guard(self, conn):
        from backend.data_sources.baostock_source import DataSourceError
        bs = FailingBS(fail_codes=("sh.600000", "sz.000001"))
        with pytest.raises(DataSourceError, match="失败比例过高"):
            update_bars(conn, bs, "2026-06-01", "2026-11-09",
                        priority_codes=["sh.600000"])


class TestRefreshPriorityCodes:
    def test_ai_absent_still_prioritizes_holdings_pending_and_latest_picks(self, conn):
        from backend.data_sources.update import refresh_priority_codes
        # 持仓、待成交订单、最近买候选/观察（最旧一轮不参与）。
        conn.execute("INSERT INTO position_lots(code,buy_date,shares,cost_amount) "
                     "VALUES ('sh.600000','2026-11-06',100,1000)")
        conn.execute(
            "INSERT INTO orders(decision_date,code,name,side,status,created_at,"
            "updated_at) VALUES ('2026-11-09','sz.000001','B','buy','pending',"
            "'now','now')")
        conn.execute("INSERT INTO orders(decision_date,code,name,side,status,"
                     "created_at,updated_at) VALUES ('2026-11-09','sh.600000',"
                     "'A','buy','filled','now','now')")
        _add_stocks(conn, ["sh.600002", "sh.600003", "sh.600004"])
        conn.executemany(
            "INSERT INTO picks(run_date,code,name,action,suggested_weight,created_at) "
            "VALUES (?,?,?,?,?, 'now')",
            [("2026-11-09", "sh.600002", "C", "watch", 0.0),
             ("2026-11-09", "sh.600003", "D", "buy_candidate", 0.1),
             ("2026-11-08", "sh.600004", "E", "buy_candidate", 0.2)])
        conn.commit()

        codes = refresh_priority_codes(conn)
        assert codes == ["sh.600000", "sz.000001",
                         "sh.600003", "sh.600002"]

    def test_ai_codes_come_first_then_guaranteed_deduped(self, conn):
        from backend.data_sources.update import refresh_priority_codes
        _add_stocks(conn, ["sh.600002", "sh.600009"])
        conn.execute("INSERT INTO position_lots(code,buy_date,shares,cost_amount) "
                     "VALUES ('sh.600000','2026-11-06',100,1000)")
        conn.execute(
            "INSERT INTO orders(decision_date,code,name,side,status,created_at,"
            "updated_at) VALUES ('2026-11-09','sz.000001','B','buy','pending',"
            "'now','now')")
        conn.execute("INSERT INTO picks(run_date,code,name,action,suggested_weight,"
                     "created_at) VALUES ('2026-11-09','sh.600002','C',"
                     "'buy_candidate',0.1,'now')")
        conn.commit()
        _seed_ai_run(conn, ["sh.600009", "sh.600002"])
        # 更晚的失败运行不得影响结果。
        _seed_ai_run(conn, ["sh.600000"], status="failed",
                     run_at="2026-11-10T09:00:00+08:00")

        codes = refresh_priority_codes(conn)
        assert codes == ["sh.600009", "sh.600002", "sh.600000", "sz.000001"]

    def test_audit_priority_is_authoritative_over_raw_output(self, conn):
        """raw output 自述顺序不采信；只消费唤醒时已清洗的 audit.data_priority。"""
        from backend.data_sources.update import refresh_priority_codes
        _add_stocks(conn, ["sh.600008", "sh.600009"])
        _seed_ai_run(conn, ["sh.600008", "sh.600009"],
                     audit_codes=["sh.600009"])
        codes = refresh_priority_codes(conn)
        assert codes == ["sh.600009"]

    def test_raw_code_rejected_at_wake_is_never_returned(self, conn):
        """回归：raw output 声称优先，但唤醒审计为空（已全部拒绝）时不采信。"""
        from backend.data_sources.update import refresh_priority_codes
        _add_stocks(conn, ["sh.600005"])  # 在市但从不在候选/持仓白名单
        conn.execute("INSERT INTO position_lots(code,buy_date,shares,cost_amount) "
                     "VALUES ('sh.600000','2026-11-06',100,1000)")
        conn.commit()
        _seed_ai_run(conn, ["sh.600005"], audit_codes=[])
        codes = refresh_priority_codes(conn)
        assert "sh.600005" not in codes
        assert codes == ["sh.600000"]

    def test_audit_absent_or_old_format_returns_no_ai_priority(self, conn):
        """旧格式（无 audit 区）或损坏输出：不采信任何 AI 代码，只留保证优先级。"""
        from backend.data_sources.update import refresh_priority_codes
        _add_stocks(conn, ["sh.600005"])
        conn.execute("INSERT INTO position_lots(code,buy_date,shares,cost_amount) "
                     "VALUES ('sh.600000','2026-11-06',100,1000)")
        conn.commit()
        legacy = _json.dumps({
            "actions": [],
            "data_priority": {"codes": ["sh.600005"], "reason": "旧格式"}},
            ensure_ascii=False)
        _seed_raw_run(conn, legacy)
        codes = refresh_priority_codes(conn)
        assert codes == ["sh.600000"]
        assert "sh.600005" not in codes

    def test_unknown_inactive_or_duplicate_ai_codes_are_ignored(self, conn):
        from backend.data_sources.update import refresh_priority_codes
        _add_stocks(conn, ["sh.600009"])
        conn.execute("UPDATE stocks SET status='0' WHERE code='sh.600009'")
        conn.commit()
        _seed_ai_run(conn, ["sz.999999", "sh.600009", "sh.600000", "sh.600000"])
        codes = refresh_priority_codes(conn)
        assert codes == ["sh.600000"]

    def test_malformed_json_and_absent_ai_are_tolerated(self, conn):
        from backend.data_sources.update import refresh_priority_codes
        conn.execute("INSERT INTO position_lots(code,buy_date,shares,cost_amount) "
                     "VALUES ('sh.600000','2026-11-06',100,1000)")
        conn.commit()
        conn.execute(
            "INSERT INTO ai_review_runs(wakeup_id,run_at,trigger,input_json,"
            "input_sha256,raw_output,output_sha256,status,error,next_review_at,"
            "created_at) VALUES (1,'2026-11-09T20:00:00+08:00','wakeup','{}','h',"
            "'{not-json','h','ok','','',datetime('now'))")
        conn.commit()
        assert refresh_priority_codes(conn) == ["sh.600000"]
        conn.execute("DELETE FROM ai_review_runs")
        conn.commit()
        assert refresh_priority_codes(conn) == ["sh.600000"]

    def test_priority_list_is_capped(self, conn):
        from backend.data_sources.update import refresh_priority_codes
        generated = [f"sh.{610000 + i}" for i in range(120)]
        _add_stocks(conn, generated)
        _seed_ai_run(conn, generated)
        codes = refresh_priority_codes(conn)
        assert len(codes) == 100
        assert codes[0] == "sh.610000"
        assert codes[-1] == "sh.610099"
