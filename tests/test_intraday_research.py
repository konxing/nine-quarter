"""唤醒盘口/分时/逐笔构建测试（全部使用假行情源，不触网）。"""
import datetime as dt
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from backend.ai_analysis import intraday

SH = ZoneInfo("Asia/Shanghai")
TODAY = dt.datetime.now(SH).date().isoformat()


def _quote(date_text=TODAY):
    return {
        "latest": 10.34, "open": 10.17, "preclose": 10.26,
        "high": 10.38, "low": 10.10, "volume": 1000.0, "amount": 10340.0,
        "quote_date": date_text, "quote_time": "11:30:00",
        "bids": [{"price": 10.33, "volume": 100}],
        "asks": [{"price": 10.34, "volume": 200}],
        "source": "sina_realtime",
    }


def _minute_df(date_text=TODAY):
    return pd.DataFrame([
        {"day": f"{date_text} 09:31:00", "open": 10.1, "high": 10.2,
         "low": 10.0, "close": 10.15, "volume": 200, "amount": 2030},
        {"day": f"{date_text} 09:32:00", "open": 10.15, "high": 10.35,
         "low": 10.1, "close": 10.3, "volume": 300, "amount": 3075},
    ])


def _tick_df():
    return pd.DataFrame([
        {"ticktime": "09:30:01", "price": 10.0, "volume": 100, "kind": "U"},
        {"ticktime": "09:31:02", "price": 10.1, "volume": 200, "kind": "D"},
    ])


class TestClamp:
    def test_period_limits(self):
        assert intraday.clamp_intraday_limit("1m", 999) == 240
        assert intraday.clamp_intraday_limit("60m", 999) == 24
        assert intraday.clamp_intraday_limit("tick", 999) == 200
        assert intraday.clamp_intraday_limit("5m", 0) == 1
        assert intraday.clamp_intraday_limit("5m", "bad") == 48


class TestBuildIntraday:
    def test_realtime_returns_quote_and_depth(self, monkeypatch):
        monkeypatch.setattr(
            intraday, "fetch_realtime_batch",
            lambda codes: {"sh.600000": _quote()})
        out = intraday.build_intraday("sh.600000", "realtime")
        assert out["quote"]["latest"] == 10.34
        assert out["quote"]["bids"][0]["price"] == 10.33
        assert out["is_today"] is True
        assert out["trade_date"] == TODAY
        assert "error" not in out

    def test_realtime_without_quote_reports_error(self, monkeypatch):
        monkeypatch.setattr(
            intraday, "fetch_realtime_batch", lambda codes: {})
        out = intraday.build_intraday("sh.600000", "realtime")
        assert out["quote"] is None
        assert out["error"] == "最新盘口不可用"

    def test_minute_returns_current_day_bars(self, monkeypatch):
        monkeypatch.setattr(
            intraday, "fetch_realtime_batch",
            lambda codes: {"sh.600000": _quote()})
        monkeypatch.setattr(
            intraday, "fetch_minutes",
            lambda code, interval: _minute_df())
        out = intraday.build_intraday("sh.600000", "5m", 999)
        assert out["source"] == "sina_minute"
        assert out["trade_date"] == TODAY
        assert out["is_today"] is True
        assert len(out["bars"]) == 2
        assert out["bars"][0]["pct_chg"] == pytest.approx(
            (10.15 / 10.26 - 1) * 100, abs=1e-3)

    def test_minute_falls_back_to_latest_session_with_note(self, monkeypatch):
        monkeypatch.setattr(
            intraday, "fetch_realtime_batch",
            lambda codes: {"sh.600000": _quote()})
        monkeypatch.setattr(
            intraday, "fetch_minutes",
            lambda code, interval: _minute_df("2026-12-01"))
        out = intraday.build_intraday("sh.600000", "5m")
        assert out["trade_date"] == "2026-12-01"
        assert out["is_today"] is False
        assert out["bars"]
        assert "已返回最新有数据交易日" in out["note"]

    def test_tick_returns_summary_buckets_and_ticks(self, monkeypatch):
        monkeypatch.setattr(
            intraday, "fetch_realtime_batch",
            lambda codes: {"sh.600000": _quote()})
        monkeypatch.setattr(
            intraday, "fetch_ticks",
            lambda code, date_text: _tick_df())
        out = intraday.build_intraday("sh.600000", "tick", 1)
        assert out["source"] == "sina_tick"
        assert out["summary"]["net_buy_volume"] == -100
        assert out["summary"]["vwap"] == pytest.approx(
            (10.0 * 100 + 10.1 * 200) / 300, abs=1e-3)
        assert len(out["ticks"]) == 1
        assert out["buckets"][0]["label"] == "09:30"

    def test_minute_source_error_is_reported(self, monkeypatch):
        monkeypatch.setattr(
            intraday, "fetch_realtime_batch",
            lambda codes: {"sh.600000": _quote()})
        monkeypatch.setattr(
            intraday, "fetch_minutes",
            lambda code, interval: (_ for _ in ()).throw(RuntimeError("限流")))
        out = intraday.build_intraday("sh.600000", "1m")
        assert out["bars"] == []
        assert "限流" in out["error"]