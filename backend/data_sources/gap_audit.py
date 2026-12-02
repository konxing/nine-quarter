"""只读日线缺口审计：按交易日历和上市日期检查缺失行、异常行与停牌行。

不写数据库、不抓外部数据。缺失行只报告，不自动回填；停牌行（trade_status=0
或成交量为 0）单独统计，不当作缺口。数据源若直接省略停牌日，本工具无法区分
“停牌”与“抓取失败”，因此缺失行统一标为待人工确认。
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict

MAX_DAYS = 500


def _date(value: str | None) -> str:
    text = (value or "").strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text
    raise ValueError("日期须为 YYYY-MM-DD")


def audit_bar_gaps(conn: sqlite3.Connection, days: int = 60,
                   end: str | None = None, max_codes: int = 50) -> dict:
    """审计最近 ``days`` 个交易日内的日线缺口。

    返回汇总、按缺口数排序的股票明细（最多 ``max_codes`` 只）以及缺失日期分布。
    终点默认取数据库内最新日线日期，便于评估“当前已入库数据”的完整性。
    """
    try:
        days = max(1, min(MAX_DAYS, int(days)))
        max_codes = max(1, min(500, int(max_codes)))
    except (TypeError, ValueError):
        raise ValueError("days/max_codes 须为整数")
    if end is None:
        row = conn.execute("SELECT MAX(date) AS d FROM daily_bars").fetchone()
        end = row["d"] if row and row["d"] else None
    else:
        end = _date(end)
    if not end:
        return {"error": "日线表为空，无法确定审计终点", "complete": False}

    cal = conn.execute(
        "SELECT date FROM trade_calendar WHERE is_trading_day=1 AND date<=? "
        "ORDER BY date DESC LIMIT ?", (end, days)).fetchall()
    trading_days = sorted(r["date"] for r in cal)
    if not trading_days:
        return {"error": "交易日历在审计区间内为空", "end": end,
                "complete": False}
    start = trading_days[0]
    day_set = set(trading_days)

    stocks = [dict(r) for r in conn.execute(
        "SELECT code,name,list_date,out_date FROM stocks "
        "WHERE type='1' AND status='1' ORDER BY code")]

    rows_by_code: dict[str, list[tuple]] = defaultdict(list)
    for r in conn.execute(
            "SELECT b.code,b.date,b.trade_status,b.close,b.volume "
            "FROM daily_bars b JOIN stocks s ON s.code=b.code "
            "WHERE b.date>=? AND b.date<=? AND s.type='1' AND s.status='1'",
            (start, end)):
        rows_by_code[r["code"]].append(
            (r["date"], r["trade_status"], r["close"], r["volume"]))

    missing_total = bad_total = suspension_total = 0
    with_gaps = 0
    checked = 0
    unknown_list_date = 0
    missing_by_date: dict[str, int] = defaultdict(int)
    details: list[dict] = []

    for stock in stocks:
        list_date = stock.get("list_date") or ""
        out_date = stock.get("out_date") or ""
        if list_date and list_date > end:
            continue
        if out_date and out_date < start:
            continue
        expected = [d for d in trading_days
                    if (not list_date or d >= list_date)
                    and (not out_date or d < out_date)]
        if not expected:
            continue
        checked += 1
        if not list_date:
            unknown_list_date += 1

        present: set[str] = set()
        bad: list[str] = []
        suspended = 0
        for date, status, close, volume in rows_by_code.get(stock["code"], []):
            if date not in day_set or date < start:
                continue
            present.add(date)
            try:
                status_int = int(status) if status is not None else 1
            except (TypeError, ValueError):
                status_int = 1
            if status_int == 0 or (volume or 0) <= 0:
                suspended += 1
            elif close is None or close <= 0:
                bad.append(date)

        missing = [d for d in expected if d not in present]
        gap_count = len(missing) + len(bad)
        missing_total += len(missing)
        bad_total += len(bad)
        suspension_total += suspended
        for d in missing:
            missing_by_date[d] += 1
        if gap_count:
            with_gaps += 1
            details.append({
                "code": stock["code"],
                "name": stock.get("name", ""),
                "list_date": list_date,
                "missing_count": len(missing),
                "bad_count": len(bad),
                "suspension_count": suspended,
                "first_missing": missing[0] if missing else None,
                "last_missing": missing[-1] if missing else None,
                "missing_sample": missing[:20],
                "bad_sample": bad[:20],
            })

    details.sort(key=lambda item: (-item["missing_count"] - item["bad_count"],
                                   item["code"]))
    top = details[:max_codes]
    top_dates = sorted(missing_by_date.items(), key=lambda item: (-item[1], item[0]))[:20]
    return {
        "start": start,
        "end": end,
        "trading_days": len(trading_days),
        "checked_stocks": checked,
        "unknown_list_date": unknown_list_date,
        "stocks_with_gaps": with_gaps,
        "missing_rows": missing_total,
        "bad_rows": bad_total,
        "suspension_rows": suspension_total,
        "complete": missing_total == 0 and bad_total == 0,
        "truncated": len(details) > len(top),
        "top": top,
        "missing_by_date": [{"date": d, "stocks": n} for d, n in top_dates],
        "note": "缺失行需人工确认（数据源可能省略停牌日）；停牌行不计入缺口。",
    }