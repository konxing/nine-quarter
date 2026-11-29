"""决策日截断：行情、指数、新闻与生产 CLI 的时点回归测试。"""
import argparse
import sqlite3

import pytest

from backend import pipeline
from backend.config import Settings
from backend.data_sources import news_collect
from backend.data_sources.baostock_source import DataSourceError
from backend.data_sources.news import save_news, unanalyzed_news
from backend.data_sources.validate import check_indices
from backend.db import SCHEMA
from backend.pipeline import DataNotReadyError
from backend.screening.pipeline import _load_recent_bars, run_prescreen
from tests.test_screening import make_bars


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    yield c
    c.close()


def test_recent_bars_exclude_rows_after_decision_date(conn):
    conn.execute(
        "INSERT INTO daily_bars(code,date,close) VALUES "
        "('sh.600000','2026-11-10',10),('sh.600000','2026-11-11',11)")
    conn.commit()

    rows = _load_recent_bars(conn, "2026-11-01", "2026-11-10")

    assert [r["date"] for r in rows["sh.600000"]] == ["2026-11-10"]


def test_prescreen_ignores_future_index_bars(conn):
    bars = make_bars(n=25, start="2026-10-01", daily_ret=0.0, code="sh.000300")
    expected = bars[-1]["date"]
    conn.executemany(
        "INSERT INTO index_bars(code,date,close) VALUES (?,?,?)",
        [(b["code"], b["date"], b["close"]) for b in bars])
    future = "2026-11-11"
    conn.execute(
        "INSERT INTO index_bars(code,date,close) VALUES ('sh.000300',?,99)", (future,))
    conn.commit()

    result = run_prescreen(conn, expected, index_code="sh.000300")

    assert result["market_env"]["close"] == 10.0


def test_check_indices_requires_every_benchmark_on_target_date(conn):
    conn.execute(
        "INSERT INTO index_bars(code,date,close) VALUES ('sh.000001','2026-11-10',3000)")
    conn.commit()

    ok, detail = check_indices(conn, "2026-11-10", ("sh.000001", "sh.000300"))
    assert not ok
    assert "sh.000300" in detail

    conn.execute(
        "INSERT INTO index_bars(code,date,close) VALUES ('sh.000300','2026-11-10',4000)")
    conn.commit()
    assert check_indices(conn, "2026-11-10", ("sh.000001", "sh.000300"))[0]


def test_daily_update_waits_when_benchmark_index_is_missing(conn, monkeypatch):
    class FakeBS:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    conn.execute(
        "INSERT INTO index_bars(code,date,close) VALUES ('sh.000001','2026-11-10',3000)")
    conn.commit()
    monkeypatch.setattr(pipeline, "BaoStockSource", FakeBS)
    monkeypatch.setattr(pipeline, "refresh_stock_pool", lambda *a: 0)
    monkeypatch.setattr(pipeline, "latest_available_date", lambda *a: "2026-11-10")
    monkeypatch.setattr(pipeline, "update_bars", lambda *a, **k: {})
    monkeypatch.setattr(pipeline, "update_indices", lambda *a: 0)
    monkeypatch.setattr(pipeline, "check_coverage", lambda *a: (True, 1.0, "ok"))
    cfg = Settings()
    cfg.index_codes = ("sh.000001", "sh.000300")

    with pytest.raises(DataNotReadyError, match="指数"):
        pipeline._update_market_data(conn, cfg, "2026-11-10")


def _news(title, publish_time):
    return dict(title=title, publish_time=publish_time, scope="stock",
                stock_code="sh.600000", source="test")


def test_news_summary_excludes_future_and_undated(conn, monkeypatch):
    save_news(conn, [
        _news("当日新闻", "2026-11-10 08:00:00"),
        _news("未来新闻", "2026-11-11 08:00:00"),
        _news("无时间新闻", ""),
    ])
    monkeypatch.setattr(news_collect, "fetch_global_news", lambda *a: [])
    monkeypatch.setattr(news_collect, "fetch_announcements", lambda *a: [])
    monkeypatch.setattr(news_collect, "fetch_stock_news", lambda *a: [])
    monkeypatch.setattr(news_collect, "_beijing_today", lambda: "2026-11-29")

    rows, _ = news_collect.collect_news(conn, "2026-11-10", ["sh.600000"], None)

    assert [n["title"] for n in rows["sh.600000"]] == ["当日新闻"]


def test_unanalyzed_news_respects_before_cutoff(conn):
    save_news(conn, [
        _news("当日新闻", "2026-11-10T08:00:00"),
        _news("未来新闻", "2026-11-11T08:00:00"),
        _news("无时间新闻", ""),
    ])

    rows = unanalyzed_news(conn, before="2026-11-10")

    assert [r["title"] for r in rows] == ["当日新闻"]


def test_historical_news_collection_does_not_fetch_external_sources(conn, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("历史日期不应抓取外部新闻")

    monkeypatch.setattr(news_collect, "fetch_global_news", forbidden)
    monkeypatch.setattr(news_collect, "fetch_announcements", forbidden)
    monkeypatch.setattr(news_collect, "fetch_stock_news", forbidden)
    monkeypatch.setattr(news_collect, "_beijing_today", lambda: "2026-11-29")

    news_collect.collect_news(conn, "2026-11-10", ["sh.600000"], None)


def test_cli_rejects_non_current_production_date(monkeypatch):
    from backend import cli

    monkeypatch.setattr(cli, "init_db", lambda *a: pytest.fail("不应初始化或运行历史流程"))
    monkeypatch.setattr(pipeline, "beijing_today", lambda: "2026-11-29")
    args = argparse.Namespace(date="2026-11-10")

    with pytest.raises(SystemExit, match="历史或未来"):
        cli.cmd_daily(args)
