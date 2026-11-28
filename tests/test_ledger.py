"""按评估日重放成交账本及推荐归因测试。"""
import sqlite3

import pytest

from backend.db import SCHEMA
from backend.simulation.account import ensure_account, record_buy
from backend.simulation.broker import create_order
from backend.simulation.ledger import replay
from backend.simulation.rules import trade_costs


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    ensure_account(c, 100000)
    yield c
    c.close()


def make_pick(conn, pick_id, run_date, code="sh.600000"):
    conn.execute(
        "INSERT INTO picks(id,run_date,code,name,action,created_at) "
        "VALUES (?,?,?,?,'buy_candidate','now')",
        (pick_id, run_date, code, "测试股"))


def make_trade(conn, order_id, code, side, date, price, shares,
               commission=5.0, stamp_tax=0.0, transfer_fee=0.1):
    amount = price * shares
    conn.execute(
        "INSERT INTO trades(order_id,code,side,trade_date,price,shares,amount,"
        "commission,stamp_tax,transfer_fee,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,'now')",
        (order_id, code, side, date, price, shares, amount,
         commission, stamp_tax, transfer_fee))


def test_replay_allocates_fifo_sale_to_originating_pick(conn):
    make_pick(conn, 1, "2026-11-06")
    make_pick(conn, 2, "2026-11-07")
    first = create_order(conn, "2026-11-06", "sh.600000", "测试股", "buy",
                         0.1, 1000, 10.0, "第一推荐", pick_id=1)
    conn.execute("UPDATE orders SET status='filled' WHERE id=?", (first,))
    conn.commit()
    second = create_order(conn, "2026-11-07", "sh.600000", "测试股", "buy",
                          0.1, 1000, 11.0, "第二推荐", pick_id=2)
    sell = create_order(conn, "2026-11-09", "sh.600000", "测试股", "sell",
                        0.0, 1000, 12.0, "止盈")
    make_trade(conn, first, "sh.600000", "buy", "2026-11-06", 10.0, 1000)
    make_trade(conn, second, "sh.600000", "buy", "2026-11-07", 11.0, 1000,
               transfer_fee=0.11)
    make_trade(conn, sell, "sh.600000", "sell", "2026-11-09", 12.0, 1000,
               stamp_tax=6.0, transfer_fee=0.12)
    conn.commit()

    state = replay(conn, "2026-11-09")

    assert state["exact"] is True
    assert state["cash"] == pytest.approx(90978.67)
    assert state["realized_pnl"] == pytest.approx(1983.78)
    assert state["positions"]["sh.600000"]["shares"] == 1000
    assert state["positions"]["sh.600000"]["cost_amount"] == pytest.approx(11005.11)
    assert state["pick_views"][1]["bought_shares"] == 1000
    assert state["pick_views"][1]["sold_shares"] == 1000
    assert state["pick_views"][1]["remaining_shares"] == 0
    assert state["pick_views"][1]["net_sell_proceeds"] == pytest.approx(11988.88)
    assert state["pick_views"][2]["bought_shares"] == 1000
    assert state["pick_views"][2]["remaining_shares"] == 1000
    assert state["pick_views"][2]["sold_shares"] == 0


def test_replay_excludes_trades_after_evaluation_date(conn):
    make_pick(conn, 1, "2026-11-06")
    order_id = create_order(conn, "2026-11-06", "sh.600000", "测试股", "buy",
                            0.1, 1000, 10.0, "推荐", pick_id=1)
    make_trade(conn, order_id, "sh.600000", "buy", "2026-11-06", 10.0, 1000)
    make_trade(conn, order_id + 1, "sh.600000", "buy", "2026-11-10", 20.0, 1000)
    conn.commit()

    state = replay(conn, "2026-11-09")

    assert state["positions"]["sh.600000"]["shares"] == 1000
    assert state["pick_views"][1]["bought_shares"] == 1000


def test_legacy_positions_without_trades_are_marked_inexact(conn):
    record_buy(conn, "sh.600000", "2026-11-06", 1000, 10.0,
               trade_costs(10000, "buy"))
    conn.commit()

    state = replay(conn, "2026-11-09")

    assert state["exact"] is False
    assert state["positions"]["sh.600000"]["shares"] == 1000
    assert state["pick_views"] == {}


def test_sell_without_matching_historical_lot_is_rejected(conn):
    order_id = create_order(conn, "2026-11-09", "sh.600000", "测试股", "sell",
                            0.0, 1000, 10.0, "错误卖出")
    make_trade(conn, order_id, "sh.600000", "sell", "2026-11-09", 10.0, 1000)
    conn.commit()

    with pytest.raises(ValueError, match="账本不一致"):
        replay(conn, "2026-11-09")
