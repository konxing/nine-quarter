"""新浪批量盘口、分时与逐笔解析测试（全部使用合成数据，不触网）。"""
import pandas as pd
import pytest

from backend.data_sources import sina_source


def _sample_quote_text():
    fields = [
        "浦发银行", "10.170", "10.260", "10.340", "10.380", "10.100",
        "10.330", "10.340", "39531208", "405876495.000",
    ]
    for offset in range(5):
        fields += [str(88400 - offset * 1000), f"{10.330 - offset * 0.01:.3f}"]
    for offset in range(5):
        fields += [str(27500 + offset * 1000), f"{10.340 + offset * 0.01:.3f}"]
    fields += ["2026-12-02", "11:30:00", "00", ""]
    return 'var hq_str_sh600000="' + ",".join(fields) + '";'


class TestSinaQuotes:
    def test_parse_quote_and_five_levels(self):
        out = sina_source.parse_sina_quotes(_sample_quote_text())
        quote = out["sh.600000"]
        assert quote["latest"] == 10.34
        assert quote["open"] == 10.17
        assert quote["preclose"] == 10.26
        assert quote["high"] == 10.38
        assert quote["low"] == 10.10
        assert quote["volume"] == 39531208
        assert quote["amount"] == pytest.approx(405876495.0)
        assert quote["quote_date"] == "2026-12-02"
        assert quote["quote_time"] == "11:30:00"
        assert quote["bids"][0] == {"price": 10.33, "volume": 88400}
        assert quote["asks"][0] == {"price": 10.34, "volume": 27500}
        assert len(quote["bids"]) == len(quote["asks"]) == 5

    def test_batch_fetch_maps_codes(self, monkeypatch):
        monkeypatch.setattr(sina_source, "_get_text",
                            lambda url: _sample_quote_text())
        out = sina_source.fetch_realtime_batch(["sh.600000", "sh.600000"])
        assert list(out) == ["sh.600000"]
        assert out["sh.600000"]["latest"] == 10.34

    def test_batch_failure_returns_empty(self, monkeypatch):
        monkeypatch.setattr(
            sina_source, "_get_text",
            lambda url: (_ for _ in ()).throw(RuntimeError("断网")))
        assert sina_source.fetch_realtime_batch(["sh.600000"]) == {}


class TestMinutes:
    def test_keeps_requested_date_and_computes_change(self):
        df = pd.DataFrame([
            {"day": "2026-12-01 14:59:00", "open": 9.9, "high": 10.0,
             "low": 9.8, "close": 9.9, "volume": 100, "amount": 990},
            {"day": "2026-12-02 09:31:00", "open": 10.1, "high": 10.2,
             "low": 10.0, "close": 10.15, "volume": 200, "amount": 2030},
            {"day": "2026-12-02 09:32:00", "open": 10.15, "high": 10.35,
             "low": 10.1, "close": 10.3, "volume": 300, "amount": 3075},
        ])
        out = sina_source.minutes_from_df(
            df, trade_date="2026-12-02", preclose=10.0, limit=10)
        assert out["trade_date"] == "2026-12-02"
        assert [bar["label"] for bar in out["bars"]] == [
            "2026-12-02 09:31:00", "2026-12-02 09:32:00"]
        first, second = out["bars"]
        assert first["pct_chg"] == pytest.approx(1.5)
        assert first["amplitude"] == pytest.approx(2.0)
        assert second["pct_chg"] == pytest.approx(
            (10.3 / 10.15 - 1) * 100, abs=1e-3)

    def test_defaults_to_latest_available_day_and_limit(self):
        df = pd.DataFrame([
            {"day": "2026-12-01 14:59:00", "open": 9.9, "high": 10.0,
             "low": 9.8, "close": 9.9, "volume": 100, "amount": 990},
            {"day": "2026-12-02 09:31:00", "open": 10.1, "high": 10.2,
             "low": 10.0, "close": 10.15, "volume": 200, "amount": 2030},
            {"day": "2026-12-02 09:32:00", "open": 10.15, "high": 10.35,
             "low": 10.1, "close": 10.3, "volume": 300, "amount": 3075},
        ])
        out = sina_source.minutes_from_df(df, limit=1)
        assert out["trade_date"] == "2026-12-02"
        assert len(out["bars"]) == 1
        assert out["bars"][0]["close"] == 10.3


class TestTicks:
    def test_summary_buckets_and_recent_ticks(self):
        df = pd.DataFrame([
            {"ticktime": "09:30:01", "price": 10.0, "volume": 100, "kind": "U"},
            {"ticktime": "09:31:02", "price": 10.1, "volume": 200, "kind": "D"},
            {"ticktime": "09:35:03", "price": 10.2, "volume": 50, "kind": "U"},
            {"ticktime": "09:36:04", "price": 10.15, "volume": 25, "kind": "N"},
        ])
        out = sina_source.ticks_from_df(df, "2026-12-02", limit=2)
        summary = out["summary"]
        assert summary["tick_count"] == 4
        assert summary["buy_volume"] == 150
        assert summary["sell_volume"] == 200
        assert summary["neutral_volume"] == 25
        assert summary["net_buy_volume"] == -50
        assert summary["first_price"] == 10.0
        assert summary["last_price"] == 10.15
        assert summary["high"] == 10.2
        assert out["buckets"][0]["label"] == "09:30"
        assert out["buckets"][0]["volume"] == 300
        assert out["buckets"][1]["label"] == "09:35"
        assert [tick["time"] for tick in out["ticks"]] == [
            "09:35:03", "09:36:04"]
        assert out["ticks"][0]["side"] == "buy"
        assert out["ticks"][1]["side"] == "neutral"

    def test_tick_amount_and_vwap(self):
        df = pd.DataFrame([
            {"ticktime": "09:30:01", "price": 10.0, "volume": 100, "kind": "U"},
            {"ticktime": "09:30:02", "price": 10.1, "volume": 100, "kind": "D"},
        ])
        out = sina_source.ticks_from_df(df, "2026-12-02")
        assert out["summary"]["amount"] == pytest.approx(2010.0)
        assert out["summary"]["vwap"] == pytest.approx(10.05)