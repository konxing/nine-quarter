"""AI 按需历史行情：日/周/月聚合，全部来自本地真实日线。"""
from __future__ import annotations

import datetime as dt
import sqlite3

PERIOD_DEFAULT_LIMIT = {"day": 60, "week": 52, "month": 36}
PERIOD_MAX_LIMIT = {"day": 120, "week": 60, "month": 36}
_MAX_DAILY_ROWS = 1500


def clamp_limit(period: str, limit: object) -> int:
    default = PERIOD_DEFAULT_LIMIT[period]
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(value, PERIOD_MAX_LIMIT[period]))


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pct(close: float, base: float | None) -> float | None:
    if base is None or base <= 0:
        return None
    return round((close / base - 1) * 100, 3)


def _daily_bar(row: dict) -> dict | None:
    o, h, l, c = (_num(row.get("open")), _num(row.get("high")),
                  _num(row.get("low")), _num(row.get("close")))
    if None in (o, h, l, c):
        return None
    preclose = _num(row.get("preclose"))
    pct = _num(row.get("pct_chg"))
    if pct is None:
        pct = _pct(c, preclose)
    amplitude = round((h - l) / preclose * 100, 3) if preclose else None
    return {
        "label": row["date"], "start": row["date"], "end": row["date"],
        "open": round(o, 3), "high": round(h, 3), "low": round(l, 3),
        "close": round(c, 3), "pct_chg": pct, "amplitude": amplitude,
        "volume": _num(row.get("volume")), "amount": _num(row.get("amount")),
    }


def _group_period(date_text: str, period: str) -> tuple[str, str]:
    day = dt.date.fromisoformat(date_text)
    if period == "week":
        iso = day.isocalendar()
        return f"{iso.year}-W{iso.week:02d}", day.isoformat()
    return day.strftime("%Y-%m"), day.isoformat()


def _aggregate(rows: list[dict], period: str, limit: int) -> list[dict]:
    groups: list[dict] = []
    by_key: dict[str, dict] = {}
    previous_close: float | None = None
    for row in rows:
        o, h, l, c = (_num(row.get("open")), _num(row.get("high")),
                      _num(row.get("low")), _num(row.get("close")))
        if None in (o, h, l, c):
            continue
        key, date_text = _group_period(row["date"], period)
        group = by_key.get(key)
        if group is None:
            group = {
                "label": key, "start": date_text, "end": date_text,
                "open": o, "high": h, "low": l, "close": c,
                "preclose": _num(row.get("preclose")),
                "volume": _num(row.get("volume")) or 0.0,
                "amount": _num(row.get("amount")) or 0.0,
            }
            by_key[key] = group
            groups.append(group)
        else:
            group["end"] = date_text
            group["high"] = max(group["high"], h)
            group["low"] = min(group["low"], l)
            group["close"] = c
            group["volume"] += _num(row.get("volume")) or 0.0
            group["amount"] += _num(row.get("amount")) or 0.0
    result: list[dict] = []
    for group in groups:
        base = previous_close if previous_close is not None else group["preclose"]
        pct = _pct(group["close"], base)
        amplitude = (round((group["high"] - group["low"]) / base * 100, 3)
                     if base and base > 0 else None)
        result.append({
            "label": group["label"], "start": group["start"], "end": group["end"],
            "open": round(group["open"], 3), "high": round(group["high"], 3),
            "low": round(group["low"], 3), "close": round(group["close"], 3),
            "pct_chg": pct, "amplitude": amplitude,
            "volume": round(group["volume"], 2),
            "amount": round(group["amount"], 2),
        })
        previous_close = group["close"]
    return result[-limit:]


def build_history(conn: sqlite3.Connection, code: str, period: str,
                  limit: object = None, as_of: str | None = None) -> dict:
    """返回指定股票在 as_of 之前可得的历史行情；period=day/week/month。"""
    if period not in PERIOD_DEFAULT_LIMIT:
        raise ValueError("period 须为 day/week/month")
    cap = clamp_limit(period, limit)
    as_of = as_of or "9999-12-31"
    rows = [dict(row) for row in conn.execute(
        "SELECT date,open,high,low,close,preclose,pct_chg,volume,amount "
        "FROM daily_bars WHERE code=? AND date<=? AND close IS NOT NULL "
        "ORDER BY date DESC LIMIT ?", (code, as_of, _MAX_DAILY_ROWS))]
    rows.reverse()
    if period == "day":
        bars = [bar for row in rows if (bar := _daily_bar(row)) is not None][-cap:]
    else:
        bars = _aggregate(rows, period, cap)
    if not bars:
        return {"code": code, "period": period, "as_of": as_of,
                "bars": [], "error": "本地没有可用的历史行情"}
    return {"code": code, "period": period, "as_of": as_of, "bars": bars}