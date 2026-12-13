"""AI 自主唤醒：时间解析、动作白名单、到期/租约、真实行情执行与复盘排程。

所有 AI 与行情调用均以受控假对象替换，测试绝不访问真实网络。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from backend.ai_analysis.client import AIError
from backend.config import Settings
from backend.db import SCHEMA, connect
from backend.review.review_pipeline import run_review
from backend.runtime.jobs import acquire_job
from backend.simulation.account import ensure_account, get_account, record_buy
from backend.simulation.broker import create_order
from backend.simulation.rules import trade_costs
from backend.runtime.provenance import canonical_json, sha256_json

@pytest.fixture(autouse=True)
def prevent_unmocked_tencent_network(monkeypatch):
    """既有唤醒回归不触网；备用源行为由单独的合成数据测试验证。"""
    from backend.ai_analysis import wakeup
    monkeypatch.setattr(wakeup, "fetch_tencent_batch", lambda codes: {})


SH = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=SH)  # Monday, trading day


# ---------------------------------------------------------------- fixtures

@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    ensure_account(c, 100000)
    c.execute("INSERT INTO stocks(code,code_num,name,industry,type,status,updated_at) "
              "VALUES ('sh.600000','600000','浦发','银行','1','1','now')")
    c.execute("INSERT INTO stocks(code,code_num,name,industry,type,status,updated_at) "
              "VALUES ('sh.600001','600001','邯郸','钢铁','1','1','now')")
    c.executemany("INSERT INTO trade_calendar(date,is_trading_day) VALUES (?,?)", [
        ("2026-11-26", 1), ("2026-11-27", 1), ("2026-11-28", 0),
        ("2026-11-29", 0), ("2026-11-30", 1), ("2026-12-01", 1),
        ("2026-12-02", 1), ("2026-12-03", 1), ("2026-12-04", 1),
        ("2026-12-05", 0), ("2026-12-06", 0), ("2026-12-07", 1),
    ])
    c.commit()
    yield c
    c.close()


class FakeClock:
    """每次调用前进一秒，保证决策时间严格早于执行行情时间。"""

    def __init__(self, start: datetime = NOW, step: int = 1):
        self.current = start
        self.step = timedelta(seconds=step)
        self._lock = threading.Lock()

    def __call__(self) -> datetime:
        with self._lock:
            value = self.current
            self.current = self.current + self.step
            return value


class FakeClient:
    def __init__(self, output=None, error: Exception | None = None,
                 model: str = "fake-model"):
        self.output = output
        self.error = error
        self.model = model
        self.temperature = 0.3
        self.calls = []

    def chat_json(self, system, user, retries=1):
        self.calls.append((system, user))
        if self.error is not None:
            raise self.error
        return self.output


class QuoteFeed:
    def __init__(self, quotes: dict[str, dict | None]):
        self.quotes = quotes
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, code: str):
        with self._lock:
            self.calls.append(code)
        return self.quotes.get(code)


def quote(latest=10.2, preclose=10.0, high=10.5, low=9.9, open_=10.1):
    return {"latest": latest, "open": open_, "preclose": preclose,
            "high": high, "low": low, "upper_limit": None, "lower_limit": None}


def seed_screen(conn, codes=("sh.600000",), run_date="2026-11-27"):
    candidates = [{
        "code": code, "name": "测试", "industry": "银行", "score": 1.0,
        "industry_rs": 0.0,
        "indicators": {"close": 10.0, "last_date": run_date, "ret_5d": 0.01},
    } for code in codes]
    conn.execute(
        "INSERT INTO screen_runs(run_date,rule_version,market_env,candidates,created_at) "
        "VALUES (?,?,?,?,datetime('now'))",
        (run_date, "v1", json.dumps({"regime": "neutral"}),
         json.dumps(candidates, ensure_ascii=False)))
    conn.commit()


def seed_wake(conn, scheduled_at=NOW, status="pending", source="wakeup",
              reason="计划") -> int:
    cur = conn.execute(
        "INSERT INTO ai_wakeups(scheduled_at,status,source,reason,last_error,"
        "created_at,completed_at) VALUES (?,?,?,?,'', '2026-11-30 09:00:00', '')",
        (scheduled_at.isoformat() if isinstance(scheduled_at, datetime) else scheduled_at,
         status, source, reason))
    conn.commit()
    return cur.lastrowid


def wake_row(conn, wakeup_id):
    return conn.execute("SELECT * FROM ai_wakeups WHERE id=?",
                        (wakeup_id,)).fetchone()


def seed_holding(conn, code="sh.600000", shares=1000, buy_date="2026-11-27",
                 price=10.0):
    record_buy(conn, code, buy_date, shares, price, trade_costs(shares * price, "buy"))
    conn.commit()


def run_result(conn, wakeup_id, cfg, client, monkeypatch, clock=None,
               quotes=None):
    from backend.ai_analysis import wakeup as wakeup_mod
    if clock is not None:
        monkeypatch.setattr(wakeup_mod, "_now", clock)
    if quotes is not None:
        monkeypatch.setattr(wakeup_mod, "fetch_realtime", quotes)
    return wakeup_mod.run_wakeup(conn, cfg, wakeup_id, client)


@pytest.fixture(autouse=True)
def _no_live_network(monkeypatch):
    from backend.ai_analysis import wakeup as wakeup_mod
    monkeypatch.setattr(wakeup_mod, "fetch_realtime_batch", lambda codes: {})
    monkeypatch.setattr(wakeup_mod, "fetch_realtime_bulk", lambda codes: {})


@pytest.fixture
def cfg(tmp_path):
    c = Settings()
    c.data_dir = tmp_path
    c.reports_dir = tmp_path / "reports"
    c.logs_dir = tmp_path / "logs"
    c.max_position_weight = 0.2
    return c


# ---------------------------------------------------------------- schedule parsing

def _parse(raw, now=NOW):
    from backend.ai_analysis.wakeup import parse_next_review
    return parse_next_review(raw, now)


def test_ai_can_schedule_fifty_minutes():
    scheduled, fallback = _parse({"next_review": {"after_minutes": 50}})
    assert scheduled == NOW + timedelta(minutes=50)
    assert fallback is False


def test_explicit_tomorrow_1400_is_supported():
    scheduled, fallback = _parse(
        {"next_review": {"next_review_at": "2026-12-01T14:00:00+08:00"}})
    assert scheduled == datetime(2026, 12, 1, 14, 0, tzinfo=SH)
    assert fallback is False


def test_naive_explicit_time_is_beijing_time():
    scheduled, fallback = _parse(
        {"next_review": {"next_review_at": "2026-12-01T14:00:00"}})
    assert scheduled == datetime(2026, 12, 1, 14, 0, tzinfo=SH)
    assert fallback is False


@pytest.mark.parametrize(("minutes", "valid"), [
    (15, True), (14, False), (50, True), (7 * 24 * 60, True),
    (7 * 24 * 60 + 1, False),
])
def test_after_minutes_range_boundaries(minutes, valid):
    scheduled, fallback = _parse({"next_review": {"after_minutes": minutes}})
    if valid:
        assert scheduled == NOW + timedelta(minutes=minutes)
        assert fallback is False
    else:
        assert scheduled == NOW + timedelta(minutes=60)
        assert fallback is True


@pytest.mark.parametrize(("offset", "valid"), [
    (timedelta(minutes=15), True),
    (timedelta(minutes=14, seconds=59), False),
    (timedelta(days=7), True),
    (timedelta(days=7, seconds=1), False),
])
def test_explicit_time_range_boundaries(offset, valid):
    target = NOW + offset
    scheduled, fallback = _parse(
        {"next_review": {"next_review_at": target.isoformat()}})
    if valid:
        assert scheduled == target
        assert fallback is False
    else:
        assert scheduled == NOW + timedelta(minutes=60)
        assert fallback is True


@pytest.mark.parametrize("raw", [
    {},
    {"next_review": None},
    {"next_review": {}},
    {"next_review": "2026-12-01T14:00:00+08:00"},
    {"next_review": {"after_minutes": "abc"}},
    {"next_review": {"after_minutes": True}},
    {"next_review": {"after_minutes": 0}},
    {"next_review": {"after_minutes": 1e308}},
    {"next_review": {"next_review_at": "not-a-time"}},
    {"next_review": {"next_review_at": "2026-12-01"}},
])
def test_invalid_or_missing_schedule_uses_sixty_minute_fallback(raw):
    scheduled, fallback = _parse(raw)
    assert scheduled == NOW + timedelta(minutes=60)
    assert fallback is True


# ---------------------------------------------------------------- schedule storage

def test_schedule_wakeup_inserts_pending_row(conn):
    from backend.ai_analysis.wakeup import schedule_wakeup
    target = datetime(2026, 12, 1, 14, 0, tzinfo=SH)
    wid = schedule_wakeup(conn, target, "daily_review", "复盘后")
    row = wake_row(conn, wid)
    assert row["status"] == "pending"
    assert row["source"] == "daily_review"
    assert row["reason"] == "复盘后"
    assert datetime.fromisoformat(row["scheduled_at"]) == target


def test_schedule_on_non_trading_day_defers_to_next_open(conn):
    from backend.ai_analysis.wakeup import schedule_wakeup
    # 2026-11-29 是周日，下一交易日 2026-11-30 09:35。
    target = datetime(2026, 11, 29, 14, 0, tzinfo=SH)
    wid = schedule_wakeup(conn, target, "daily_review", "周末计划")
    scheduled = datetime.fromisoformat(wake_row(conn, wid)["scheduled_at"])
    assert scheduled == datetime(2026, 11, 30, 9, 35, tzinfo=SH)


def test_schedule_on_trading_day_keeps_requested_time(conn):
    from backend.ai_analysis.wakeup import schedule_wakeup
    target = datetime(2026, 12, 1, 14, 0, tzinfo=SH)
    wid = schedule_wakeup(conn, target, "wakeup", "计划")
    assert datetime.fromisoformat(wake_row(conn, wid)["scheduled_at"]) == target


def test_due_wakeups_includes_pending_due_and_stale_running(conn):
    from backend.ai_analysis.wakeup import due_wakeups
    past = NOW - timedelta(minutes=5)
    future = NOW + timedelta(minutes=5)
    due = seed_wake(conn, past, reason="到期")
    seed_wake(conn, future, reason="未到期")
    stale = seed_wake(conn, past - timedelta(minutes=1), status="running")
    active = seed_wake(conn, past - timedelta(minutes=2), status="running")
    conn.execute(
        "INSERT INTO job_runs(job_name,biz_date,started_at,status,owner,lease_until) "
        "VALUES (?, '2026-11-30','now','running','old',?)",
        (f"ai-wakeup:{stale}", (NOW - timedelta(seconds=1)).isoformat()))
    conn.execute(
        "INSERT INTO job_runs(job_name,biz_date,started_at,status,owner,lease_until) "
        "VALUES (?, '2026-11-30','now','running','other',?)",
        (f"ai-wakeup:{active}", (NOW + timedelta(minutes=10)).isoformat()))
    seed_wake(conn, "not-a-timestamp", reason="坏时间")
    conn.commit()

    ids = [r["id"] for r in due_wakeups(conn, NOW)]

    assert ids == [stale, due]
    assert active not in ids


def test_due_wakeups_limit_and_running_without_lease_is_stale(conn):
    from backend.ai_analysis.wakeup import due_wakeups
    first = seed_wake(conn, NOW - timedelta(minutes=3), status="running")
    second = seed_wake(conn, NOW - timedelta(minutes=2))
    assert [r["id"] for r in due_wakeups(conn, NOW, limit=1)] == [first]
    assert [r["id"] for r in due_wakeups(conn, NOW, limit=10)] == [first, second]


# ---------------------------------------------------------------- action validation

def test_actions_allow_candidate_buy_and_reject_unknown_code():
    from backend.ai_analysis.wakeup import normalize_actions
    actions = normalize_actions(
        {"actions": [{"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0},
                     {"code": "sz.999999", "action": "buy", "weight": 0.1, "limit_price": 9999.0}]},
        {"sh.600000"}, set())
    assert [a["code"] for a in actions] == ["sh.600000"]
    assert actions[0]["action"] == "buy"
    assert actions[0]["weight"] == pytest.approx(0.1)


def test_actions_sell_and_reduce_require_held_codes():
    from backend.ai_analysis.wakeup import normalize_actions
    actions = normalize_actions(
        {"actions": [
            {"code": "sh.600000", "action": "sell", "reason": "止盈"},
            {"code": "sh.600001", "action": "reduce", "reason": "减仓"},
            {"code": "sh.600002", "action": "sell"},
        ]},
        {"sh.600002"}, {"sh.600000", "sh.600001"})
    assert [(a["code"], a["action"]) for a in actions] == [
        ("sh.600000", "sell"), ("sh.600001", "reduce")]


def test_actions_hold_records_but_buy_must_be_candidate():
    from backend.ai_analysis.wakeup import normalize_actions
    actions = normalize_actions(
        {"actions": [
            {"code": "sh.600000", "action": "hold", "reason": "继续持有"},
            {"code": "sh.600001", "action": "hold", "reason": "观察候选"},
            {"code": "sh.600001", "action": "buy", "weight": 0.1, "limit_price": 9999.0},
        ]},
        {"sh.600001"}, {"sh.600000"})
    assert [(a["code"], a["action"], a["held"]) for a in actions] == [
        ("sh.600000", "hold", True),
        ("sh.600001", "hold", False),
        ("sh.600001", "buy", False)]


def test_actions_reject_malformed_forms():
    from backend.ai_analysis.wakeup import normalize_actions
    actions = normalize_actions(
        {"actions": [
            "not-a-dict",
            {"action": "buy", "weight": 0.1, "limit_price": 9999.0},
            {"code": "sh.600000", "action": "buy"},
            {"code": "sh.600000", "action": "buy", "weight": "bad"},
            {"code": "sh.600000", "action": "buy", "weight": 0, "limit_price": 9999.0},
            {"code": "sh.600000", "action": "short", "weight": 0.1},
        ]},
        {"sh.600000"}, set())
    assert actions == []
    assert normalize_actions({"actions": "bad"}, {"sh.600000"}, set()) == []
    assert normalize_actions({}, {"sh.600000"}, set()) == []


def test_actions_dedupe_same_code_and_direction():
    from backend.ai_analysis.wakeup import normalize_actions
    actions = normalize_actions(
        {"actions": [
            {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0},
            {"code": "sh.600000", "action": "buy", "weight": 0.15, "limit_price": 9999.0},
            {"code": "sh.600001", "action": "sell"},
            {"code": "sh.600001", "action": "reduce"},
        ]},
        {"sh.600000"}, {"sh.600001"})
    assert [(a["code"], a["action"]) for a in actions] == [
        ("sh.600000", "buy"), ("sh.600001", "sell")]


# ---------------------------------------------------------------- wake execution

def _next_review(minutes=50):
    return {"after_minutes": minutes}


def test_buy_candidate_executes_at_real_quote_after_decision(
        conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    quotes = QuoteFeed({"sh.600000": quote()})
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0, "reason": "突破"}
    ], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=quotes)

    assert result["status"] == "ok", result
    assert result["fallback"] is False
    run = conn.execute("SELECT * FROM ai_review_runs").fetchone()
    assert run["status"] == "ok"
    assert run["wakeup_id"] == watcher
    assert len(run["input_sha256"]) == 64
    assert len(run["output_sha256"]) == 64
    assert sha256_json(json.loads(run["input_json"])) == run["input_sha256"]
    assert run["output_sha256"] == sha256_json(json.loads(run["raw_output"]))
    assert wake_row(conn, watcher)["status"] == "completed"
    assert wake_row(conn, watcher)["completed_at"]
    assert conn.execute("SELECT COUNT(*) n FROM ai_review_runs").fetchone()["n"] == 1

    order = conn.execute("SELECT * FROM orders").fetchone()
    assert order["side"] == "buy" and order["code"] == "sh.600000"
    assert order["status"] == "filled"
    decision_at = datetime.fromisoformat(order["decision_at"])
    assert decision_at.tzinfo is not None
    trade = conn.execute("SELECT * FROM trades").fetchone()
    assert trade["price_source"] == "realtime_snapshot"
    trade_at = datetime.fromisoformat(trade["trade_at"])
    assert trade_at > decision_at
    assert trade_at.astimezone(SH).date().isoformat() == "2026-11-30"
    snap = conn.execute(
        "SELECT * FROM account_daily ORDER BY date DESC LIMIT 1").fetchone()
    assert snap is not None and snap["market_value"] > 0
    assert snap["total_assets"] == pytest.approx(
        conn.execute("SELECT cash FROM account").fetchone()["cash"]
        + snap["market_value"], abs=0.01)

    wakeups = conn.execute("SELECT * FROM ai_wakeups ORDER BY id").fetchall()
    assert len(wakeups) == 2
    planned = wakeups[1]
    assert planned["source"] == "wakeup" and planned["status"] == "pending"
    assert datetime.fromisoformat(planned["scheduled_at"]) == \
        decision_at + timedelta(minutes=50)


def test_fill_price_is_post_decision_latest_not_day_open(conn, cfg, monkeypatch):
    """B1：执行价必须是决策后快照的最新价，而不是当日开盘价。"""
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0, "reason": "突破"}
    ], "next_review": _next_review(50)})
    # 当日开盘 10.10 与决策后最新价 10.80 明显不同。
    quotes = QuoteFeed({"sh.600000": quote(latest=10.8, open_=10.1,
                                           high=10.85, low=10.05)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=quotes)

    assert result["status"] == "ok"
    order = conn.execute("SELECT * FROM orders").fetchone()
    trade = conn.execute("SELECT * FROM trades").fetchone()
    assert order["status"] == "filled"
    assert order["filled_price"] == pytest.approx(10.8)
    assert trade["price"] == pytest.approx(10.8)
    assert trade["price_source"] == "realtime_snapshot"
    assert datetime.fromisoformat(trade["trade_at"]) > \
        datetime.fromisoformat(order["decision_at"])


def test_after_close_wake_fills_at_latest_close(conn, cfg, monkeypatch):
    """B1：收盘后唤醒同样按决策后最新价（收盘价）成交，不用早盘开盘价。"""
    seed_screen(conn)
    evening = datetime(2026, 11, 30, 18, 50, tzinfo=SH)
    watcher = seed_wake(conn, evening)
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0}],
        "next_review": _next_review(60)})
    quotes = QuoteFeed({"sh.600000": quote(latest=10.9, open_=10.1,
                                           high=10.95, low=10.05)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(start=evening), quotes=quotes)

    assert result["status"] == "ok"
    order = conn.execute("SELECT * FROM orders").fetchone()
    assert order["filled_price"] == pytest.approx(10.9)


def test_limit_checks_use_post_decision_latest_not_open(conn, cfg, monkeypatch):
    """B1：涨跌停/可成交判定必须用决策后最新价：开盘未涨停但现已涨停不可成交。"""
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0}],
        "next_review": _next_review(50)})
    # 开盘 10.10 低于涨停价 11.00，但决策后最新价已到 11.00（涨停）。
    quotes = QuoteFeed({"sh.600000": quote(latest=11.0, open_=10.1,
                                           high=11.0, low=10.05,
                                           preclose=10.0)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=quotes)

    assert result["status"] == "ok"
    assert conn.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 0
    order = conn.execute("SELECT * FROM orders").fetchone()
    assert order["status"] != "filled"
    attempt = conn.execute("SELECT * FROM order_attempts").fetchone()
    assert attempt is not None and "涨停" in attempt["reason"]


def test_execution_bar_uses_latest_as_fill_price_and_keeps_snapshot_open(conn):
    """B1：执行 bar 的成交价字段是 latest；日开盘价仅作 provenance 保留。"""
    from backend.ai_analysis.wakeup import _bar_from_quote
    bar = _bar_from_quote(conn, "sh.600000",
                          quote(latest=10.8, open_=10.1), "2026-11-30")
    assert bar["open"] == pytest.approx(10.8)
    assert bar["close"] == pytest.approx(10.8)
    assert bar["preclose"] == pytest.approx(10.0)
    assert bar["snapshot_open"] == pytest.approx(10.1)
    # 真实 latest/high/low/preclose 缺一不可，绝不合成
    assert _bar_from_quote(conn, "sh.600000",
                           {"latest": 10.8, "preclose": 10.0}, "2026-11-30") is None
    assert _bar_from_quote(
        conn, "sh.600000",
        {"latest": 10.8, "preclose": 10.0, "low": 10.0}, "2026-11-30") is None


def test_missing_execution_ohlc_fails_run_without_synthesis(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0}],
        "next_review": _next_review(50)})
    quotes = QuoteFeed({"sh.600000": {"latest": 10.2, "preclose": 10.0,
                                      "open": 10.1}})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=quotes)
    assert result["status"] == "failed"
    assert "行情" in result["error"]
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 0


def test_input_payload_is_real_and_hashes_canonical(conn, cfg, monkeypatch):
    seed_screen(conn, ("sh.600000", "sh.600001"))
    seed_holding(conn, "sh.600001")
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    quotes = QuoteFeed({"sh.600000": quote(latest=11.0),
                        "sh.600001": quote(latest=9.0)})
    client = FakeClient({"actions": [], "next_review": _next_review()})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=quotes)
    assert result["status"] == "ok"
    run = conn.execute("SELECT * FROM ai_review_runs").fetchone()
    payload = json.loads(run["input_json"])
    assert payload["account"]["cash"] == pytest.approx(100000 - 10005.1)
    assert payload["positions"][0]["code"] == "sh.600001"
    assert payload["quotes"]["sh.600000"]["latest"] == 11.0
    assert payload["quotes"]["sh.600001"]["latest"] == 9.0
    for entry in payload["quotes"].values():
        assert datetime.fromisoformat(entry["captured_at"]).tzinfo is not None
    assert payload["provenance"]["model"] == "fake-model"
    assert payload["provenance"]["prompt_version"]
    assert set(payload["allowed_codes"]["candidates"]) == {"sh.600000", "sh.600001"}
    assert set(payload["allowed_codes"]["held"]) == {"sh.600001"}
    assert canonical_json(payload) == run["input_json"]


def test_stored_input_equals_exact_ai_input_and_audit_is_separate(
        conn, cfg, monkeypatch):
    """N1：input_json/input_sha256 必须精确对应 AI 收到的内容，决策审计单独保存。"""
    import hashlib
    seed_screen(conn)
    seed_holding(conn, "sh.600001")
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    quotes = QuoteFeed({"sh.600000": quote(), "sh.600001": quote()})
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0},
        {"code": "sz.999999", "action": "buy", "weight": 0.1, "limit_price": 9999.0},
    ], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=quotes)
    assert result["status"] == "ok"

    run = conn.execute("SELECT * FROM ai_review_runs").fetchone()
    sent = client.calls[0][1]
    assert run["input_json"] == sent
    assert run["input_sha256"] == hashlib.sha256(sent.encode("utf-8")).hexdigest()
    payload = json.loads(sent)
    # 喂给 AI 的 payload 在调用后未被改写
    assert "decision_at" not in payload["provenance"]
    assert "rejected_actions" not in payload["provenance"]
    assert "next_review_fallback" not in payload["provenance"]

    stored = json.loads(run["raw_output"])
    assert stored["output"] == client.output
    audit = stored["audit"]
    assert audit["wakeup_id"] == watcher
    assert audit["next_review_fallback"] is False
    assert any("sz.999999" in item for item in audit["rejected_actions"])
    assert datetime.fromisoformat(audit["decision_at"]).tzinfo is not None
    assert run["output_sha256"] == sha256_json(json.loads(run["raw_output"]))


def test_input_uses_latest_screen_on_or_before_today(conn, cfg, monkeypatch):
    seed_screen(conn, ("sh.600000",), run_date="2026-11-27")
    seed_screen(conn, ("sh.600001",), run_date="2026-12-01")  # 未来候选不得使用
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({"sh.600000": quote()}))
    assert result["status"] == "ok"
    payload = json.loads(
        conn.execute("SELECT input_json FROM ai_review_runs").fetchone()[0])
    assert payload["allowed_codes"]["candidates"] == ["sh.600000"]
    assert [c["code"] for c in payload["candidates"]] == ["sh.600000"]


def test_hold_only_writes_position_projection_and_no_orders(
        conn, cfg, monkeypatch):
    seed_screen(conn)
    seed_holding(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "hold", "reason": "趋势未坏"}
    ], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({"sh.600000": quote()}))

    assert result["status"] == "ok"
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 0
    decision = conn.execute("SELECT * FROM position_decisions").fetchone()
    assert decision["code"] == "sh.600000"
    assert decision["action"] == "hold"
    assert decision["reason"] == "趋势未坏"


def test_candidate_hold_is_observation_not_position(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "hold", "reason": "继续观察"}
    ], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))

    assert result["status"] == "ok"
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0
    assert conn.execute(
        "SELECT COUNT(*) n FROM position_decisions").fetchone()["n"] == 0
    raw = json.loads(conn.execute(
        "SELECT raw_output FROM ai_review_runs").fetchone()[0])
    audit = raw["audit"]
    assert audit["held_codes"] == []
    assert audit["is_fully_cash"] is True
    assert audit["quotes_total"] == 1
    assert audit["quotes_available"] == 0
    assert audit["quotes_missing"] == ["sh.600000"]
    payload = json.loads(conn.execute(
        "SELECT input_json FROM ai_review_runs").fetchone()[0])
    assert payload["account"]["position_count"] == 0
    assert payload["account"]["is_fully_cash"] is True


def test_missing_single_quotes_fall_back_to_bulk_snapshot(conn, cfg, monkeypatch):
    from backend.ai_analysis import wakeup as wakeup_mod
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "hold", "reason": "继续观察"}
    ], "next_review": _next_review(50)})
    monkeypatch.setattr(wakeup_mod, "fetch_realtime_bulk",
                        lambda codes: {"sh.600000": quote()})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))

    assert result["status"] == "ok"
    payload = json.loads(conn.execute(
        "SELECT input_json FROM ai_review_runs").fetchone()[0])
    entry = payload["quotes"]["sh.600000"]
    assert entry.get("available") is not False
    assert entry["latest"] == 10.2
    assert entry["source"] == "akshare_bulk_snapshot"
    audit = json.loads(conn.execute(
        "SELECT raw_output FROM ai_review_runs").fetchone()[0])["audit"]
    assert audit["quotes_available"] == 1
    assert audit["quotes_missing"] == []


def test_batch_quotes_are_preferred_and_keep_depth(conn, cfg, monkeypatch):
    from backend.ai_analysis import wakeup as wakeup_mod
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    batch_quote = dict(
        quote(), volume=1000.0, amount=10200.0,
        quote_date="2026-11-30", quote_time="10:00:00",
        bids=[{"price": 10.19, "volume": 100}],
        asks=[{"price": 10.21, "volume": 200}])
    monkeypatch.setattr(
        wakeup_mod, "fetch_realtime_batch",
        lambda codes: {code: dict(batch_quote) for code in codes})
    feed = QuoteFeed({})
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "hold", "reason": "继续观察"}
    ], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=feed)

    assert result["status"] == "ok"
    assert feed.calls == []  # 批量源已覆盖，不再逐只请求
    payload = json.loads(conn.execute(
        "SELECT input_json FROM ai_review_runs").fetchone()[0])
    entry = payload["quotes"]["sh.600000"]
    assert entry["source"] == "sina_realtime"
    assert entry["quote_time"] == "10:00:00"
    assert entry["bids"][0] == {"price": 10.19, "volume": 100}
    assert entry["asks"][0] == {"price": 10.21, "volume": 200}


def test_execution_quotes_also_use_batch_source(conn, cfg, monkeypatch):
    from backend.ai_analysis import wakeup as wakeup_mod
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    clock = FakeClock()
    timestamps = []

    def batch_quotes(codes):
        reported = clock.current
        timestamps.append(reported)
        return {code: dict(quote(latest=10.2), quote_date=reported.date().isoformat(),
                           quote_time=reported.strftime("%H:%M:%S")) for code in codes}

    monkeypatch.setattr(
        wakeup_mod, "fetch_realtime_batch", batch_quotes)
    feed = QuoteFeed({})
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1,
         "limit_price": 10.5, "reason": "突破"}
    ], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=clock, quotes=feed)

    assert result["status"] == "ok", result
    assert feed.calls == []
    order = conn.execute("SELECT * FROM orders").fetchone()
    assert order["status"] == "filled"
    assert order["filled_price"] == pytest.approx(10.2)
    trade = conn.execute("SELECT trade_at FROM trades").fetchone()
    assert datetime.fromisoformat(trade["trade_at"]) == timestamps[-1]


@pytest.mark.parametrize("quote_date,quote_time", [
    ("2026-11-29", "15:00:00"), ("2026-11-30", "09:59:00"),
])
def test_stale_batch_snapshot_is_not_used_for_execution(
        conn, cfg, monkeypatch, quote_date, quote_time):
    from backend.ai_analysis import wakeup as wakeup_mod
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    stale_quote = dict(quote(), quote_date=quote_date, quote_time=quote_time)
    monkeypatch.setattr(
        wakeup_mod, "fetch_realtime_batch",
        lambda codes: {code: dict(stale_quote) for code in codes})
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1,
         "limit_price": 10.5, "reason": "突破"}
    ], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(),
                        quotes=QuoteFeed({"sh.600000": quote()}))

    assert result["status"] == "failed"
    assert "无法获取真实执行行情" in result["error"]
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0
    payload = json.loads(conn.execute(
        "SELECT input_json FROM ai_review_runs").fetchone()[0])
    assert payload["quotes"]["sh.600000"].get("stale", False) == (quote_date != "2026-11-30")


def test_sell_held_uses_plan_sell_and_fills_same_day(conn, cfg, monkeypatch):
    seed_screen(conn)
    seed_holding(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "sell", "reason": "止盈"}
    ], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(),
                        quotes=QuoteFeed({"sh.600000": quote(latest=10.8)}))

    assert result["status"] == "ok"
    order = conn.execute("SELECT * FROM orders").fetchone()
    assert order["side"] == "sell" and order["status"] == "filled"
    assert order["planned_shares"] == 1000
    assert conn.execute("SELECT COUNT(*) n FROM position_lots").fetchone()["n"] == 0
    trade = conn.execute("SELECT * FROM trades").fetchone()
    assert trade["side"] == "sell"
    assert datetime.fromisoformat(trade["trade_at"]) > \
        datetime.fromisoformat(order["decision_at"])
    decision = conn.execute("SELECT * FROM position_decisions").fetchone()
    assert decision["action"] == "sell"


def test_reduce_held_sells_half(conn, cfg, monkeypatch):
    seed_screen(conn)
    seed_holding(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "reduce", "reason": "降低仓位"}
    ], "next_review": _next_review(50)})
    run_result(conn, watcher, cfg, client, monkeypatch,
               clock=FakeClock(), quotes=QuoteFeed({"sh.600000": quote()}))
    order = conn.execute("SELECT * FROM orders").fetchone()
    assert order["side"] == "sell" and order["planned_shares"] == 500
    assert conn.execute("SELECT SUM(shares) n FROM position_lots").fetchone()["n"] == 500


def test_unknown_code_and_overweight_are_rejected(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sz.999999", "action": "buy", "weight": 0.1, "limit_price": 9999.0},
        {"code": "sh.600000", "action": "buy", "weight": 0.5, "limit_price": 9999.0},
    ], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({"sh.600000": quote()}))
    assert result["status"] == "ok"
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0
    rejected = "；".join(result["rejected"])
    assert "sz.999999" in rejected
    assert "sh.600000" in rejected
    assert "上限" in rejected
    run = conn.execute("SELECT * FROM ai_review_runs").fetchone()
    assert run["status"] == "ok"
    assert "上限" in run["error"]


def test_duplicate_directions_produce_one_order(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0},
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0},
    ], "next_review": _next_review(50)})
    run_result(conn, watcher, cfg, client, monkeypatch,
               clock=FakeClock(), quotes=QuoteFeed({"sh.600000": quote()}))
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 1
    assert conn.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 1


def test_ai_failure_writes_failed_run_and_creates_retry_wake(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    clock = FakeClock()
    result = run_result(conn, watcher, cfg, FakeClient(error=AIError("接口断开")),
                        monkeypatch, clock=clock, quotes=QuoteFeed({}))

    assert result["status"] == "failed"
    assert "接口断开" in result["error"]
    run = conn.execute("SELECT * FROM ai_review_runs").fetchone()
    assert run["status"] == "failed"
    assert run["wakeup_id"] == watcher
    assert "接口断开" in run["error"]
    assert run["next_review_at"] == ""
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0

    failed = wake_row(conn, watcher)
    assert failed["status"] == "failed"
    assert "接口断开" in failed["last_error"]

    retry = wake_row(conn, result["retry_wakeup_id"])
    assert retry["id"] != watcher
    assert retry["status"] == "pending"
    assert retry["source"] == "retry"
    scheduled = datetime.fromisoformat(retry["scheduled_at"])
    attempted = datetime.fromisoformat(run["run_at"])
    assert scheduled - attempted == timedelta(minutes=cfg.wakeup_retry_minutes)


def test_retry_respects_pending_cap(conn, cfg, monkeypatch):
    cfg.wakeup_max_pending = 1
    seed_screen(conn)
    existing = seed_wake(conn, NOW + timedelta(hours=1))
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    result = run_result(conn, watcher, cfg, FakeClient(error=AIError("接口断开")),
                        monkeypatch, clock=FakeClock(), quotes=QuoteFeed({}))

    assert result["status"] == "failed"
    assert result["retry_wakeup_id"] is None
    assert [r["id"] for r in conn.execute(
        "SELECT id FROM ai_wakeups WHERE status='pending'")] == [existing]
    run = conn.execute("SELECT raw_output FROM ai_review_runs").fetchone()
    assert any("上限" in reason for reason in
               json.loads(run["raw_output"])["audit"]["retry_rejected"])


def test_no_ai_client_fails_terminal_without_retry_chain(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    result = run_result(conn, watcher, cfg, None, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))
    assert result["status"] == "failed"
    assert "AI 未配置" in result["error"] or "AI未配置" in result["error"]
    assert result["retry_wakeup_id"] is None
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) n FROM ai_review_runs").fetchone()["n"] == 1
    assert conn.execute("SELECT COUNT(*) n FROM ai_wakeups").fetchone()["n"] == 1
    assert wake_row(conn, watcher)["status"] == "failed"


def test_quote_failure_fails_run_without_orders(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0}
    ], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(),
                        quotes=QuoteFeed({"sh.600000": None}))
    assert result["status"] == "failed"
    assert "行情" in result["error"]
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 0
    run = conn.execute("SELECT * FROM ai_review_runs").fetchone()
    assert run["status"] == "failed"
    assert run["wakeup_id"] == watcher
    failed = wake_row(conn, watcher)
    assert failed["status"] == "failed"
    retry = wake_row(conn, result["retry_wakeup_id"])
    assert retry["status"] == "pending" and retry["source"] == "retry"
    assert datetime.fromisoformat(retry["scheduled_at"]) - \
        datetime.fromisoformat(run["run_at"]) == timedelta(minutes=30)


def test_failure_then_due_retry_succeeds_once_without_duplicates(
        conn, cfg, monkeypatch):
    """B2：失败唤醒终态失败 -> 新的 retry 唤醒到期成功；只有一条 ok run、一笔成交。"""
    from backend.ai_analysis.wakeup import due_wakeups
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    first = run_result(conn, watcher, cfg, FakeClient(error=AIError("接口断开")),
                       monkeypatch, clock=FakeClock(),
                       quotes=QuoteFeed({"sh.600000": quote()}))
    assert first["status"] == "failed"
    retry_id = first["retry_wakeup_id"]
    retry_row = wake_row(conn, retry_id)
    retry_at = datetime.fromisoformat(retry_row["scheduled_at"])

    # 冷却期未到：两个唤醒都不该被执行
    assert [r["id"] for r in due_wakeups(conn, retry_at - timedelta(seconds=1))] == []
    assert [r["id"] for r in due_wakeups(conn, retry_at)] == [retry_id]

    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0}],
        "next_review": _next_review(50)})
    second = run_result(conn, retry_id, cfg, client, monkeypatch,
                        clock=FakeClock(start=retry_at + timedelta(seconds=1)),
                        quotes=QuoteFeed({"sh.600000": quote()}))
    assert second["status"] == "ok"
    assert conn.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 1
    runs = conn.execute(
        "SELECT wakeup_id,status FROM ai_review_runs ORDER BY id").fetchall()
    assert [(r["wakeup_id"], r["status"]) for r in runs] == [
        (watcher, "failed"), (retry_id, "ok")]
    assert wake_row(conn, watcher)["status"] == "failed"
    assert wake_row(conn, retry_id)["status"] == "completed"
    # 终态失败的唤醒永不再被调度
    assert watcher not in [
        r["id"] for r in due_wakeups(conn, retry_at + timedelta(days=1))]


def test_failed_wake_is_terminal_and_never_redecided(conn, cfg, monkeypatch):
    """B2：失败唤醒不会被同一 wake ID 重新执行，也不会重复写 run。"""
    from backend.ai_analysis.wakeup import due_wakeups
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    failing = FakeClient(error=AIError("接口断开"))
    first = run_result(conn, watcher, cfg, failing, monkeypatch,
                       clock=FakeClock(), quotes=QuoteFeed({}))
    assert first["status"] == "failed"
    assert len(failing.calls) == 1

    retry_client = FakeClient({"actions": []})
    again = run_result(conn, watcher, cfg, retry_client, monkeypatch,
                       clock=FakeClock(NOW + timedelta(minutes=5)),
                       quotes=QuoteFeed({}))
    assert again["status"] == "skipped"
    assert retry_client.calls == []
    assert conn.execute("SELECT COUNT(*) n FROM ai_review_runs").fetchone()["n"] == 1
    assert conn.execute("SELECT COUNT(*) n FROM ai_wakeups").fetchone()["n"] == 2
    # retry 未到期前，调度器找不到可执行唤醒（无 30 分钟死循环）
    assert [r["id"] for r in due_wakeups(conn, NOW + timedelta(minutes=5))] == []


def test_failure_retry_on_non_trading_gap_defers_to_next_open(
        conn, cfg, monkeypatch):
    """B2：重试目标落在非交易时段时顺延到下一交易日 09:35。"""
    friday_late = datetime(2026, 12, 4, 23, 49, tzinfo=SH)
    seed_screen(conn)
    watcher = seed_wake(conn, friday_late)
    result = run_result(conn, watcher, cfg, FakeClient(error=AIError("接口断开")),
                        monkeypatch, clock=FakeClock(start=friday_late),
                        quotes=QuoteFeed({}))
    assert result["status"] == "failed"
    retry = wake_row(conn, result["retry_wakeup_id"])
    assert datetime.fromisoformat(retry["scheduled_at"]) == \
        datetime(2026, 12, 7, 9, 35, tzinfo=SH)
    assert retry["source"] == "retry"


def test_invalid_output_marks_failed_run(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"next_review": _next_review(50)})  # 缺少 actions
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))
    assert result["status"] == "failed"
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0


def test_missing_next_review_uses_fallback_and_marks_run(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "hold", "reason": "继续"}]})
    seed_holding(conn)
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({"sh.600000": quote()}))
    assert result["status"] == "ok"
    assert result["fallback"] is True
    run = conn.execute("SELECT * FROM ai_review_runs").fetchone()
    stored = json.loads(run["raw_output"])
    assert stored["audit"]["next_review_fallback"] is True
    assert stored["output"]["actions"][0]["code"] == "sh.600000"
    # 审计信息不再混入喂给 AI 的输入（N1）
    payload = json.loads(run["input_json"])
    assert "next_review_fallback" not in payload["provenance"]
    assert "decision_at" not in payload["provenance"]
    planned = conn.execute(
        "SELECT * FROM ai_wakeups WHERE status='pending'").fetchone()
    decision_at = datetime.fromisoformat(run["run_at"])
    assert datetime.fromisoformat(planned["scheduled_at"]) == \
        decision_at + timedelta(minutes=60)
    assert planned["source"] == "fallback"


def _fail_once_on_run_write(monkeypatch):
    """首次审计写入失败（模拟 fills 之后的审计/DB 故障），随后恢复正常。"""
    from backend.ai_analysis import wakeup as wakeup_mod
    original = wakeup_mod._write_run_row
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        if calls["n"] == 0:
            calls["n"] += 1
            raise RuntimeError("simulated audit/DB failure after fills")
        return original(*args, **kwargs)

    monkeypatch.setattr(wakeup_mod, "_write_run_row", flaky)
    return calls


def test_audit_write_failure_rolls_back_orders_trades_and_retries_once(
        conn, cfg, monkeypatch):
    """B3：审计写入失败必须回滚全部订单/成交/账户，只留一条 failed run + retry 唤醒。"""
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    calls = _fail_once_on_run_write(monkeypatch)
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0}],
        "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(),
                        quotes=QuoteFeed({"sh.600000": quote()}))

    assert calls["n"] == 1
    assert result["status"] == "failed"
    assert "simulated audit" in result["error"]
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) n FROM position_lots").fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) n FROM order_attempts").fetchone()["n"] == 0
    assert get_account(conn)["cash"] == pytest.approx(100000)

    runs = conn.execute(
        "SELECT wakeup_id,status FROM ai_review_runs").fetchall()
    assert [(r["wakeup_id"], r["status"]) for r in runs] == [(watcher, "failed")]
    assert wake_row(conn, watcher)["status"] == "failed"
    retry = wake_row(conn, result["retry_wakeup_id"])
    assert retry["status"] == "pending" and retry["source"] == "retry"
    assert retry["id"] != watcher


def test_process_crash_before_commit_leaves_no_fills_and_recovery_decides_once(
        tmp_path, cfg, monkeypatch):
    """B3：进程在写审计前崩溃 -> 无未记录成交；租约过期后恢复只再决策一次。"""
    from backend.ai_analysis import wakeup as wakeup_mod
    from backend.ai_analysis.wakeup import due_wakeups
    db = tmp_path / "nine-quarter.db"
    setup = _file_db(db)
    seed_screen(setup)
    watcher = seed_wake(setup, NOW - timedelta(minutes=1))
    setup.close()
    cfg.data_dir = tmp_path
    original = wakeup_mod._write_run_row

    def crash(*args, **kwargs):
        raise SystemExit("process died before commit")

    monkeypatch.setattr(wakeup_mod, "_write_run_row", crash)
    monkeypatch.setattr(wakeup_mod, "_now", FakeClock())
    monkeypatch.setattr(wakeup_mod, "fetch_realtime",
                        QuoteFeed({"sh.600000": quote()}))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0}],
        "next_review": _next_review(50)})
    worker = connect(db)
    with pytest.raises(SystemExit):
        wakeup_mod.run_wakeup(worker, cfg, watcher, client)
    worker.close()  # 模拟进程终止：未提交的事务随连接回滚

    check = connect(db)
    try:
        assert check.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 0
        assert check.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 0
        assert check.execute(
            "SELECT COUNT(*) n FROM ai_review_runs").fetchone()["n"] == 0
        assert check.execute(
            "SELECT status FROM ai_wakeups WHERE id=?", (watcher,)).fetchone()[0] \
            == "running"
        # 活跃租约期间不重复调度
        now_utc = datetime.now(timezone.utc)
        assert watcher not in [r["id"] for r in due_wakeups(check, now_utc)]

        # 租约过期 -> 崩溃遗留的 running 唤醒可被恢复执行
        check.execute(
            "UPDATE job_runs SET lease_until=? WHERE job_name=?",
            ((now_utc - timedelta(minutes=1)).isoformat(),
             f"ai-wakeup:{watcher}"))
        check.commit()
        assert watcher in [r["id"] for r in due_wakeups(check, now_utc)]

        monkeypatch.setattr(wakeup_mod, "_write_run_row", original)
        monkeypatch.setattr(wakeup_mod, "_now", FakeClock(NOW + timedelta(minutes=1)))
        recovered = wakeup_mod.run_wakeup(check, cfg, watcher, client)
        assert recovered["status"] == "ok"
        assert check.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 1
        assert check.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 1
        runs = check.execute(
            "SELECT wakeup_id,status FROM ai_review_runs").fetchall()
        assert [(r["wakeup_id"], r["status"]) for r in runs] == [(watcher, "ok")]
        assert check.execute(
            "SELECT status FROM ai_wakeups WHERE id=?", (watcher,)).fetchone()[0] \
            == "completed"
        # 崩溃那次的决策从未落库，恢复成功后再执行不会重复决策
        assert len(client.calls) == 2
        again = wakeup_mod.run_wakeup(check, cfg, watcher, client)
        assert again["status"] == "skipped"
        assert len(client.calls) == 2
        assert check.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 1
    finally:
        check.close()


def test_scheduler_style_due_run_executes_once(conn, cfg, monkeypatch):
    from backend.ai_analysis import wakeup as wakeup_mod
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0}],
        "next_review": _next_review(50)})
    monkeypatch.setattr(wakeup_mod, "_now", FakeClock())
    monkeypatch.setattr(wakeup_mod, "fetch_realtime",
                        QuoteFeed({"sh.600000": quote()}))
    first = wakeup_mod.run_wakeup(conn, cfg, watcher, client)
    second = wakeup_mod.run_wakeup(conn, cfg, watcher, client)
    assert first["status"] == "ok"
    assert second["status"] == "skipped"
    assert conn.execute("SELECT COUNT(*) n FROM ai_review_runs").fetchone()["n"] == 1
    assert conn.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"] == 1


def test_active_foreign_lease_prevents_execution(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    assert acquire_job(conn, f"ai-wakeup:{watcher}", "2026-11-30", "other")
    client = FakeClient({"actions": [], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))
    assert result["status"] == "skipped"
    assert client.calls == []
    assert conn.execute("SELECT COUNT(*) n FROM ai_review_runs").fetchone()["n"] == 0
    assert wake_row(conn, watcher)["status"] == "pending"


def test_stale_running_wake_can_execute_after_lease_expiry(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=10), status="running")
    conn.execute(
        "INSERT INTO job_runs(job_name,biz_date,started_at,status,owner,lease_until) "
        "VALUES (?, '2026-11-30','now','running','dead',?)",
        (f"ai-wakeup:{watcher}",
         (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()))
    conn.commit()
    client = FakeClient({"actions": [], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))
    assert result["status"] == "ok"
    assert conn.execute("SELECT COUNT(*) n FROM ai_review_runs").fetchone()["n"] == 1
    assert wake_row(conn, watcher)["status"] == "completed"


def test_non_trading_day_wake_is_deferred_not_consumed(conn, cfg, monkeypatch):
    seed_screen(conn)
    sunday = datetime(2026, 11, 29, 14, 0, tzinfo=SH)
    watcher = seed_wake(conn, sunday)
    client = FakeClient({"actions": [], "next_review": _next_review(50)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(sunday), quotes=QuoteFeed({}))
    assert result["status"] == "deferred"
    assert client.calls == []
    row = wake_row(conn, watcher)
    assert row["status"] == "pending"
    assert datetime.fromisoformat(row["scheduled_at"]) == \
        datetime(2026, 11, 30, 9, 35, tzinfo=SH)
    assert conn.execute("SELECT COUNT(*) n FROM ai_review_runs").fetchone()["n"] == 0


def test_run_due_wakeups_uses_configured_client(conn, cfg, monkeypatch, tmp_path):
    from backend.ai_analysis import wakeup as wakeup_mod
    db = tmp_path / "nine-quarter.db"
    setup = connect(db)
    setup.executescript(SCHEMA)
    ensure_account(setup, 100000)
    setup.executemany("INSERT INTO trade_calendar(date,is_trading_day) VALUES (?,?)",
                      [("2026-11-30", 1)])
    setup.commit()
    watcher = seed_wake(setup, NOW - timedelta(minutes=1))
    setup.close()
    cfg.data_dir = tmp_path

    client = FakeClient({"actions": [], "next_review": _next_review(50)})
    monkeypatch.setattr(wakeup_mod, "make_client", lambda cfg: client)
    monkeypatch.setattr(wakeup_mod, "_now", FakeClock())
    monkeypatch.setattr(wakeup_mod, "fetch_realtime", QuoteFeed({}))

    results = wakeup_mod.run_due_wakeups(cfg)

    assert [r["status"] for r in results] == ["ok"]
    check = connect(db)
    try:
        assert check.execute("SELECT COUNT(*) n FROM ai_review_runs").fetchone()["n"] == 1
    finally:
        check.close()


# ---------------------------------------------------------------- daily review scheduling

_REVIEW = {
    "summary": "昨日表现平稳",
    "correct_judgments": [],
    "mistakes": [],
    "uncertain": [],
    "improvements": [],
    "position_advice": [],
}


def _review_conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    ensure_account(c, 100000)
    c.execute("INSERT INTO daily_decisions(run_date,ai_status,created_at) "
              "VALUES ('2026-11-27','ok','now')")
    return c


def test_successful_review_schedules_first_wake(conn, tmp_path):
    c = _review_conn()
    try:
        output = dict(_REVIEW, next_review={"after_minutes": 50})
        client = FakeClient(output)
        now = datetime(2026, 11, 30, 18, 0, tzinfo=SH)
        result = run_review(c, client, "2026-11-30", "2026-11-27", tmp_path,
                            now=now)
        assert result["ai_status"] == "ok"
        assert result["wakeup_fallback"] is False
        row = c.execute("SELECT * FROM ai_wakeups").fetchone()
        assert row["source"] == "daily_review"
        assert datetime.fromisoformat(row["scheduled_at"]) == \
            now + timedelta(minutes=50)
    finally:
        c.close()


def test_review_schedules_multiple_wakes_and_returns_all(tmp_path):
    c = _review_conn()
    try:
        output = dict(_REVIEW, next_reviews=[
            {"after_minutes": 30}, {"after_minutes": 90}])
        now = datetime(2026, 11, 30, 18, 0, tzinfo=SH)
        result = run_review(c, FakeClient(output), "2026-11-30", "2026-11-27",
                            tmp_path, now=now)
        assert result["ai_status"] == "ok"
        assert result["wakeup_fallback"] is False
        assert len(result["next_wakeups_at"]) == 2
        assert len(result["next_wakeup_ids"]) == 2
        rows = c.execute(
            "SELECT id,scheduled_at FROM ai_wakeups ORDER BY scheduled_at"
        ).fetchall()
        assert len(rows) == 2
        assert [r["id"] for r in rows] == result["next_wakeup_ids"]
        assert result["next_wakeup_at"] == rows[0]["scheduled_at"]
    finally:
        c.close()


def test_review_weekend_wakes_collapsed_by_dedup(tmp_path):
    c = _review_conn()
    try:
        c.executemany("INSERT INTO trade_calendar(date,is_trading_day) VALUES (?,?)",
                      [("2026-11-28", 0), ("2026-11-29", 0), ("2026-11-30", 1)])
        c.commit()
        output = dict(_REVIEW, next_reviews=[
            {"next_review_at": "2026-11-28T14:00:00+08:00"},
            {"next_review_at": "2026-11-28T16:00:00+08:00"}])
        result = run_review(c, FakeClient(output), "2026-11-27", "2026-11-26",
                            tmp_path, now=datetime(2026, 11, 28, 14, 0, tzinfo=SH))
        assert len(result["next_wakeups_at"]) == 1
        assert result["next_wakeup_rejected"]
        assert c.execute(
            "SELECT COUNT(*) n FROM ai_wakeups").fetchone()["n"] == 1
    finally:
        c.close()


def test_review_without_schedule_uses_fallback_marked(tmp_path):
    c = _review_conn()
    try:
        client = FakeClient(dict(_REVIEW))
        now = datetime(2026, 11, 30, 18, 0, tzinfo=SH)
        result = run_review(c, client, "2026-11-30", "2026-11-27", tmp_path,
                            now=now)
        assert result["wakeup_fallback"] is True
        assert "兜底" in result["next_wakeup_reason"]
        row = c.execute("SELECT * FROM ai_wakeups").fetchone()
        assert datetime.fromisoformat(row["scheduled_at"]) == \
            now + timedelta(minutes=60)
    finally:
        c.close()


def test_failed_review_creates_no_wake(tmp_path):
    c = _review_conn()
    try:
        result = run_review(c, FakeClient(error=AIError("断开")),
                            "2026-11-30", "2026-11-27", tmp_path,
                            now=datetime(2026, 11, 30, 18, 0, tzinfo=SH))
        assert result["ai_status"] == "failed"
        assert c.execute("SELECT COUNT(*) n FROM ai_wakeups").fetchone()["n"] == 0
    finally:
        c.close()


def test_unconfigured_review_creates_no_wake(tmp_path):
    c = _review_conn()
    try:
        client = FakeClient(dict(_REVIEW, next_review={"after_minutes": 50}),
                            model="")
        result = run_review(c, client, "2026-11-30", "2026-11-27", tmp_path,
                            now=datetime(2026, 11, 30, 18, 0, tzinfo=SH))
        assert result["ai_status"] == "ok"
        assert result["next_wakeup_at"] is None
        assert c.execute("SELECT COUNT(*) n FROM ai_wakeups").fetchone()["n"] == 0
    finally:
        c.close()


def test_review_keeps_existing_validation_with_optional_schedule(tmp_path):
    c = _review_conn()
    try:
        output = dict(_REVIEW, next_review={"after_minutes": 1})
        result = run_review(c, FakeClient(output), "2026-11-30", "2026-11-27",
                            tmp_path, now=datetime(2026, 11, 30, 18, 0, tzinfo=SH))
        assert result["ai_status"] == "ok"
        assert result["wakeup_fallback"] is True
    finally:
        c.close()


def test_review_weekend_target_defers_to_next_open(tmp_path):
    c = _review_conn()
    try:
        c.executemany("INSERT INTO trade_calendar(date,is_trading_day) VALUES (?,?)",
                      [("2026-11-28", 0), ("2026-11-29", 0), ("2026-11-30", 1)])
        c.commit()
        output = dict(_REVIEW, next_review={
            "next_review_at": "2026-11-28T14:50:00+08:00"})
        result = run_review(c, FakeClient(output), "2026-11-27", "2026-11-26",
                            tmp_path,
                            now=datetime(2026, 11, 28, 14, 0, tzinfo=SH))
        assert result["ai_status"] == "ok"
        assert result["wakeup_fallback"] is False
        row = c.execute("SELECT * FROM ai_wakeups").fetchone()
        assert datetime.fromisoformat(row["scheduled_at"]) == \
            datetime(2026, 11, 30, 9, 35, tzinfo=SH)
        assert datetime.fromisoformat(result["next_wakeup_at"]) == \
            datetime(2026, 11, 30, 9, 35, tzinfo=SH)
    finally:
        c.close()


def test_review_rerun_does_not_duplicate_wake(tmp_path):
    c = _review_conn()
    try:
        client = FakeClient(dict(_REVIEW, next_review={"after_minutes": 50}))
        now = datetime(2026, 11, 30, 18, 0, tzinfo=SH)
        run_review(c, client, "2026-11-30", "2026-11-27", tmp_path, now=now)
        run_review(c, client, "2026-11-30", "2026-11-27", tmp_path, now=now)
        assert c.execute("SELECT COUNT(*) n FROM ai_wakeups").fetchone()["n"] == 1
    finally:
        c.close()


# ---------------------------------------------------------------- two connections

def _file_db(path):
    c = connect(path)
    c.executescript(SCHEMA)
    ensure_account(c, 100000)
    c.execute("INSERT INTO stocks(code,code_num,name,industry,type,status,updated_at) "
              "VALUES ('sh.600000','600000','浦发','银行','1','1','now')")
    c.executemany("INSERT INTO trade_calendar(date,is_trading_day) VALUES (?,?)",
                  [("2026-11-30", 1), ("2026-12-01", 1)])
    c.commit()
    return c


def test_two_connections_execute_one_wake_once(tmp_path, cfg, monkeypatch):
    from backend.ai_analysis import wakeup as wakeup_mod
    db = tmp_path / "nine-quarter.db"
    setup = _file_db(db)
    seed_screen(setup)
    watcher = seed_wake(setup, NOW - timedelta(minutes=1))
    setup.close()
    cfg.data_dir = tmp_path
    monkeypatch.setattr(wakeup_mod, "_now", FakeClock())
    monkeypatch.setattr(wakeup_mod, "fetch_realtime",
                        QuoteFeed({"sh.600000": quote()}))
    output = {"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1, "limit_price": 9999.0}],
        "next_review": _next_review(50)}
    barrier = threading.Barrier(2)

    def execute():
        c = connect(db)
        try:
            barrier.wait(timeout=5)
            return wakeup_mod.run_wakeup(c, cfg, watcher, FakeClient(output))
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: execute(), range(2)))

    statuses = sorted(r["status"] for r in results)
    assert statuses == ["ok", "skipped"]
    check = connect(db)
    try:
        assert check.execute(
            "SELECT COUNT(*) n FROM ai_review_runs").fetchone()["n"] == 1
        assert check.execute(
            "SELECT COUNT(*) n FROM trades").fetchone()["n"] == 1
        per_side = check.execute(
            "SELECT code,side,COUNT(*) n FROM orders GROUP BY code,side").fetchall()
        assert [(r["code"], r["side"], r["n"]) for r in per_side] == [
            ("sh.600000", "buy", 1)]
        assert check.execute(
            "SELECT COUNT(*) n FROM ai_wakeups WHERE status='completed'"
        ).fetchone()["n"] == 1
        assert check.execute(
            "SELECT COUNT(*) n FROM ai_wakeups WHERE status='pending'"
        ).fetchone()["n"] == 1
    finally:
        check.close()


# ---------------------------------------------------------------- prompts / config / scheduler

def test_wakeup_prompt_requires_actions_schedule_and_lists_codes():
    from backend.ai_analysis.prompts import WAKEUP_SYSTEM, WAKEUP_PROMPT_VERSION
    assert WAKEUP_PROMPT_VERSION
    for token in ("actions", "next_review", "candidate_codes", "held_codes"):
        assert token in WAKEUP_SYSTEM
    assert "不得" in WAKEUP_SYSTEM


def test_review_prompt_mentions_optional_next_review():
    from backend.ai_analysis.prompts import REVIEW_SYSTEM
    assert "next_review" in REVIEW_SYSTEM
    assert "position_advice" in REVIEW_SYSTEM


def test_settings_expose_wakeup_knobs():
    s = Settings()
    assert s.wakeup_retry_minutes == 30
    assert s.wakeup_lease_seconds > 0
    assert s.wakeup_max_pending == 5


def test_scheduler_registers_minute_wakeup_job(tmp_path, monkeypatch):
    from backend import scheduler as scheduler_mod
    from backend.scheduler import jobs as scheduler_jobs
    cfg = Settings()
    cfg.data_dir = tmp_path
    cfg.reports_dir = tmp_path / "reports"
    cfg.logs_dir = tmp_path / "logs"
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.setattr(scheduler_jobs, "schedule_startup_catchup", lambda cfg: False)
    scheduler_mod._scheduler = None
    try:
        sched = scheduler_jobs.start_scheduler(cfg)
        job = sched.get_job("wakeup")
        assert job is not None
        assert "minute='*'" in str(job.trigger)
    finally:
        scheduler_jobs.shutdown_scheduler()


def test_wakeup_safe_isolates_exceptions(tmp_path, monkeypatch):
    from backend.scheduler import jobs as scheduler_jobs
    from backend.ai_analysis import wakeup as wakeup_mod
    cfg = Settings()
    cfg.data_dir = tmp_path
    monkeypatch.delenv("DB_PATH", raising=False)
    monkeypatch.setattr(wakeup_mod, "run_due_wakeups",
                        lambda cfg: (_ for _ in ()).throw(RuntimeError("boom")))
    scheduler_jobs._wakeup_safe(cfg)  # 不得抛出


# ---------------------------------------------------------------- data priority

def test_wakeup_prompt_declares_optional_data_priority():
    from backend.ai_analysis.prompts import WAKEUP_SYSTEM
    assert "data_priority" in WAKEUP_SYSTEM
    assert "reason" in WAKEUP_SYSTEM


def test_normalize_data_priority_keeps_only_candidate_or_held_codes():
    from backend.ai_analysis.wakeup import normalize_data_priority
    codes, rejected = normalize_data_priority(
        {"data_priority": {"codes": ["sh.600000", "sh.600001", "sz.999999"],
                           "reason": "持仓优先"}},
        {"sh.600000"}, {"sh.600001"})
    assert codes == ["sh.600000", "sh.600001"]
    assert len(rejected) == 1 and "sz.999999" in rejected[0]


def test_normalize_data_priority_rejects_malformed_entries_and_dedupes():
    from backend.ai_analysis.wakeup import normalize_data_priority
    codes, rejected = normalize_data_priority(
        {"data_priority": {"codes": ["sh.600000", "sh.600000", 123, None, ""]}},
        {"sh.600000"}, set())
    assert codes == ["sh.600000"]
    assert len(rejected) == 4


def test_normalize_data_priority_absent_or_invalid_is_safe():
    from backend.ai_analysis.wakeup import normalize_data_priority
    assert normalize_data_priority({"actions": []}, {"sh.600000"}, set()) == ([], [])
    assert normalize_data_priority(None, {"sh.600000"}, set()) == ([], [])
    codes, rejected = normalize_data_priority(
        {"data_priority": "bad"}, {"sh.600000"}, set())
    assert codes == []
    assert rejected


def test_data_priority_persisted_in_raw_output_and_audited(
        conn, cfg, monkeypatch):
    seed_screen(conn)
    seed_holding(conn, "sh.600001")
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    output = {
        "actions": [],
        "next_review": _next_review(50),
        "data_priority": {"codes": ["sh.600000", "sh.600001", "sh.600002"],
                          "reason": "优先更新候选与持仓"},
    }
    client = FakeClient(output)
    quotes = QuoteFeed({"sh.600000": quote(), "sh.600001": quote()})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=quotes)
    assert result["status"] == "ok"

    stored = json.loads(conn.execute(
        "SELECT raw_output FROM ai_review_runs").fetchone()["raw_output"])
    assert stored["output"]["data_priority"] == output["data_priority"]
    audit = stored["audit"]
    assert audit["data_priority"] == ["sh.600000", "sh.600001"]
    assert any("sh.600002" in item for item in audit["data_priority_rejected"])


# ---------------------------------------------------------------- limit and cancel

def test_normalize_actions_accepts_limit_price_and_cancel():
    from backend.ai_analysis.wakeup import normalize_actions
    pending = {("sh.600000", "buy"): {"id": 1}}
    actions = normalize_actions(
        {"actions": [
            {"code": "sh.600000", "action": "buy", "weight": 0.1,
             "limit_price": 10.5, "reason": "限价买"},
            {"code": "sh.600000", "action": "cancel", "side": "buy",
             "reason": "改价"},
        ]},
        {"sh.600000"}, set(), pending)
    assert actions[0]["limit_price"] == pytest.approx(10.5)
    assert actions[1]["action"] == "cancel"
    assert actions[1]["side"] == "buy"
    assert actions[1]["order_id"] == 1


def test_normalize_actions_requires_buy_limit_price():
    from backend.ai_analysis.wakeup import normalize_actions
    actions = normalize_actions(
        {"actions": [{"code": "sh.600000", "action": "buy", "weight": 0.1}]},
        {"sh.600000"}, set())
    assert actions == []


def test_normalize_actions_rejects_invalid_limit_and_unknown_cancel():
    from backend.ai_analysis.wakeup import normalize_actions
    actions = normalize_actions(
        {"actions": [
            {"code": "sh.600000", "action": "buy", "weight": 0.1,
             "limit_price": 0},
            {"code": "sh.600000", "action": "cancel", "side": "buy"},
        ]},
        {"sh.600000"}, set(), {})
    assert actions == []


def test_wakeup_buy_limit_not_reached_keeps_order_pending(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "buy", "weight": 0.1,
         "limit_price": 9.5, "reason": "回踩买"}],
        "next_review": _next_review(60)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(),
                        quotes=QuoteFeed({"sh.600000": quote(latest=10.2)}))

    assert result["status"] == "ok"
    order = conn.execute("SELECT * FROM orders").fetchone()
    assert order["status"] == "pending"
    assert order["limit_price"] == pytest.approx(9.5)
    assert conn.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 0


def test_wakeup_cancel_pending_order(conn, cfg, monkeypatch):
    seed_screen(conn)
    oid = create_order(conn, "2026-11-27", "sh.600000", "浦发", "buy",
                       0.1, 1000, 10.0, "旧委托")
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [
        {"code": "sh.600000", "action": "cancel", "side": "buy",
         "reason": "逻辑失效"}],
        "next_review": _next_review(60)})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(),
                        quotes=QuoteFeed({"sh.600000": quote(latest=10.2)}))

    assert result["status"] == "ok"
    assert result["cancelled"] == 1
    order = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    assert order["status"] == "cancelled"
    assert "AI 撤销" in order["reason"]
    assert conn.execute("SELECT COUNT(*) n FROM trades").fetchone()["n"] == 0


class SeqClient(FakeClient):
    def __init__(self, outputs):
        super().__init__(None)
        self.outputs = list(outputs)

    def chat_json(self, system, user, retries=1):
        self.calls.append((system, user))
        return self.outputs[min(len(self.calls) - 1, len(self.outputs) - 1)]


def test_parse_multiple_next_reviews_dedupes_and_sorts():
    from backend.ai_analysis.wakeup import parse_next_reviews
    times, fallback, rejected = parse_next_reviews({
        "next_reviews": [{"after_minutes": 90}, {"after_minutes": 30},
                         {"after_minutes": 30}, {"after_minutes": 1}],
    }, NOW)
    assert fallback is False
    assert times == [NOW + timedelta(minutes=30), NOW + timedelta(minutes=90)]
    assert any("重复" in item for item in rejected)
    assert any("超出范围" in item for item in rejected)


def test_parse_next_reviews_caps_at_five_and_falls_back_when_all_invalid():
    from backend.ai_analysis.wakeup import parse_next_reviews
    times, fallback, rejected = parse_next_reviews({
        "next_reviews": [{"after_minutes": 20 + i} for i in range(7)],
    }, NOW)
    assert fallback is False
    assert len(times) == 5
    assert any("上限" in item for item in rejected)

    times, fallback, rejected = parse_next_reviews({
        "next_reviews": [{"after_minutes": 1}, {"next_review_at": "bad"}],
    }, NOW)
    assert fallback is True
    assert times == [NOW + timedelta(minutes=60)]
    assert len(rejected) == 2


def test_parse_next_reviews_accepts_legacy_single_review():
    from backend.ai_analysis.wakeup import parse_next_reviews
    times, fallback, _ = parse_next_reviews(
        {"next_review": {"after_minutes": 45}}, NOW)
    assert fallback is False
    assert times == [NOW + timedelta(minutes=45)]


def test_wakeup_schedules_multiple_future_wakes(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [], "next_reviews": [
        {"after_minutes": 30}, {"after_minutes": 90}]})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))
    assert result["status"] == "ok"
    assert len(result["next_wakeups_at"]) == 2
    assert len(result["next_wakeup_ids"]) == 2
    rows = conn.execute(
        "SELECT id,scheduled_at,source FROM ai_wakeups "
        "WHERE status='pending' ORDER BY scheduled_at").fetchall()
    assert len(rows) == 2
    assert [r["id"] for r in rows] == result["next_wakeup_ids"]
    run = conn.execute("SELECT * FROM ai_review_runs").fetchone()
    assert run["next_review_at"] == rows[0]["scheduled_at"]
    audit = json.loads(run["raw_output"])["audit"]
    assert audit["next_wakeups_at"] == result["next_wakeups_at"]
    assert audit["next_wakeup_ids"] == result["next_wakeup_ids"]
    assert audit["next_review_fallback"] is False


def test_wakeup_invalid_next_reviews_uses_single_fallback(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [], "next_reviews": [
        {"after_minutes": 1}, {"next_review_at": "bad"}]})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))
    assert result["status"] == "ok"
    assert result["fallback"] is True
    assert len(result["next_wakeups_at"]) == 1
    assert conn.execute(
        "SELECT COUNT(*) n FROM ai_wakeups WHERE status='pending'").fetchone()["n"] == 1


def test_wakeup_hides_chinext_candidates_below_five_hundred_thousand(
        conn, cfg, monkeypatch):
    seed_screen(conn, ("sh.600000", "sz.300001"))
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [], "next_review": _next_review()})
    run_result(conn, watcher, cfg, client, monkeypatch,
               clock=FakeClock(), quotes=QuoteFeed({}))
    payload = json.loads(
        conn.execute("SELECT input_json FROM ai_review_runs").fetchone()[0])
    assert [c["code"] for c in payload["candidates"]] == ["sh.600000"]
    assert payload["allowed_codes"]["candidates"] == ["sh.600000"]


def test_wakeup_shows_chinext_again_after_assets_reach_threshold(
        conn, cfg, monkeypatch):
    seed_screen(conn, ("sh.600000", "sz.300001"))
    conn.execute(
        "INSERT INTO account_daily(date,cash,market_value,total_assets,"
        "unrealized_pnl,realized_pnl,cum_return,peak_assets,max_drawdown) "
        "VALUES ('2026-11-27',600000,0,600000,0,0,0,600000,0)")
    conn.commit()
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [], "next_review": _next_review()})
    run_result(conn, watcher, cfg, client, monkeypatch,
               clock=FakeClock(), quotes=QuoteFeed({}))
    payload = json.loads(
        conn.execute("SELECT input_json FROM ai_review_runs").fetchone()[0])
    assert [c["code"] for c in payload["candidates"]] == [
        "sh.600000", "sz.300001"]
    assert "sz.300001" in payload["allowed_codes"]["candidates"]


def test_wakeup_research_round_uses_local_history_and_audits(
        conn, cfg, monkeypatch):
    seed_screen(conn)
    conn.execute(
        "INSERT INTO daily_bars(code,date,open,high,low,close,preclose,volume,"
        "amount,pct_chg) VALUES ('sh.600000','2026-11-27',10,10.5,9.9,10.2,10,"
        "100,1000,2.0)")
    conn.commit()
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = SeqClient([
        {"data_requests": [{"code": "sh.600000", "period": "week", "limit": 5}]},
        {"actions": [], "next_review": _next_review()},
    ])
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(),
                        quotes=QuoteFeed({"sh.600000": quote()}))
    assert result["status"] == "ok"
    assert result["research_rounds"] == 1
    assert len(client.calls) == 2
    run = conn.execute("SELECT * FROM ai_review_runs").fetchone()
    assert run["input_json"] == client.calls[1][1]
    assert "research_history" in json.loads(run["input_json"])
    audit = json.loads(run["raw_output"])["audit"]
    assert audit["research"][0]["requests"][0]["period"] == "week"
    assert audit["research"][0]["data"][0]["bars"][0]["close"] == 10.2


def test_wakeup_research_accepts_intraday_period(conn, cfg, monkeypatch):
    from backend.ai_analysis import wakeup as wakeup_mod
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = SeqClient([
        {"data_requests": [
            {"code": "sh.600000", "period": "5m", "limit": 30},
            {"code": "sh.600000", "period": "tick", "limit": 20},
        ]},
        {"actions": [], "next_review": _next_review()},
    ])
    seen = []
    monkeypatch.setattr(
        wakeup_mod, "build_intraday",
        lambda code, period, limit: seen.append((code, period, limit)) or {
            "code": code, "period": period, "trade_date": "2026-11-30",
            "is_today": True, "bars": [{"close": 10.2}],
            "summary": {"net_buy_volume": 100.0},
        })
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(),
                        quotes=QuoteFeed({"sh.600000": quote()}))
    assert result["status"] == "ok"
    assert result["research_rounds"] == 1
    assert seen == [("sh.600000", "5m", 30), ("sh.600000", "tick", 20)]
    audit = json.loads(conn.execute(
        "SELECT raw_output FROM ai_review_runs").fetchone()[0])["audit"]
    assert audit["research"][0]["requests"][0]["period"] == "5m"
    assert audit["research"][0]["data"][0]["is_today"] is True
    assert audit["research"][0]["data"][1]["summary"]["net_buy_volume"] == 100.0


def test_pending_order_code_gets_quote_and_research_access(
        conn, cfg, monkeypatch):
    from backend.ai_analysis import wakeup as wakeup_mod
    seed_screen(conn)
    create_order(conn, "2026-11-30", "sh.600001", "邯郸", "buy",
                 0.1, 100, 9.0, "昨日挂单", limit_price=9.0)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = SeqClient([
        {"data_requests": [
            {"code": "sh.600001", "period": "realtime"}]},
        {"actions": [], "next_review": _next_review()},
    ])
    seen = []
    monkeypatch.setattr(
        wakeup_mod, "build_intraday",
        lambda code, period, limit: seen.append((code, period, limit)) or {
            "code": code, "period": period, "quote": {"latest": 10.2},
            "is_today": True,
        })
    result = run_result(
        conn, watcher, cfg, client, monkeypatch, clock=FakeClock(),
        quotes=QuoteFeed({"sh.600000": quote(), "sh.600001": quote()}))
    assert result["status"] == "ok"
    assert seen == [("sh.600001", "realtime", 1)]
    payload = json.loads(conn.execute(
        "SELECT input_json FROM ai_review_runs").fetchone()[0])
    assert payload["allowed_codes"]["pending"] == ["sh.600001"]
    assert "sh.600001" in payload["quotes"]


def test_wakeup_input_lists_existing_schedule_and_skips_automatic_fallback(
        conn, cfg, monkeypatch):
    seed_screen(conn)
    first = seed_wake(conn, NOW + timedelta(minutes=30), reason="已有排表 A")
    second = seed_wake(conn, NOW + timedelta(hours=2), reason="已有排表 B")
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": []})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))
    assert result["status"] == "ok"
    assert result["fallback"] is False
    assert result["next_wakeups_at"] == []
    payload = json.loads(client.calls[0][1])
    assert {w["id"] for w in payload["scheduled_wakeups"]} == {first, second}
    assert conn.execute(
        "SELECT COUNT(*) n FROM ai_wakeups WHERE status='pending'"
    ).fetchone()["n"] == 2


def test_empty_next_reviews_means_no_addition(conn, cfg, monkeypatch):
    seed_screen(conn)
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [], "next_reviews": []})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))
    assert result["status"] == "ok"
    assert result["fallback"] is False
    assert result["next_wakeups_at"] == []
    assert conn.execute(
        "SELECT COUNT(*) n FROM ai_wakeups WHERE status='pending'"
    ).fetchone()["n"] == 0


def test_scheduler_dedupes_against_existing_pending_time(conn, cfg, monkeypatch):
    seed_screen(conn)
    target = NOW + timedelta(minutes=30)
    existing = seed_wake(conn, target, reason="已有同一时间")
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [], "next_reviews": [
        {"next_review_at": target.isoformat()}]})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))
    assert result["status"] == "ok"
    assert result["next_wakeups_at"] == []
    rows = conn.execute(
        "SELECT id FROM ai_wakeups WHERE status='pending'").fetchall()
    assert [r["id"] for r in rows] == [existing]
    assert result["next_reviews_rejected"]


def test_scheduler_respects_total_pending_cap(conn, cfg, monkeypatch):
    cfg.wakeup_max_pending = 3
    seed_screen(conn)
    seed_wake(conn, NOW + timedelta(minutes=20), reason="已有 1")
    seed_wake(conn, NOW + timedelta(minutes=40), reason="已有 2")
    watcher = seed_wake(conn, NOW - timedelta(minutes=1))
    client = FakeClient({"actions": [], "next_reviews": [
        {"after_minutes": 60}, {"after_minutes": 90},
        {"after_minutes": 120}]})
    result = run_result(conn, watcher, cfg, client, monkeypatch,
                        clock=FakeClock(), quotes=QuoteFeed({}))
    assert result["status"] == "ok"
    assert len(result["next_wakeups_at"]) == 1
    assert conn.execute(
        "SELECT COUNT(*) n FROM ai_wakeups WHERE status='pending'"
    ).fetchone()["n"] == 3
    assert any("上限" in item for item in result["next_reviews_rejected"])


def test_review_invalid_nonempty_schedule_uses_fallback(tmp_path):
    c = _review_conn()
    try:
        client = FakeClient({**_REVIEW, "next_reviews": ["无效时间"]})
        result = run_review(c, client, "2026-11-30", "2026-11-27", tmp_path,
                            now=NOW)
        assert result["ai_status"] == "ok"
        assert datetime.fromisoformat(result["next_wakeup_at"]) == NOW + timedelta(hours=1)
        assert result["next_wakeup_rejected"]
    finally:
        c.close()


def test_review_input_lists_existing_schedule_and_avoids_new_wake(tmp_path):
    c = _review_conn()
    try:
        existing = seed_wake(c, NOW + timedelta(minutes=30), reason="已有排表")
        client = FakeClient(dict(_REVIEW))
        result = run_review(c, client, "2026-11-30", "2026-11-27", tmp_path,
                            now=NOW)
        assert result["ai_status"] == "ok"
        payload = json.loads(client.calls[0][1])
        assert [w["id"] for w in payload["scheduled_wakeups"]] == [existing]
        assert result["next_wakeup_at"] is None
        assert result["next_wakeups_at"] == []
        assert c.execute(
            "SELECT COUNT(*) n FROM ai_wakeups WHERE status='pending'"
        ).fetchone()["n"] == 1
    finally:
        c.close()
