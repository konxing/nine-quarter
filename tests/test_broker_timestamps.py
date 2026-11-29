"""带时间戳订单与同日行情成交：时点、日历、等待日和原子性回归测试。"""
import sqlite3

import pytest

from backend.db import SCHEMA
from backend.simulation.account import ensure_account, get_account, record_buy
from backend.simulation.broker import create_order, process_pending_orders
from backend.simulation.rules import trade_costs


DECISION_AT = "2026-11-10T10:00:00+08:00"
QUOTE_AT = "2026-11-10T10:01:00+08:00"


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    ensure_account(c, 100000)
    yield c
    c.close()


def bar(open=10.0, high=10.5, low=9.8, close=10.2, preclose=10.0,
        volume=1_000_000, status=1, trade_at=None):
    result = dict(open=open, high=high, low=low, close=close, preclose=preclose,
                  volume=volume, trade_status=status)
    if trade_at is not None:
        result["trade_at"] = trade_at
    return result


def status(conn, order_id):
    return conn.execute(
        "SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()[0]


def order(conn, decision_at=DECISION_AT, decision="2026-11-10",
          code="sh.600000", side="buy", shares=1000):
    return create_order(conn, decision, code, "测试股", side, 0.1, shares,
                        10.0, "盘中决策", decision_at=decision_at)


def assert_time_guard_pending(conn, order_id):
    row = conn.execute(
        "SELECT status,wait_days FROM orders WHERE id=?", (order_id,)).fetchone()
    assert (row["status"], row["wait_days"]) == ("pending", 0)
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM order_attempts WHERE order_id=?",
        (order_id,)).fetchone()[0] == 0


def test_same_day_fill_requires_quote_after_decision(conn):
    oid = order(conn)
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at=QUOTE_AT)})

    assert status(conn, oid) == "filled"
    stored_order = conn.execute(
        "SELECT decision_at FROM orders WHERE id=?", (oid,)).fetchone()
    assert stored_order["decision_at"] == DECISION_AT
    assert conn.execute("SELECT trade_at FROM trades").fetchone()[0] == QUOTE_AT


def test_same_day_quote_before_decision_is_rejected(conn):
    oid = order(conn)
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at="2026-11-10T09:59:00+08:00")})

    assert status(conn, oid) == "pending"
    assert_time_guard_pending(conn, oid)


def test_same_day_quote_equal_to_decision_is_rejected(conn):
    oid = order(conn)
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at=DECISION_AT)})

    assert_time_guard_pending(conn, oid)


@pytest.mark.parametrize(("decision_at", "quote_at"), [
    ("not-a-timestamp", QUOTE_AT),
    ("2026-11-10T10:00:00", QUOTE_AT),
    ("2026-11-10", QUOTE_AT),
    (None, QUOTE_AT),
    (DECISION_AT, "not-a-timestamp"),
    (DECISION_AT, "2026-11-10T10:01:00"),
    (DECISION_AT, "2026-11-10"),
    (DECISION_AT, None),
], ids=["malformed-decision", "naive-decision", "date-only-decision",
        "missing-decision", "malformed-quote", "naive-quote",
        "date-only-quote", "missing-quote"])
def test_same_day_fill_rejects_unreliable_timestamps(conn, decision_at, quote_at):
    oid = order(conn, decision_at=decision_at)
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at=quote_at)})

    assert_time_guard_pending(conn, oid)


def test_same_day_fill_compares_normalized_instants_across_offsets(conn):
    oid = order(conn)
    quote_at = "2026-11-10T02:01:00Z"
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at=quote_at)})

    assert status(conn, oid) == "filled"
    assert conn.execute("SELECT trade_at FROM trades").fetchone()[0] == quote_at


def test_lexically_later_quote_can_still_precede_decision_instant(conn):
    oid = order(conn, decision_at="2026-11-10T09:00:00Z")
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at=DECISION_AT)})

    assert_time_guard_pending(conn, oid)


def test_same_day_quote_must_have_matching_shanghai_calendar_date(conn):
    oid = order(conn)
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at="2026-11-10T16:01:00+00:00")})

    assert_time_guard_pending(conn, oid)


def test_legacy_order_is_next_day_only_without_timestamps(conn):
    oid = order(conn, decision_at=None)
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at=QUOTE_AT)})
    assert_time_guard_pending(conn, oid)

    process_pending_orders(conn, "2026-11-11", {"sh.600000": bar()})

    assert status(conn, oid) == "filled"
    trade = conn.execute(
        "SELECT o.decision_date,t.trade_date,t.trade_at FROM trades t "
        "JOIN orders o ON o.id=t.order_id").fetchone()
    assert (trade["decision_date"], trade["trade_date"], trade["trade_at"]) == (
        "2026-11-10", "2026-11-11", None)


def test_next_day_fill_with_decision_timestamp_needs_no_quote_timestamp(conn):
    oid = order(conn)
    process_pending_orders(conn, "2026-11-11", {"sh.600000": bar()})

    assert status(conn, oid) == "filled"
    assert conn.execute("SELECT trade_at FROM trades").fetchone()[0] is None


def test_polling_stale_quote_does_not_consume_waiting_day(conn):
    oid = order(conn)
    stale_bar = bar(trade_at="2026-11-10T09:59:00+08:00")
    for _ in range(4):
        assert process_pending_orders(
            conn, "2026-11-10", {"sh.600000": stale_bar}) == []
        assert_time_guard_pending(conn, oid)

    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at=QUOTE_AT)})
    assert status(conn, oid) == "filled"
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1


def test_create_order_remains_idempotent_with_decision_timestamp(conn):
    oid = order(conn)
    duplicate = create_order(conn, "2026-11-10", "sh.600000", "测试股", "buy",
                             0.1, 500, 10.0, "重复决策")

    assert duplicate == oid
    row = conn.execute(
        "SELECT decision_at,planned_shares FROM orders WHERE id=?", (oid,)).fetchone()
    assert (row["decision_at"], row["planned_shares"]) == (DECISION_AT, 1000)
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_same_day_sell_still_enforces_t1_before_timestamped_fill(conn):
    record_buy(conn, "sh.600000", "2026-11-10", 1000, 10.0,
               trade_costs(10000, "buy"))
    conn.commit()
    oid = order(conn, side="sell")

    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(open=10.5, trade_at=QUOTE_AT)})

    assert status(conn, oid) == "pending"
    assert conn.execute(
        "SELECT wait_days FROM orders WHERE id=?", (oid,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
    assert conn.execute(
        "SELECT shares FROM position_lots").fetchone()[0] == 1000

    process_pending_orders(conn, "2026-11-11", {"sh.600000": bar(open=10.5)})
    assert status(conn, oid) == "filled"
    assert conn.execute("SELECT trade_at FROM trades").fetchone()[0] is None


def test_same_day_timestamp_does_not_bypass_limit_up_risk_check(conn):
    oid = order(conn)
    quote = bar(open=11.0, high=11.0, low=10.6, preclose=10.0, trade_at=QUOTE_AT)

    for _ in range(4):
        process_pending_orders(conn, "2026-11-10", {"sh.600000": quote})

    row = conn.execute(
        "SELECT status,wait_days FROM orders WHERE id=?", (oid,)).fetchone()
    assert (row["status"], row["wait_days"]) == ("pending", 1)
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM order_attempts WHERE order_id=?",
        (oid,)).fetchone()[0] == 1


def test_same_day_buy_trade_failure_rolls_back_timestamped_fill(conn):
    oid = order(conn)
    cash_before = get_account(conn)["cash"]
    conn.execute("""
        CREATE TRIGGER reject_trade BEFORE INSERT ON trades
        BEGIN SELECT RAISE(ABORT, 'forced ledger failure'); END;
    """)

    with pytest.raises(sqlite3.DatabaseError, match="forced ledger failure"):
        process_pending_orders(conn, "2026-11-10", {
            "sh.600000": bar(trade_at=QUOTE_AT)})

    assert get_account(conn)["cash"] == cash_before
    assert conn.execute("SELECT COUNT(*) FROM position_lots").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
    assert_time_guard_pending(conn, oid)
    assert conn.execute(
        "SELECT decision_at FROM orders WHERE id=?", (oid,)).fetchone()[0] == DECISION_AT

    conn.execute("DROP TRIGGER reject_trade")
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at=QUOTE_AT)})

    assert status(conn, oid) == "filled"
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
    assert conn.execute("SELECT trade_at FROM trades").fetchone()[0] == QUOTE_AT
    assert get_account(conn)["cash"] < cash_before
    assert process_pending_orders(conn, "2026-11-10", {
        "sh.600000": bar(trade_at=QUOTE_AT)}) == []
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
