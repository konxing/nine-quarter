"""交易时段判断与限价委托的动态轮询间隔（纯函数，便于测试）。"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

SESSION_AM = (dt.time(9, 30), dt.time(11, 30))
SESSION_PM = (dt.time(13, 0), dt.time(15, 0))


def is_trading_session(now: dt.datetime,
                       timezone: str = "Asia/Shanghai") -> bool:
    tz = ZoneInfo(timezone)
    local = now.replace(tzinfo=tz) if now.tzinfo is None else now.astimezone(tz)
    if local.weekday() >= 5:
        return False
    clock = local.time().replace(tzinfo=None)
    return (SESSION_AM[0] <= clock <= SESSION_AM[1]
            or SESSION_PM[0] <= clock <= SESSION_PM[1])


def interval_for_distance(price: float, limit: float,
                          min_seconds: float = 2.0,
                          max_seconds: float = 15.0,
                          full_scale_pct: float = 0.03) -> float:
    """现价离限价越近，间隔越短；距离达到 full_scale 后退到最长间隔。"""
    low = max(0.5, float(min_seconds))
    high = max(low, float(max_seconds))
    try:
        latest = float(price)
        target = float(limit)
    except (TypeError, ValueError):
        return high
    if latest <= 0 or target <= 0:
        return high
    distance = abs(latest - target) / target
    scale = max(float(full_scale_pct), 1e-9)
    fraction = min(1.0, distance / scale)
    return round(low + fraction * (high - low), 1)


def next_poll_interval(pending_orders: list[dict], quotes: dict[str, dict],
                       min_seconds: float = 2.0,
                       max_seconds: float = 15.0,
                       full_scale_pct: float = 0.03) -> float:
    """取所有待成交委托中最紧急（离限价最近）的一档间隔。"""
    low = max(0.5, float(min_seconds))
    high = max(low, float(max_seconds))
    if not pending_orders:
        return high
    intervals: list[float] = []
    for order in pending_orders:
        limit = order.get("limit_price")
        quote = quotes.get(order.get("code", "")) or {}
        latest = quote.get("latest")
        if limit is None or latest is None:
            intervals.append(high)
            continue
        intervals.append(interval_for_distance(
            float(latest), float(limit), low, high, full_scale_pct))
    return round(min(intervals), 1) if intervals else high