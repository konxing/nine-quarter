"""模拟订单撮合：次日日线或带时间戳的盘中行情成交，严格保留 A 股风险约束。

每张订单在独立事务内认领、计算、修改账户、记录成交并完成订单。
认领条件与 trades(order_id) 唯一约束共同防止并发或崩溃重试重复成交。
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
import sqlite3
from zoneinfo import ZoneInfo

from ..db import transaction
from .account import eligible_shares, get_account, get_positions, record_buy, record_sell
from .rules import (
    CHINEXT_MIN_ASSETS_DEFAULT,
    STAR_MIN_ASSETS_DEFAULT,
    _code_num,
    board_buy_block_reason,
    fill_check_buy,
    fill_check_sell,
    round_buy_shares,
    trade_costs,
)

log = logging.getLogger("nine-quarter.broker")
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def create_order(conn: sqlite3.Connection, decision_date: str, code: str,
                 name: str, side: str, target_weight: float,
                 planned_shares: int, ref_price: float, reason: str,
                 pick_id: int | None = None, commit: bool = True,
                 decision_at: str | None = None,
                 limit_price: float | None = None) -> int:
    # 幂等：同一决策日、同一股票、同一方向只允许一张订单。
    existing = conn.execute(
        "SELECT id FROM orders WHERE decision_date=? AND code=? AND side=? "
        "AND status IN ('pending','processing','filled') "
        "ORDER BY id LIMIT 1", (decision_date, code, side)).fetchone()
    if existing is not None:
        return existing["id"]
    # 前一日的同方向订单仍未成交时不再叠加新单。
    pending = conn.execute(
        "SELECT id FROM orders WHERE code=? AND side=? AND status='pending' "
        "ORDER BY id LIMIT 1", (code, side)).fetchone()
    if pending is not None:
        return pending["id"]
    cur = conn.execute(
        "INSERT INTO orders(decision_date,decision_at,code,name,side,status,"
        "target_weight,planned_shares,ref_price,limit_price,reason,pick_id,"
        "created_at,updated_at) "
        "VALUES (?,?,?,?,?, 'pending',?,?,?,?,?,?,datetime('now'),datetime('now'))",
        (decision_date, decision_at, code, name, side, target_weight,
         planned_shares, ref_price, limit_price, reason, pick_id))
    if commit:
        conn.commit()
    return cur.lastrowid


def _wait_or_expire(conn, order, expire_days: int, trade_date: str,
                    reason: str) -> str:
    """同一交易日只计一次失败等待；调用方事务负责提交或回滚。"""
    attempt = conn.execute(
        "INSERT OR IGNORE INTO order_attempts(order_id,attempt_date,reason) "
        "VALUES (?,?,?)", (order["id"], trade_date, reason))
    if attempt.rowcount == 0:
        conn.execute(
            "UPDATE orders SET status='pending', updated_at=datetime('now') "
            "WHERE id=? AND status='processing'", (order["id"],))
        return "pending"
    wait = order["wait_days"] + 1
    status = "expired" if wait >= expire_days else "pending"
    conn.execute(
        "UPDATE orders SET status=?, wait_days=?, updated_at=datetime('now') "
        "WHERE id=? AND status='processing'", (status, wait, order["id"]))
    return status


def _record_trade(conn, order_id, code, side, trade_date, price, shares,
                  costs, price_source="daily_open", trade_at=None) -> None:
    conn.execute(
        "INSERT INTO trades(order_id,code,side,trade_date,trade_at,price,shares,"
        "amount,commission,stamp_tax,transfer_fee,price_source,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
        (order_id, code, side, trade_date, trade_at, price, shares,
         shares * price, costs["commission"], costs["stamp_tax"],
         costs["transfer_fee"], price_source))


def _aware_iso8601(value: object) -> datetime | None:
    """只接受明确时区的 ISO-8601 时间；不替调用方猜测时区。"""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed
    except (TypeError, ValueError, OverflowError):
        return None


def _quote_on_trade_date_ok(decision_at: object, quote_at: object,
                            trade_date: str, *, strictly_after: bool) -> bool:
    """行情必须 aware、上海日期匹配，并按需严格晚于或允许等于决策时点。"""
    decision = _aware_iso8601(decision_at)
    quote = _aware_iso8601(quote_at)
    if decision is None or quote is None:
        return False
    try:
        quote_utc = quote.astimezone(timezone.utc)
        decision_utc = decision.astimezone(timezone.utc)
        shanghai_date = quote.astimezone(_SHANGHAI).date().isoformat()
    except (ValueError, OverflowError):
        return False
    ordered = (quote_utc > decision_utc if strictly_after
               else quote_utc >= decision_utc)
    return ordered and shanghai_date == trade_date


def _same_day_timestamp_ok(decision_at: object, quote_at: object,
                           trade_date: str) -> bool:
    """同日目标证券成交：行情必须严格晚于决策且落在撮合日。"""
    return _quote_on_trade_date_ok(decision_at, quote_at, trade_date,
                                   strictly_after=True)


def _limit_price_ok(side: str, price: float, limit: object) -> bool:
    """买单不高于限价、卖单不低于限价；无有效限价视为市价单。"""
    try:
        value = float(limit)
    except (TypeError, ValueError):
        return True
    if value <= 0:
        return True
    if side == "buy":
        return price <= value + 1e-9
    return price >= value - 1e-9


def _hold_for_limit(conn, order_id: int) -> None:
    """未触及限价不是失败，不计等待天数，也不消耗过期次数。"""
    conn.execute(
        "UPDATE orders SET status='pending', updated_at=datetime('now') "
        "WHERE id=? AND status='processing'", (order_id,))


def _reliable_trade_at(value: object, decision_at: object,
                       trade_date: str) -> str | None:
    """可选成交时间：aware、上海日期正确且不早于已有决策，否则不落库。"""
    quote = _aware_iso8601(value)
    if quote is None:
        return None
    try:
        if quote.astimezone(_SHANGHAI).date().isoformat() != trade_date:
            return None
        if decision_at is not None:
            decision = _aware_iso8601(decision_at)
            if (decision is None
                    or quote.astimezone(timezone.utc)
                    < decision.astimezone(timezone.utc)):
                return None
    except (ValueError, OverflowError):
        return None
    return value


def _holding_realtime_price(holding_bar: dict | None, decision_at: object,
                            execution_at: object, trade_date: str) -> float | None:
    """仅接受不早于决策且不晚于目标执行行情的其他持仓实时快照收盘价。"""
    if not isinstance(holding_bar, dict) or not _quote_on_trade_date_ok(
            decision_at, holding_bar.get("trade_at"), trade_date,
            strictly_after=False):
        return None
    holding_at = _aware_iso8601(holding_bar.get("trade_at"))
    target_at = _aware_iso8601(execution_at)
    if holding_at is None or target_at is None:
        return None
    try:
        if holding_at.astimezone(timezone.utc) > target_at.astimezone(timezone.utc):
            return None
        price = float(holding_bar.get("close"))
    except (TypeError, ValueError, OverflowError):
        return None
    return price if math.isfinite(price) and price > 0 else None


def _latest_price_on_or_before(conn, code: str, date: str,
                              strict: bool = False) -> float | None:
    comparator = "<" if strict else "<="
    row = conn.execute(
        "SELECT close FROM daily_bars WHERE code=? AND date" + comparator +
        "? AND close IS NOT NULL ORDER BY date DESC LIMIT 1", (code, date)).fetchone()
    return float(row["close"]) if row else None


def _execution_equity(conn, trade_date: str, buy_code: str, buy_price: float,
                      positions: dict[str, dict], *, same_day: bool = False,
                      bars: dict[str, dict] | None = None,
                      decision_at: object = None,
                      execution_at: object = None) -> float:
    """以执行时可得市值估算权益；同日绝不消费当日日线收盘。"""
    cash = get_account(conn)["cash"]
    market_value = 0.0
    bars = bars or {}
    for code, pos in positions.items():
        if code == buy_code:
            price = buy_price
        else:
            price = None
            if same_day:
                price = _holding_realtime_price(
                    bars.get(code), decision_at, execution_at, trade_date)
            if price is None:
                # 同日日线没有可得时间戳，只能退回严格前日收盘或成本。
                price = _latest_price_on_or_before(
                    conn, code, trade_date, strict=same_day)
        if price is None:
            price = pos["avg_cost"]
        market_value += pos["shares"] * price
    return cash + market_value


def _affordable_buy_shares(conn, code, price, planned, cost_kwargs,
                           trade_date=None, max_position_weight=1.0, *,
                           same_day: bool = False, bars: dict[str, dict] | None = None,
                           decision_at: object = None, execution_at: object = None):
    """同时受现金、整手规则和执行时单票仓位上限约束。"""
    cash = get_account(conn)["cash"]
    positions = get_positions(conn)
    held_shares = positions.get(code, {}).get("shares", 0)
    equity = _execution_equity(
        conn, trade_date, code, price, positions, same_day=same_day, bars=bars,
        decision_at=decision_at, execution_at=execution_at) \
        if trade_date else cash + held_shares * price
    room = max_position_weight * equity - held_shares * price

    cash_est = round_buy_shares(code, int(cash / (price * 1.001))) if price > 0 else 0
    room_est = round_buy_shares(code, int(max(0.0, room) / (price * 1.001))) \
        if price > 0 else 0
    shares = min(int(planned), cash_est, room_est)
    step = 1 if _code_num(code).startswith(("688", "689")) else 100
    while shares > 0:
        costs = trade_costs(shares * price, "buy", **cost_kwargs)
        post_value = (held_shares + shares) * price
        if (shares * price + costs["total"] <= cash + 1e-6
                and post_value <= max_position_weight * equity + 1e-6):
            return shares
        shares = round_buy_shares(code, shares - step)
    return 0


def _finish_order(conn, order_id, code, side, trade_date, price, shares, costs):
    conn.execute(
        "UPDATE orders SET status='filled', filled_date=?, filled_price=?, "
        "filled_shares=?, fees=?, updated_at=datetime('now') "
        "WHERE id=? AND status='processing'",
        (trade_date, price, shares, costs["total"], order_id))
    return dict(order_id=order_id, code=code, action="filled", side=side,
                price=price, shares=shares)


def _total_assets_for_permission(conn, override: float | None) -> float:
    if override is not None:
        return float(override)
    row = conn.execute(
        "SELECT total_assets FROM account_daily ORDER BY date DESC LIMIT 1").fetchone()
    if row is not None and row["total_assets"] is not None:
        return float(row["total_assets"])
    return float(get_account(conn)["cash"])


def process_pending_orders(conn: sqlite3.Connection, trade_date: str,
                           bars: dict[str, dict], expire_days: int = 3,
                           cost_kwargs: dict | None = None,
                           price_source: str = "daily_open",
                           max_position_weight: float = 1.0,
                           chinext_min_assets: float = CHINEXT_MIN_ASSETS_DEFAULT,
                           star_min_assets: float = STAR_MIN_ASSETS_DEFAULT,
                           account_total_assets: float | None = None,
                           ignore_missing_bars: bool = False,
                           unavailable_codes: set[str] | None = None) -> list[dict]:
    """逐单原子处理 pending 订单，bars 必须是撮合日真实可得行情。"""
    cost_kwargs = cost_kwargs or {}
    order_ids = [r["id"] for r in conn.execute(
        "SELECT id FROM orders WHERE status='pending' ORDER BY id")]
    events: list[dict] = []
    for order_id in order_ids:
        with transaction(conn):
            claimed = conn.execute(
                "UPDATE orders SET status='processing', updated_at=datetime('now') "
                "WHERE id=? AND status='pending'", (order_id,))
            if claimed.rowcount != 1:
                continue
            o = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            code = o["code"]
            bar = bars.get(code)
            same_day = trade_date == o["decision_date"]
            # 同日必须有决策后的可靠行情；时间守卫不消耗失败等待日。
            if (trade_date < o["decision_date"]
                    or (same_day and not _same_day_timestamp_ok(
                        o["decision_at"], bar.get("trade_at") if bar else None,
                        trade_date))):
                conn.execute(
                    "UPDATE orders SET status='pending', updated_at=datetime('now') "
                    "WHERE id=? AND status='processing'", (order_id,))
                continue

            if bar is None:
                if code in (unavailable_codes or set()):
                    # 抓不到行情是取数失败，不是停牌；不消耗等待日。
                    conn.execute(
                        "UPDATE orders SET status='pending', "
                        "updated_at=datetime('now') WHERE id=? AND status='processing'",
                        (order_id,))
                    events.append(dict(order_id=order_id, code=code,
                                       action="pending", reason="行情不可用（不计等待日）"))
                    continue
                if ignore_missing_bars:
                    conn.execute(
                        "UPDATE orders SET status='pending', "
                        "updated_at=datetime('now') WHERE id=? AND status='processing'",
                        (order_id,))
                    events.append(dict(order_id=order_id, code=code,
                                       action="pending", reason="暂无行情"))
                    continue
                action = _wait_or_expire(conn, o, expire_days, trade_date, "无当日行情")
                events.append(dict(order_id=order_id, code=code, action=action,
                                   reason="无当日行情"))
                continue
            is_st = bool(bar.get("is_st", 0))
            stored_trade_at = _reliable_trade_at(
                bar.get("trade_at"), o["decision_at"], trade_date)
            if o["side"] == "buy":
                blocked = board_buy_block_reason(
                    code, _total_assets_for_permission(conn, account_total_assets),
                    chinext_min_assets, star_min_assets)
                if blocked:
                    original = o["reason"] or ""
                    reason = f"系统拦截：{blocked}" + (f"；原计划：{original}" if original else "")
                    conn.execute(
                        "UPDATE orders SET status='cancelled', reason=?, "
                        "updated_at=datetime('now') WHERE id=? AND status='processing'",
                        (reason, order_id))
                    events.append(dict(order_id=order_id, code=code,
                                       action="cancelled", reason=blocked))
                    continue
                ok, price, reason = fill_check_buy(code, bar, is_st)
                if not ok:
                    action = _wait_or_expire(conn, o, expire_days, trade_date, reason)
                    events.append(dict(order_id=order_id, code=code, action=action,
                                       reason=reason))
                    continue
                if not _limit_price_ok("buy", price, o["limit_price"]):
                    _hold_for_limit(conn, order_id)
                    events.append(dict(
                        order_id=order_id, code=code, action="pending",
                        reason=f"未到买入限价 {o['limit_price']}"))
                    continue
                shares = _affordable_buy_shares(
                    conn, code, price, o["planned_shares"], cost_kwargs,
                    trade_date=trade_date, max_position_weight=max_position_weight,
                    same_day=same_day, bars=bars, decision_at=o["decision_at"],
                    execution_at=bar.get("trade_at"))
                if shares <= 0:
                    action = _wait_or_expire(conn, o, expire_days, trade_date, "无法成交")
                    cash_only = _affordable_buy_shares(
                        conn, code, price, o["planned_shares"], cost_kwargs,
                        trade_date=trade_date, max_position_weight=1.0,
                        same_day=same_day, bars=bars,
                        decision_at=o["decision_at"],
                        execution_at=bar.get("trade_at"))
                    reason = "现金不足" if cash_only <= 0 else "仓位上限内无整手空间"
                    events.append(dict(order_id=order_id, code=code, action=action,
                                       reason=reason))
                    continue
                costs = trade_costs(shares * price, "buy", **cost_kwargs)
                record_buy(conn, code, trade_date, shares, price, costs)
                _record_trade(conn, order_id, code, "buy", trade_date, price,
                              shares, costs, price_source,
                              trade_at=stored_trade_at)
                event = _finish_order(conn, order_id, code, "buy", trade_date,
                                      price, shares, costs)
                events.append(event)
                continue

            # 卖出路径。
            elig = eligible_shares(conn, code, trade_date)
            if elig <= 0 or elig < o["planned_shares"]:
                # 不把“部分可卖”记成整单成交；等 T+1 解锁后按计划数量一次卖出。
                reason = (f"可卖不足：计划 {o['planned_shares']} 股，"
                          f"当前可卖 {elig} 股")
                action = _wait_or_expire(conn, o, expire_days, trade_date, reason)
                events.append(dict(order_id=order_id, code=code, action=action,
                                   reason=reason))
                continue
            ok, price, reason = fill_check_sell(code, bar, is_st)
            if not ok:
                action = _wait_or_expire(conn, o, expire_days, trade_date, reason)
                events.append(dict(order_id=order_id, code=code, action=action,
                                   reason=reason))
                continue
            if not _limit_price_ok("sell", price, o["limit_price"]):
                _hold_for_limit(conn, order_id)
                events.append(dict(
                    order_id=order_id, code=code, action="pending",
                    reason=f"未到卖出限价 {o['limit_price']}"))
                continue
            shares = min(o["planned_shares"], elig)
            costs = trade_costs(shares * price, "sell", **cost_kwargs)
            record_sell(conn, code, trade_date, shares, price, costs)
            _record_trade(conn, order_id, code, "sell", trade_date, price,
                          shares, costs, price_source,
                          trade_at=stored_trade_at)
            event = _finish_order(conn, order_id, code, "sell", trade_date,
                                  price, shares, costs)
            events.append(event)
    return events
