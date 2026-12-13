"""腾讯报价解析与多来源降级（全部用合成数据，绝不触网）。"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from backend.data_sources import tencent_source
from backend.ai_analysis import wakeup

SH = ZoneInfo("Asia/Shanghai")


def _quote_line(date="20261201100459", latest="10.25", high="10.30",
                low="9.90", symbol="sh600000"):
    cells = [""] * 50
    cells[1] = "浦发银行"
    cells[2] = symbol[2:]
    cells[3] = latest
    cells[4] = "10.00"
    cells[5] = "10.01"
    cells[6] = "12345"
    cells[9], cells[10] = "10.24", "100"
    cells[19], cells[20] = "10.26", "80"
    cells[30] = date
    cells[33], cells[34] = high, low
    cells[37] = "2345"
    return f'v_{symbol}="' + "~".join(cells) + '";'


def test_tencent_parses_timestamped_batch_and_units():
    result = tencent_source.parse_tencent_quotes(_quote_line())
    quote = result["sh.600000"]
    assert quote["latest"] == 10.25
    assert quote["preclose"] == 10
    assert quote["open"] == 10.01
    assert quote["high"] == 10.30
    assert quote["volume"] == 1234500  # 手 -> 股
    assert quote["amount"] == 23450000  # 万元 -> 元
    assert quote["bids"][0]["price"] == 10.24
    assert quote["asks"][0]["price"] == 10.26
    assert quote["quote_date"] == "2026-12-01"
    assert quote["quote_time"] == "10:04:59"
    assert quote["source"] == "tencent_realtime"


@pytest.mark.parametrize("line", [
    _quote_line(date="bad"),
    _quote_line(latest="0"),
    _quote_line(latest="nan"),
    _quote_line(latest="10.9", high="10.3"),
    _quote_line(low="11"),
])
def test_tencent_rejects_invalid_and_unverifiable_quotes(line):
    assert tencent_source.parse_tencent_quotes(line) == {}


def test_tencent_batches_and_rejects_unsafe_symbols(monkeypatch):
    called = []
    monkeypatch.setattr(tencent_source, "_retry_after", 0)
    def fake_fetch(symbols):
        called.append(symbols)
        return _quote_line()
    monkeypatch.setattr(tencent_source, "_fetch_text", fake_fetch)
    result = tencent_source.fetch_realtime_batch([
        "sh.600000", "sh.600000", "xx.123456", "../../etc/passwd"])
    assert called == [["sh600000"]]
    assert list(result) == ["sh.600000"]


def test_falls_back_to_tencent_when_sina_is_stale(monkeypatch):
    clock = dt.datetime(2026, 12, 1, 10, 5, tzinfo=SH)
    monkeypatch.setattr(wakeup, "_now", lambda: clock)
    old = {
        "latest": 10, "preclose": 9, "high": 11, "low": 9,
        "quote_date": "2026-11-30", "quote_time": "15:00:00",
    }
    fresh = {
        "latest": 10.25, "preclose": 10, "high": 10.3, "low": 9.9,
        "quote_date": "2026-12-01", "quote_time": "10:04:59",
    }
    monkeypatch.setattr(wakeup, "fetch_realtime_batch", lambda codes: {"sh.600000": old})
    monkeypatch.setattr(wakeup, "fetch_tencent_batch", lambda codes: {"sh.600000": fresh})
    monkeypatch.setattr(wakeup, "fetch_realtime_bulk",
                        lambda codes: (_ for _ in ()).throw(AssertionError("should not fall back")))
    out = wakeup.capture_quotes(["sh.600000"])
    assert out["sh.600000"]["source"] == "tencent_realtime"
    assert out["sh.600000"]["latest"] == 10.25
    assert not out["sh.600000"].get("stale")


def test_eastmoney_is_last_resort_and_timestamp_unverified(monkeypatch):
    clock = dt.datetime(2026, 12, 1, 10, 5, tzinfo=SH)
    monkeypatch.setattr(wakeup, "_now", lambda: clock)
    monkeypatch.setattr(wakeup, "fetch_realtime_batch", lambda codes: {})
    monkeypatch.setattr(wakeup, "fetch_tencent_batch", lambda codes: {})
    monkeypatch.setattr(wakeup, "fetch_realtime_bulk", lambda codes: {
        "sh.600000": {"latest": 10.25, "preclose": 10, "high": 10.3, "low": 9.9}
    })
    out = wakeup.capture_quotes(["sh.600000"])
    assert out["sh.600000"]["source"] == "akshare_bulk_snapshot"
    assert out["sh.600000"]["timestamp_unverified"] is True


def test_post_decision_execution_falls_back_to_newer_tencent_quote(monkeypatch):
    import sqlite3
    from backend.db import SCHEMA

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    clock = dt.datetime(2026, 12, 1, 10, 5, tzinfo=SH)
    decision_at = dt.datetime(2026, 12, 1, 10, 0, tzinfo=SH)
    monkeypatch.setattr(wakeup, "_now", lambda: clock)
    monkeypatch.setattr(wakeup, "fetch_realtime_batch", lambda codes: {
        "sh.600000": {
            "latest": 10.0, "preclose": 10, "high": 10.2, "low": 9.8,
            "quote_date": "2026-12-01", "quote_time": "09:59:59"}})
    monkeypatch.setattr(wakeup, "fetch_tencent_batch", lambda codes: {
        "sh.600000": {
            "latest": 10.25, "preclose": 10, "high": 10.3, "low": 9.9,
            "quote_date": "2026-12-01", "quote_time": "10:04:59"}})
    try:
        bars, _, missing = wakeup._fetch_execution_bars(
            conn, ["sh.600000"], decision_at, "2026-12-01")
        assert missing == []
        assert bars["sh.600000"]["open"] == 10.25
        assert bars["sh.600000"]["trade_at"] == "2026-12-01T10:04:59+08:00"
    finally:
        conn.close()
