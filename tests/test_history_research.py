"""历史行情聚合与 AI 按需取数循环测试。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from backend.ai_analysis.history import build_history, clamp_limit
from backend.ai_analysis.research import (
    ALL_PERIODS,
    ResearchError,
    chat_with_research,
    normalize_data_requests,
)
from backend.ai_analysis.stock_pick import pick_stocks
from backend.db import SCHEMA


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    yield c
    c.close()


def _bar(conn, date, open_, high, low, close, preclose, volume=100, amount=1000):
    conn.execute(
        "INSERT INTO daily_bars(code,date,open,high,low,close,preclose,volume,"
        "amount,pct_chg) VALUES ('sh.600000',?,?,?,?,?,?,?,?,?)",
        (date, open_, high, low, close, preclose, volume, amount,
         (close / preclose - 1) * 100))
    conn.commit()


class TestHistory:
    def test_daily_bars_include_time_change_and_amplitude(self, conn):
        _bar(conn, "2026-11-02", 10, 10.5, 9.8, 10.2, 10.0)
        _bar(conn, "2026-11-03", 10.2, 10.4, 10.0, 10.1, 10.2, 200, 2000)
        out = build_history(conn, "sh.600000", "day", 1, as_of="2026-11-03")
        assert len(out["bars"]) == 1
        bar = out["bars"][0]
        assert bar["label"] == "2026-11-03"
        assert bar["pct_chg"] == pytest.approx(-0.9804, abs=1e-4)
        assert bar["amplitude"] == pytest.approx(3.922, abs=1e-3)
        assert bar["volume"] == 200

    def test_daily_respects_as_of_and_limit(self, conn):
        _bar(conn, "2026-11-02", 10, 10.5, 9.8, 10.2, 10.0)
        _bar(conn, "2026-11-03", 10.2, 10.4, 10.0, 10.1, 10.2)
        _bar(conn, "2026-11-04", 10.1, 10.6, 10.0, 10.5, 10.1)
        out = build_history(conn, "sh.600000", "day", 5, as_of="2026-11-03")
        assert [b["label"] for b in out["bars"]] == ["2026-11-02", "2026-11-03"]

    def test_weekly_ohlc_and_pct_aggregation(self, conn):
        _bar(conn, "2026-11-02", 10.0, 10.4, 9.9, 10.2, 10.0, 100, 1000)
        _bar(conn, "2026-11-04", 10.2, 10.8, 10.1, 10.6, 10.2, 200, 2000)
        _bar(conn, "2026-11-09", 10.6, 10.9, 10.4, 10.7, 10.6, 300, 3000)
        out = build_history(conn, "sh.600000", "week", 5, as_of="2026-11-09")
        assert [b["label"] for b in out["bars"]] == ["2026-W45", "2026-W46"]
        first, second = out["bars"]
        assert (first["open"], first["high"], first["low"], first["close"]) == \
            (10.0, 10.8, 9.9, 10.6)
        assert first["volume"] == 300
        assert first["pct_chg"] == pytest.approx(6.0)
        assert second["pct_chg"] == pytest.approx(10.7 / 10.6 * 100 - 100, abs=1e-3)
        assert second["start"] == second["end"] == "2026-11-09"

    def test_monthly_groups_natural_months(self, conn):
        _bar(conn, "2026-10-30", 9.0, 9.5, 8.9, 9.4, 9.0)
        _bar(conn, "2026-11-02", 9.4, 9.8, 9.3, 9.6, 9.4)
        out = build_history(conn, "sh.600000", "month", 12, as_of="2026-11-30")
        assert [b["label"] for b in out["bars"]] == ["2026-10", "2026-11"]
        assert out["bars"][1]["pct_chg"] == pytest.approx(9.6 / 9.4 * 100 - 100, abs=1e-3)

    def test_missing_data_is_reported_not_fabricated(self, conn):
        out = build_history(conn, "sh.600000", "day", 10)
        assert out["bars"] == []
        assert out["error"]

    def test_limit_clamped_per_period(self):
        assert clamp_limit("day", 999) == 120
        assert clamp_limit("week", 999) == 60
        assert clamp_limit("month", 999) == 36
        assert clamp_limit("day", 0) == 1
        assert clamp_limit("day", "bad") == 60


class SeqClient:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = []

    def chat_json(self, system, user, retries=1):
        self.calls.append((system, user))
        return self.outputs[min(len(self.calls) - 1, len(self.outputs) - 1)]


class TestResearchLoop:
    def test_requests_are_answered_then_final_output_returned(self):
        client = SeqClient([
            {"data_requests": [{"code": "sh.600000", "period": "day", "limit": 2}]},
            {"picks": [], "market_comment": "完成"},
        ])
        payload = {"candidates": [{"code": "sh.600000"}]}
        raw, trace, last_user = chat_with_research(
            client, "sys", payload, json.dumps, {"sh.600000"},
            lambda code, period, limit: {"code": code, "period": period,
                                         "bars": [{"close": 10.0}]})
        assert raw["market_comment"] == "完成"
        assert len(client.calls) == 2
        assert "research_history" in last_user
        assert payload["research_history"][0]["requests"][0]["limit"] == 2
        assert trace[0]["requests"][0]["code"] == "sh.600000"

    def test_invalid_code_is_rejected_and_feedback_returned(self):
        client = SeqClient([
            {"data_requests": [{"code": "sz.999999", "period": "day"}]},
            {"picks": []},
        ])
        payload = {}
        raw, trace, last_user = chat_with_research(
            client, "sys", payload, json.dumps, {"sh.600000"},
            lambda *args: {"bars": []})
        assert raw == {"picks": []}
        assert trace[0]["requests"] == []
        assert trace[0]["rejected"]
        assert "research_history" in last_user

    def test_requests_are_limited_and_deduped(self):
        duplicates = [{"code": "sh.600000", "period": "day"} for _ in range(7)]
        valid, rejected = normalize_data_requests(
            {"data_requests": duplicates}, {"sh.600000"})
        assert len(valid) == 1
        assert sum("重复" in item for item in rejected) == 6

        codes = [f"sh.60000{i}" for i in range(6)]
        valid, rejected = normalize_data_requests(
            {"data_requests": [{"code": c, "period": "day"} for c in codes]},
            set(codes))
        assert len(valid) == 5
        assert any("上限" in item for item in rejected)

    def test_intraday_periods_require_explicit_allowlist(self):
        raw = {"data_requests": [
            {"code": "sh.600000", "period": "5m", "limit": 999},
            {"code": "sh.600000", "period": "tick", "limit": 999},
        ]}
        valid, rejected = normalize_data_requests(raw, {"sh.600000"})
        assert valid == []
        assert all("day/week/month" in item for item in rejected)

        valid, rejected = normalize_data_requests(
            raw, {"sh.600000"}, allowed_periods=ALL_PERIODS)
        assert rejected == []
        assert valid == [
            {"code": "sh.600000", "period": "5m", "limit": 120},
            {"code": "sh.600000", "period": "tick", "limit": 200},
        ]

    def test_more_than_three_rounds_raises(self):
        client = SeqClient([
            {"data_requests": [{"code": "sh.600000", "period": "day"}]}])
        with pytest.raises(ResearchError):
            chat_with_research(
                client, "sys", {}, json.dumps, {"sh.600000"},
                lambda *args: {"bars": []})
        assert len(client.calls) == 4

    def test_provider_error_is_fed_back_without_fabrication(self):
        client = SeqClient([
            {"data_requests": [{"code": "sh.600000", "period": "week"}]},
            {"picks": []},
        ])
        raw, trace, _ = chat_with_research(
            client, "sys", {}, json.dumps, {"sh.600000"},
            lambda *args: (_ for _ in ()).throw(RuntimeError("db broken")))
        assert raw == {"picks": []}
        assert "db broken" in trace[0]["data"][0]["error"]


def _cand(code="sh.600000"):
    return {"code": code, "name": "浦发", "industry": "银行", "score": 1.0,
            "indicators": {"close": 10.0, "last_date": "2026-11-27"}}


def _pick(code="sh.600000"):
    return {
        "code": code, "action": "buy_candidate", "potential_level": "high",
        "suggested_weight": 0.1, "reason": "突破", "bull_logic": "景气",
        "bear_risks": "回调", "horizon": "1-5日", "buy_trigger": "未涨停",
        "invalid_condition": "跌破10日线", "edge_vs_peers": "强于同业",
    }


def test_pick_stocks_uses_history_provider_and_audits_research():
    client = SeqClient([
        {"data_requests": [{"code": "sh.600000", "period": "month", "limit": 12}]},
        {"picks": [_pick()], "market_comment": "基于月线"},
    ])
    payload = {"candidates": [_cand()], "holdings": []}
    seen = []
    result = pick_stocks(
        client, payload, [_cand()], 0.2,
        history_provider=lambda code, period, limit: seen.append(
            (code, period, limit)) or {"code": code, "bars": []})
    assert result["picks"][0]["ref_price"] == 10.0
    assert seen == [("sh.600000", "month", 12)]
    assert result["research"][0]["requests"][0]["period"] == "month"
    assert "research_history" in client.calls[1][1]