"""按需刷新当前持仓报价：交易时段批量拉取、同一进程去重、不信任无时间戳报价。

账户 API 每 30 秒左右请求一次，禁止因此每次逐股重试东方财富。
使用进程级锁与最小请求间隔；数据库只存真实可验证时间戳的实时价格，
不在请求/网络失败时改写已保存的历史估值。
"""
from __future__ import annotations

import datetime as dt
import logging
import math
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

from ..data_sources.sina_source import reported_quote_at
from .polling import is_trading_session
from .quotes import save_quotes

log = logging.getLogger("nine-quarter.quote-refresh")
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_lock = threading.Lock()
_last_attempt = 0.0
_MAX_AGE_SECONDS = 180


def refresh_held_quotes(conn: sqlite3.Connection, min_interval: int = 30,
                        now: dt.datetime | None = None) -> int:
    """盘中有持仓才刷新；返回已保存报价数量。所有失败均不影响只读账户查询。"""
    global _last_attempt
    now = now or dt.datetime.now(_SHANGHAI)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_SHANGHAI)
    else:
        now = now.astimezone(_SHANGHAI)
    if not is_trading_session(now):
        return 0
    today = now.date().isoformat()
    calendar = conn.execute(
        "SELECT is_trading_day FROM trade_calendar WHERE date=?", (today,)).fetchone()
    if calendar is not None and not calendar["is_trading_day"]:
        return 0
    codes = [row["code"] for row in conn.execute(
        "SELECT DISTINCT code FROM position_lots WHERE shares>0 ORDER BY code")]
    if not codes:
        return 0
    interval = max(15, min(300, int(min_interval)))
    if time.monotonic() - _last_attempt < interval:
        return 0
    if not _lock.acquire(blocking=False):
        return 0
    try:
        if time.monotonic() - _last_attempt < interval:
            return 0
        _last_attempt = time.monotonic()
        # 延迟导入，避免 API/AI 唤醒模块的循环依赖。
        from ..ai_analysis.wakeup import capture_quotes
        quotes = capture_quotes(codes)
        rows: list[tuple[str, str, float, str, str]] = []
        for code in codes:
            quote = quotes.get(code) or {}
            if (quote.get("available") is False or quote.get("stale")
                    or quote.get("timestamp_unverified")):
                continue
            market_at = reported_quote_at(quote)
            if market_at is None or market_at.date().isoformat() != today:
                continue
            age = (now - market_at).total_seconds()
            if age < -30 or age > _MAX_AGE_SECONDS:
                continue
            try:
                price = float(quote.get("latest"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price) or price <= 0:
                continue
            provider = quote.get("source") or "unknown_realtime"
            rows.append((code, today, price, market_at.isoformat(), provider))
        return save_quotes(conn, rows)
    except Exception:
        log.exception("持仓报价刷新失败；使用已有真实历史报价")
        return 0
    finally:
        _lock.release()
