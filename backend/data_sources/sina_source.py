"""新浪公开行情：批量实时盘口、当日分时与逐笔。

东方财富单只盘口接口（stock_bid_ask_em）在频繁唤醒时会触发 push2 限流，
表现为一次唤醒内全部候选都拿不到价格。这里改用新浪 hq 批量接口，一次
请求取回所有代码的最新价、开高低、量额与买卖五档；分时/逐笔用于补充
盘中结构。所有数据都带行情日期与时间，失败返回空，绝不补造价格。
"""
from __future__ import annotations

import datetime as dt
import logging
import math
import re
from zoneinfo import ZoneInfo

log = logging.getLogger("nine-quarter.sina")

SINA_QUOTE_URL = "https://hq.sinajs.cn/list="
SINA_HEADERS = {
    "Referer": "https://finance.sina.com.cn",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
}
MAX_BATCH_CODES = 50
_SINA_LINE = re.compile(r'var hq_str_([a-z]{2}\d{6})="(.*)";')


def _s(value) -> str:
    return "" if value is None else str(value).strip()


def _f(value) -> float | None:
    text = _s(value)
    if text in ("", "-", "--", "—", "nan", "None"):
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def sina_symbol(code) -> str:
    """BaoStock 风格 sh.600000 -> 新浪 sh600000。"""
    text = _s(code).lower()
    return text.replace(".", "")


def _quote_code(symbol: str) -> str:
    return f"{symbol[:2]}.{symbol[2:]}" if len(symbol) == 8 else symbol


def _pct(close: float, base: float | None) -> float | None:
    if base is None or base <= 0:
        return None
    return round((close / base - 1) * 100, 3)


def parse_sina_quotes(text: str) -> dict[str, dict]:
    """解析 hq.sinajs.cn 批量返回；字段不足或非股票行直接跳过。"""
    out: dict[str, dict] = {}
    for match in _SINA_LINE.finditer(text or ""):
        symbol, body = match.group(1), match.group(2)
        fields = body.split(",")
        if len(fields) < 32:
            continue
        quote = {
            "latest": _f(fields[3]), "open": _f(fields[1]),
            "preclose": _f(fields[2]), "high": _f(fields[4]),
            "low": _f(fields[5]), "volume": _f(fields[8]),
            "amount": _f(fields[9]), "bids": [], "asks": [],
            "quote_date": _s(fields[30]), "quote_time": _s(fields[31]),
            "source": "sina_realtime",
        }
        for level in range(5):
            bid_price = _f(fields[11 + level * 2])
            bid_volume = _f(fields[10 + level * 2])
            if bid_price is not None and bid_price > 0:
                quote["bids"].append({
                    "price": round(bid_price, 3), "volume": bid_volume})
            ask_price = _f(fields[21 + level * 2])
            ask_volume = _f(fields[20 + level * 2])
            if ask_price is not None and ask_price > 0:
                quote["asks"].append({
                    "price": round(ask_price, 3), "volume": ask_volume})
        out[_quote_code(symbol)] = quote
    return out


def _get_text(url: str) -> str:
    """独立出来便于测试替换；新浪返回 GBK。

    与 AI 客户端一致，不读取系统/环境代理：Windows 上损坏的 NO_PROXY
    （如 ``[::1]``）会让 httpx 直接报 Invalid port。新浪是国内直连源。
    """
    import httpx
    with httpx.Client(trust_env=False, timeout=8.0,
                      follow_redirects=True) as client:
        response = client.get(url, headers=SINA_HEADERS)
    response.raise_for_status()
    return response.content.decode("gbk", "replace")


def fetch_realtime_batch(codes) -> dict[str, dict]:
    """一次批量取回多个代码的最新盘口；单批失败只记录，不抛给交易层。"""
    symbols = sorted({sina_symbol(code) for code in codes if _s(code)})
    out: dict[str, dict] = {}
    for start in range(0, len(symbols), MAX_BATCH_CODES):
        chunk = symbols[start:start + MAX_BATCH_CODES]
        url = SINA_QUOTE_URL + ",".join(chunk)
        try:
            out.update(parse_sina_quotes(_get_text(url)))
        except Exception as exc:  # 免费源不可用时由调用方标记 unavailable
            log.warning("新浪批量行情失败 %s: %s", ",".join(chunk[:3]), exc)
    return out


def fetch_minutes(code: str, interval: int = 5):
    """新浪分钟线；interval 为 1/5/15/30/60。"""
    import akshare as ak
    return ak.stock_zh_a_minute(
        symbol=sina_symbol(code), period=str(int(interval)), adjust="")


def fetch_ticks(code: str, trade_date: str):
    """新浪当日逐笔；trade_date 为 YYYY-MM-DD。"""
    import akshare as ak
    return ak.stock_intraday_sina(
        symbol=sina_symbol(code), date=trade_date.replace("-", ""))


def minutes_from_df(df, trade_date: str | None = None,
                    preclose: float | None = None,
                    limit: int = 60) -> dict:
    """分钟线 DataFrame -> 单日 bars；默认取最新有数据的一天。"""
    rows: list[dict] = []
    for _, row in df.iterrows():
        label = _s(row.get("day"))
        if not label:
            continue
        open_, high = _f(row.get("open")), _f(row.get("high"))
        low, close = _f(row.get("low")), _f(row.get("close"))
        if None in (open_, high, low, close):
            continue
        rows.append({
            "label": label, "open": open_, "high": high, "low": low,
            "close": close, "volume": _f(row.get("volume")),
            "amount": _f(row.get("amount")),
        })
    rows.sort(key=lambda item: item["label"])
    dates = sorted({item["label"][:10] for item in rows})
    if trade_date:
        selected = [item for item in rows if item["label"][:10] == trade_date]
    else:
        trade_date = dates[-1] if dates else ""
        selected = [item for item in rows if item["label"][:10] == trade_date]
    bars: list[dict] = []
    previous = preclose
    for item in selected[-max(1, int(limit)):]:
        bars.append({
            "label": item["label"], "start": item["label"],
            "end": item["label"],
            "open": round(item["open"], 3), "high": round(item["high"], 3),
            "low": round(item["low"], 3), "close": round(item["close"], 3),
            "pct_chg": _pct(item["close"], previous),
            "amplitude": (round((item["high"] - item["low"]) / previous * 100, 3)
                          if previous and previous > 0 else None),
            "volume": item["volume"], "amount": item["amount"],
        })
        previous = item["close"]
    return {"trade_date": trade_date, "bars": bars}


def _tick_rows(df) -> list[dict]:
    rows: list[dict] = []
    for _, row in df.iterrows():
        price, volume = _f(row.get("price")), _f(row.get("volume"))
        if price is None or price <= 0 or volume is None or volume < 0:
            continue
        tick_time = _s(row.get("ticktime"))
        if len(tick_time) > 8:
            tick_time = tick_time[-8:]
        kind = _s(row.get("kind")).upper()
        if kind in ("U", "B", "买盘", "主动性买盘"):
            side = "buy"
        elif kind in ("D", "S", "卖盘", "主动性卖盘"):
            side = "sell"
        else:
            side = "neutral"
        rows.append({
            "time": tick_time, "price": round(price, 3),
            "volume": volume, "amount": round(price * volume, 2),
            "side": side,
        })
    rows.sort(key=lambda item: item["time"])
    return rows


def _bucket_key(tick_time: str) -> str:
    parts = tick_time.split(":")
    if len(parts) < 2:
        return ""
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return ""
    return f"{hour:02d}:{minute // 5 * 5:02d}"


def ticks_from_df(df, trade_date: str, limit: int = 80) -> dict:
    """逐笔 DataFrame -> 主动买卖汇总 + 5 分钟量价分布 + 最近逐笔。"""
    rows = _tick_rows(df)
    total_volume = sum(item["volume"] for item in rows)
    total_amount = sum(item["amount"] for item in rows)
    buy_volume = sum(item["volume"] for item in rows if item["side"] == "buy")
    sell_volume = sum(item["volume"] for item in rows if item["side"] == "sell")
    prices = [item["price"] for item in rows]
    high = max(prices) if prices else None
    low = min(prices) if prices else None
    high_time = next((item["time"] for item in rows if item["price"] == high), "")
    low_time = next((item["time"] for item in rows if item["price"] == low), "")

    buckets: list[dict] = []
    by_key: dict[str, dict] = {}
    for item in rows:
        key = _bucket_key(item["time"])
        if not key:
            continue
        group = by_key.get(key)
        if group is None:
            group = {
                "label": key, "start": item["time"], "end": item["time"],
                "open": item["price"], "high": item["price"],
                "low": item["price"], "close": item["price"],
                "volume": 0.0, "amount": 0.0,
                "buy_volume": 0.0, "sell_volume": 0.0,
            }
            by_key[key] = group
            buckets.append(group)
        group["end"] = item["time"]
        group["high"] = max(group["high"], item["price"])
        group["low"] = min(group["low"], item["price"])
        group["close"] = item["price"]
        group["volume"] += item["volume"]
        group["amount"] += item["amount"]
        if item["side"] == "buy":
            group["buy_volume"] += item["volume"]
        elif item["side"] == "sell":
            group["sell_volume"] += item["volume"]

    summary = {
        "tick_count": len(rows),
        "volume": round(total_volume, 2),
        "amount": round(total_amount, 2),
        "vwap": (round(total_amount / total_volume, 3)
                 if total_volume > 0 else None),
        "first_price": rows[0]["price"] if rows else None,
        "last_price": rows[-1]["price"] if rows else None,
        "high": high, "low": low, "high_time": high_time, "low_time": low_time,
        "buy_volume": round(buy_volume, 2),
        "sell_volume": round(sell_volume, 2),
        "neutral_volume": round(total_volume - buy_volume - sell_volume, 2),
        "net_buy_volume": round(buy_volume - sell_volume, 2),
        "last_time": rows[-1]["time"] if rows else "",
    }
    return {
        "trade_date": trade_date, "summary": summary, "buckets": buckets,
        "ticks": rows[-max(1, int(limit)):],
    }


def parse_trade_date(quote: dict | None, fallback: str = "") -> str:
    if isinstance(quote, dict):
        value = _s(quote.get("quote_date"))
        if value:
            return value
    return fallback


def reported_quote_at(quote: dict) -> dt.datetime | None:
    """返回数据源报告的上海行情时间；未提供日期或时间时返回 None。"""
    date = quote.get("quote_date")
    time = quote.get("quote_time")
    if not isinstance(date, str) or not isinstance(time, str) or not date or not time:
        return None
    try:
        return dt.datetime.combine(dt.date.fromisoformat(date), dt.time.fromisoformat(time),
                                   tzinfo=ZoneInfo("Asia/Shanghai"))
    except ValueError:
        return None
