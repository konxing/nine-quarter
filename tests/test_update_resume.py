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