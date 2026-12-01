"""实时估值价格：盘中优先当日快照，收盘后让位给官方日线收盘。"""
from __future__ import annotations

import sqlite3


def save_quotes(conn: sqlite3.Connection, rows: list[tuple[str, str, float, str]]) -> int:
    """rows: (code, trade_date, price, captured_at)；同代码同日覆盖为最新快照。"""
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO quote_marks(code,trade_date,price,captured_at,source) "
        "VALUES (?,?,?,?,'akshare_realtime') "
        "ON CONFLICT(code,trade_date) DO UPDATE SET price=excluded.price, "
        "captured_at=excluded.captured_at, source=excluded.source",
        [(code, trade_date, float(price), captured_at)
         for code, trade_date, price, captured_at in rows if price is not None])
    conn.commit()
    return len(rows)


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