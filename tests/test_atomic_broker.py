"""原子成交、并发认领和成交时仓位上限的回归测试。"""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading

import pytest

from backend.db import SCHEMA, connect
from backend.simulation import broker
from backend.simulation.account import ensure_account, get_account, record_buy, record_sell
from backend.simulation.broker import create_order, process_pending_orders
from backend.simulation.rules import trade_costs


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    ensure_account(c, 100000)
    yield c
    c.close()


def bar(open=10.0, high=10.5, low=9.8, close=10.2, preclose=10.0,
        volume=1_000_000, status=1):
    return dict(open=open, high=high, low=low, close=close, preclose=preclose,
                volume=volume, trade_status=status)


def buy_order(conn, shares=1000, decision="2026-11-09", code="sh.600000"):
    return create_order(conn, decision, code, "测试股", "buy", 0.1,
                        shares, 10.0, "测试")


def status(conn, order_id):
    return conn.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()[0]


def fail_after_account_mutation(*args, **kwargs):
    raise RuntimeError("成交记录阶段故障")


def test_buy_trade_failure_rolls_back_cash_lot_and_claim(conn, monkeypatch):
    order_id = buy_order(conn)
    cash_before = get_account(conn)["cash"]
    monkeypatch.setattr(broker, "_record_trade", fail_after_account_mutation)

    with pytest.raises(RuntimeError, match="成交记录阶段故障"):
        process_pending_orders(conn, "2026-11-10", {"sh.600000": bar()})

    assert get_account(conn)["cash"] == cash_before
    assert conn.execute("SELECT COUNT(*) FROM position_lots").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
    assert status(conn, order_id) == "pending"


def test_sell_trade_failure_rolls_back_cash_lot_and_claim(conn, monkeypatch):
    record_buy(conn, "sh.600000", "2026-11-06", 1000, 10.0,
               trade_costs(10000, "buy"))
    conn.commit()
    cash_before = get_account(conn)["cash"]
    order_id = create_order(conn, "2026-11-09", "sh.600000", "测试股",
                            "sell", 0.0, 1000, 10.0, "止盈")
    monkeypatch.setattr(broker, "_record_trade", fail_after_account_mutation)

    with pytest.raises(RuntimeError, match="成交记录阶段故障"):
        process_pending_orders(conn, "2026-11-10", {"sh.600000": bar(open=10.5)})

    assert get_account(conn)["cash"] == cash_before
    assert conn.execute("SELECT shares FROM position_lots").fetchone()[0] == 1000
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
    assert status(conn, order_id) == "pending"


def test_account_mutations_can_be_rolled_back_by_caller(conn):
    record_buy(conn, "sh.600000", "2026-11-06", 1000, 10.0,
               trade_costs(10000, "buy"))
    assert get_account(conn)["cash"] < 100000

    conn.rollback()

    assert get_account(conn)["cash"] == 100000
    assert conn.execute("SELECT COUNT(*) FROM position_lots").fetchone()[0] == 0


def test_gap_up_buy_is_capped_at_execution_equity(conn):
    record_buy(conn, "sh.600000", "2026-11-06", 1500, 10.0,
               trade_costs(15000, "buy"))
    conn.commit()
    order_id = buy_order(conn, shares=1000)

    events = process_pending_orders(
        conn, "2026-11-10", {"sh.600000": bar(open=12.0, high=12.5,
                                               low=11.8, close=12.2, preclose=11.5)},
        max_position_weight=0.20)

    assert len(events) == 1
    trade = conn.execute("SELECT * FROM trades").fetchone()
    # 执行价 12 时原持仓市值 18,000；账户权益约 102,994.85，
    # 20% 上限约 20,598.97，仅余约 2,598.97，可买 200 股。
    assert trade["shares"] == 200
    position_value = conn.execute(
        "SELECT SUM(shares) FROM position_lots").fetchone()[0] * 12.0
    equity = get_account(conn)["cash"] + position_value
    assert position_value / equity <= 0.20
    assert status(conn, order_id) == "filled"


def test_position_cap_uses_post_fee_equity(conn):
    order_id = buy_order(conn, shares=2000)

    events = process_pending_orders(
        conn, "2026-11-10", {"sh.600000": bar()},
        max_position_weight=0.20)

    trade = conn.execute("SELECT shares FROM trades").fetchone()
    # 20,000 元仓位叠加费用后处于上限边缘，保守取整必须降到 1,900 股。
    assert trade["shares"] == 1900
    assert status(conn, order_id) == "filled"
    assert len(events) == 1


def test_no_remaining_position_room_keeps_order_pending(conn):
    record_buy(conn, "sh.600000", "2026-11-06", 2000, 10.0,
               trade_costs(20000, "buy"))
    conn.commit()
    order_id = buy_order(conn, shares=100)

    events = process_pending_orders(
        conn, "2026-11-10", {"sh.600000": bar(open=12.0, high=12.5,
                                               low=11.8, close=12.2, preclose=11.5)},
        max_position_weight=0.20)

    assert events[0]["action"] == "pending"
    assert "仓位" in events[0]["reason"]
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
    assert status(conn, order_id) == "pending"


def test_nested_transaction_outer_rollback_discards_inner_savepoints(conn):
    """嵌套 transaction() 使用 SAVEPOINT：最外层回滚必须丢弃内层已“释放”的写入。"""
    from backend.db import transaction
    with pytest.raises(RuntimeError, match="outer boom"):
        with transaction(conn):
            conn.execute(
                "INSERT INTO app_settings(key,value,updated_at) "
                "VALUES ('outer','1','now')")
            with transaction(conn):
                conn.execute(
                    "INSERT INTO app_settings(key,value,updated_at) "
                    "VALUES ('inner','1','now')")
            raise RuntimeError("outer boom")
    assert conn.execute("SELECT COUNT(*) FROM app_settings").fetchone()[0] == 0


def test_nested_transaction_inner_failure_keeps_outer_work(conn):
    """内层 SAVEPOINT 失败只回滚内层，外层工作仍由最外层统一提交。"""
    from backend.db import transaction
    with transaction(conn):
        conn.execute(
            "INSERT INTO app_settings(key,value,updated_at) "
            "VALUES ('outer','1','now')")
        with pytest.raises(RuntimeError, match="inner boom"):
            with transaction(conn):
                conn.execute(
                    "INSERT INTO app_settings(key,value,updated_at) "
                    "VALUES ('inner','1','now')")
                raise RuntimeError("inner boom")
    keys = [r[0] for r in conn.execute("SELECT key FROM app_settings ORDER BY key")]
    assert keys == ["outer"]


def test_nested_broker_fills_follow_caller_rollback(conn):
    """broker 的逐单 transaction() 在调用方事务内不得提前提交。"""
    from backend.db import transaction
    order_id = buy_order(conn)
    cash_before = get_account(conn)["cash"]
    with pytest.raises(RuntimeError, match="调用方放弃"):
        with transaction(conn):
            process_pending_orders(conn, "2026-11-10",
                                   {"sh.600000": bar()},
                                   price_source="realtime_snapshot")
            assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
            raise RuntimeError("调用方放弃")
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
    assert get_account(conn)["cash"] == cash_before
    assert conn.execute("SELECT COUNT(*) FROM position_lots").fetchone()[0] == 0
    assert status(conn, order_id) == "pending"


def test_two_connections_claim_one_order_and_fill_only_once(tmp_path):
    db = tmp_path / "nine-quarter.db"
    setup = connect(db)
    setup.executescript(SCHEMA)
    ensure_account(setup, 100000)
    buy_order(setup)
    setup.close()
    barrier = threading.Barrier(2)

    def process_once():
        c = connect(db)
        try:
            barrier.wait(timeout=5)
            return process_pending_orders(
                c, "2026-11-10", {"sh.600000": bar()})
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: process_once(), range(2)))

    assert sum(len(result) for result in results) == 1
    check = connect(db)
    try:
        assert check.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
        assert check.execute("SELECT filled_shares FROM orders").fetchone()[0] == 1000
        assert get_account(check)["cash"] == pytest.approx(89994.9)
    finally:
        check.close()
