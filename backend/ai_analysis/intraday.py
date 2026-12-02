"""AI 唤醒按需盘中数据：最新盘口、当日分时 K 线、逐笔结构。

与 ``history.py`` 的本地日/周/月线不同，这里的数据来自新浪公开接口，
每次请求都带 ``captured_at``、``trade_date`` 与 ``is_today``，失败时只返回
错误说明，绝不把上一交易日收盘价冒充当日现价。
"""
from __future__ import annotations

import datetime as dt
import logging
from zoneinfo import ZoneInfo

from ..data_sources.sina_source import (
    fetch_minutes,
    fetch_realtime_batch,
    fetch_ticks,
    minutes_from_df,
    parse_trade_date,
    ticks_from_df,
)

log = logging.getLogger("nine-quarter.intraday")

SHANGHAI = ZoneInfo("Asia/Shanghai")
MINUTE_INTERVALS = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}
INTRADAY_PERIODS = frozenset(MINUTE_INTERVALS) | {"tick", "realtime"}
PERIOD_DEFAULT_LIMIT = {
    "1m": 60, "5m": 48, "15m": 32, "30m": 16, "60m": 8,
    "tick": 80, "realtime": 1,
}
PERIOD_MAX_LIMIT = {
    "1m": 240, "5m": 120, "15m": 80, "30m": 48, "60m": 24,
    "tick": 200, "realtime": 1,
}


def clamp_intraday_limit(period: str, limit: object = None) -> int:
    default = PERIOD_DEFAULT_LIMIT[period]
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(value, PERIOD_MAX_LIMIT[period]))


def _now_text() -> str:
    return dt.datetime.now(SHANGHAI).isoformat()


def build_intraday(code: str, period: str,
                   limit: object = None) -> dict:
    """返回指定周期的最新盘口/分时/逐笔；period 必须属于 INTRADAY_PERIODS。"""
    if period not in INTRADAY_PERIODS:
        raise ValueError("period 须为 realtime/1m/5m/15m/30m/60m/tick")
    cap = clamp_intraday_limit(period, limit)
    captured_at = _now_text()
    today = dt.datetime.now(SHANGHAI).date().isoformat()

    quote = None
    try:
        quote = fetch_realtime_batch([code]).get(code)
    except Exception as exc:  # 行情源失败不阻断其它请求，交由结果标记
        log.warning("盘中快照获取失败 %s: %s", code, exc)

    trade_date = parse_trade_date(quote)
    is_today = bool(trade_date) and trade_date == today
    result = {
        "code": code, "period": period, "captured_at": captured_at,
        "quote": quote, "trade_date": trade_date, "is_today": is_today,
        "source": "sina_realtime",
    }

    if period == "realtime":
        if not isinstance(quote, dict) or not quote.get("latest"):
            result["error"] = "最新盘口不可用"
        return result

    if period in MINUTE_INTERVALS:
        try:
            df = fetch_minutes(code, MINUTE_INTERVALS[period])
            parsed = minutes_from_df(
                df, trade_date=trade_date or None,
                preclose=(quote or {}).get("preclose"), limit=cap)
            if not parsed["bars"] and trade_date:
                # 盘前或分时源短暂滞后时，退到最新有数据的一天并明确标注。
                parsed = minutes_from_df(
                    df, trade_date=None,
                    preclose=(quote or {}).get("preclose"), limit=cap)
            actual_date = parsed["trade_date"]
            result.update({
                "source": "sina_minute", "trade_date": actual_date,
                "is_today": bool(actual_date) and actual_date == today,
                "bars": parsed["bars"],
            })
            if not parsed["bars"]:
                result["error"] = "最新交易日暂无分时数据"
            elif trade_date and actual_date != trade_date:
                result["note"] = "请求当日暂无分时，已返回最新有数据交易日"
        except Exception as exc:
            result["source"] = "sina_minute"
            result["bars"] = []
            result["error"] = f"分时数据不可用: {str(exc)[:300]}"
        return result

    # tick
    tick_date = trade_date or today
    try:
        df = fetch_ticks(code, tick_date)
        parsed = ticks_from_df(df, tick_date, limit=cap)
        result.update({
            "source": "sina_tick", "trade_date": tick_date,
            "is_today": tick_date == today,
            "summary": parsed["summary"], "buckets": parsed["buckets"],
            "ticks": parsed["ticks"],
        })
        if not parsed["ticks"]:
            result["error"] = "最新交易日暂无逐笔数据"
    except Exception as exc:
        result["source"] = "sina_tick"
        result["ticks"] = []
        result["error"] = f"逐笔数据不可用: {str(exc)[:300]}"
    return result