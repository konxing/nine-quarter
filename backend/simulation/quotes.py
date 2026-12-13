"""实时估值价格：盘中优先当日快照，收盘后让位给官方日线收盘。"""
from __future__ import annotations

import sqlite3


def save_quotes(conn: sqlite3.Connection, rows) -> int:
    """存入可验证的实时快照。

    兼容旧的 (code,date,price,captured_at) 四元组；新数据第五列是实际来源。
    同一交易日只允许较晚时点的报价覆盖，防止并发/异步响应让市值倒退。
    """
    import math

    valid = []
    for row in rows:
        if len(row) not in (4, 5):
            continue
        code, trade_date, price, captured_at = row[:4]
        source = row[4] if len(row) == 5 else "akshare_realtime"
        try:
            value = float(price)
        except (ValueError, TypeError):
            continue
        if not math.isfinite(value) or value <= 0:
            continue
        valid.append((code, trade_date, value, captured_at, source))
    if not valid:
        return 0
    conn.executemany(
        "INSERT INTO quote_marks(code,trade_date,price,captured_at,source) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(code,trade_date) DO UPDATE SET price=excluded.price, "
        "captured_at=excluded.captured_at, source=excluded.source "
        "WHERE excluded.captured_at >= quote_marks.captured_at", valid)
    conn.commit()
    return len(valid)


def _latest_quote(conn: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT trade_date,price,captured_at,source FROM quote_marks "
        "WHERE code=? ORDER BY trade_date DESC, captured_at DESC LIMIT 1",
        (code,)).fetchone()


def _latest_close(conn: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT date,close FROM daily_bars WHERE code=? AND close IS NOT NULL "
        "ORDER BY date DESC LIMIT 1", (code,)).fetchone()


def position_price(conn: sqlite3.Connection, code: str
                   ) -> tuple[float | None, str | None, str | None, str | None]:
    """返回 (价格, 来源, 快照时间, 价格日期)。

    只有实时快照的交易日严格晚于最近日线时才使用实时价；当天收盘数据
    落库后自动回到官方收盘价，避免用早盘快照替代收盘估值。
    """
    quote = _latest_quote(conn, code)
    bar = _latest_close(conn, code)
    if quote is not None and (bar is None or quote["trade_date"] > bar["date"]):
        return (float(quote["price"]), "realtime_snapshot",
                quote["captured_at"], quote["trade_date"])
    if bar is not None:
        return float(bar["close"]), "daily_close", None, bar["date"]
    return None, None, None, None