"""东方财富全市场行情的缓存和故障冷却（无网络请求）。"""
import pandas as pd
import akshare as ak

from backend.data_sources import akshare_source as source


def _frame():
    return pd.DataFrame([
        {"代码": "600000", "最新价": 10.1, "今开": 10,
         "昨收": 9.9, "最高": 10.2, "最低": 9.8},
        {"代码": "600001", "最新价": 12.1, "今开": 12,
         "昨收": 11.9, "最高": 12.2, "最低": 11.8},
    ])


def test_bulk_snapshot_cache_reused_for_different_held_symbols(monkeypatch):
    monkeypatch.setattr(source, "_em_frame", None)
    monkeypatch.setattr(source, "_em_frame_until", 0.0)
    monkeypatch.setattr(source, "_em_retry_at", 0.0)
    calls = []
    def fetch():
        calls.append(1)
        return _frame()
    monkeypatch.setattr(ak, "stock_zh_a_spot_em", fetch)
    first = source.fetch_realtime_bulk(["sh.600000"])
    second = source.fetch_realtime_bulk(["sh.600001"])
    assert first["sh.600000"]["latest"] == 10.1
    assert second["sh.600001"]["latest"] == 12.1
    assert len(calls) == 1


def test_bulk_failure_cools_down_instead_of_retrying(monkeypatch):
    monkeypatch.setattr(source, "_em_frame", None)
    monkeypatch.setattr(source, "_em_frame_until", 0.0)
    monkeypatch.setattr(source, "_em_retry_at", 0.0)
    calls = []
    def fetch():
        calls.append(1)
        raise OSError("429 rate limited")
    monkeypatch.setattr(ak, "stock_zh_a_spot_em", fetch)
    assert source.fetch_realtime_bulk(["sh.600000"]) == {}
    assert source.fetch_realtime_bulk(["sh.600000"]) == {}
    assert len(calls) == 1
    assert source._em_retry_at > 0
