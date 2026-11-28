"""As-of trade replay with FIFO lots and pick-attributed sale proceeds."""
from __future__ import annotations

import sqlite3

from .account import get_account, get_positions


def _empty_pick_view(trade_date: str) -> dict:
    return {
        "buy_amount": 0.0,
        "buy_cost": 0.0,
        "buy_fees": 0.0,
        "bought_shares": 0,
        "sold_shares": 0,
        "remaining_shares": 0,
        "net_sell_proceeds": 0.0,
        "sell_fees": 0.0,
        "first_fill_date": trade_date,
        "last_fill_date": trade_date,
    }


def _legacy_state(conn: sqlite3.Connection) -> dict:
    acc = get_account(conn)
    positions = get_positions(conn)
    lots = []
    for row in conn.execute(
            "SELECT id,code,buy_date,shares,cost_amount FROM position_lots "
            "WHERE shares>0 ORDER BY buy_date,id"):
        lot = dict(row)
        lot["pick_id"] = None
        lots.append(lot)
    return {
        "cash": float(acc["cash"]),
        "realized_pnl": float(acc["realized_pnl"]),
        "initial_capital": float(acc["initial_capital"]),
        "lots": lots,
        "positions": positions,
        "pick_views": {},
        "exact": not lots,
    }


def replay(conn: sqlite3.Connection, eval_date: str) -> dict:
    """Reconstruct cash, FIFO positions, realized P&L, and pick attribution."""
    trades = conn.execute(
        "SELECT t.*,o.pick_id FROM trades t LEFT JOIN orders o ON o.id=t.order_id "
        "WHERE t.trade_date<=? ORDER BY t.trade_date,t.id", (eval_date,)).fetchall()
    if not trades:
        return _legacy_state(conn)

    acc = get_account(conn)
    cash = float(acc["initial_capital"])
    realized = 0.0
    lots: list[dict] = []
    pick_views: dict[int, dict] = {}

    for trade in trades:
        code = trade["code"]
        side = trade["side"]
        shares = int(trade["shares"])
        price = float(trade["price"])
        amount = float(trade["amount"])
        fees = (float(trade["commission"] or 0) + float(trade["stamp_tax"] or 0)
                + float(trade["transfer_fee"] or 0))
        trade_date = trade["trade_date"]
        pick_id = trade["pick_id"]

        if side == "buy":
            cost = amount + fees
            cash -= cost
            lot = {
                "id": trade["id"], "code": code, "buy_date": trade_date,
                "shares": shares, "cost_amount": cost, "pick_id": pick_id,
            }
            lots.append(lot)
            if pick_id is not None:
                view = pick_views.setdefault(int(pick_id), _empty_pick_view(trade_date))
                view["buy_amount"] += amount
                view["buy_cost"] += cost
                view["buy_fees"] += fees
                view["bought_shares"] += shares
                view["remaining_shares"] += shares
                view["last_fill_date"] = trade_date
            continue

        if side != "sell":
            raise ValueError(f"未知成交方向：{side}")
        cash += amount - fees
        remaining = shares
        cost_basis = 0.0
        for lot in lots:
            if remaining <= 0:
                break
            if lot["code"] != code or lot["buy_date"] >= trade_date or lot["shares"] <= 0:
                continue
            take = min(remaining, lot["shares"])
            unit_cost = lot["cost_amount"] / lot["shares"]
            taken_cost = take * unit_cost
            allocated_fee = fees * take / shares
            net_proceeds = take * price - allocated_fee
            cost_basis += taken_cost
            realized += net_proceeds - taken_cost
            lot["shares"] -= take
            lot["cost_amount"] -= taken_cost
            remaining -= take
            if lot["pick_id"] is not None:
                view = pick_views[int(lot["pick_id"])]
                view["sold_shares"] += take
                view["remaining_shares"] -= take
                view["net_sell_proceeds"] += net_proceeds
                view["sell_fees"] += allocated_fee
        if remaining:
            raise ValueError(
                f"成交账本不一致：{trade_date} 卖出 {code} {shares} 股，缺少可卖批次")

    active_lots = [lot for lot in lots if lot["shares"] > 0]
    positions: dict[str, dict] = {}
    for lot in active_lots:
        pos = positions.setdefault(lot["code"], {"shares": 0, "cost_amount": 0.0})
        pos["shares"] += lot["shares"]
        pos["cost_amount"] += lot["cost_amount"]
    for pos in positions.values():
        pos["avg_cost"] = pos["cost_amount"] / pos["shares"]

    return {
        "cash": cash,
        "realized_pnl": realized,
        "initial_capital": float(acc["initial_capital"]),
        "lots": active_lots,
        "positions": positions,
        "pick_views": pick_views,
        "exact": True,
    }
