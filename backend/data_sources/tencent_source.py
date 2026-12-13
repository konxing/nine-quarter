"""腾讯财经公开 A 股批量快照，作为新浪行情不可用时的独立备用来源。

无需 API Key，但属于未经服务商承诺配额的公开接口。按批次请求、失败冷却，
只接受带有效行情日期/时间的报价；绝不根据 HTTP 抓取时间补造交易时间。
"""
from __future__ import annotations

import datetime as dt
import logging
import math
import re
import threading
import time

log = logging.getLogger("nine-quarter.tencent")

TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="
MAX_BATCH_CODES = 50
FAILURE_COOLDOWN_SECONDS = 60.0
_SYMBOL = re.compile(r"^(sh|sz)\\.([0-9]{6})$")
_QUOTE_LINE = re.compile(r'v_((?:sh|sz)[0-9]{6})="([^"\\r\\n]*)";?')
_TIMESTAMP = re.compile(r"^[0-9]{14}$")
_lock = threading.Lock()
_retry_after = 0.0


def _number(value: str) -> float | None:
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    return number if math.isfinite(number) else None


def _symbol(code: str) -> str | None:
    match = _SYMBOL.fullmatch(str(code).strip().lower())
    return "".join(match.groups()) if match else None


def parse_tencent_quotes(body: str) -> dict[str, dict]:
    """解析 0-based 腾讯 ~ 分隔格式，过滤无时间戳/零价/异常价。"""
    result: dict[str, dict] = {}
    for match in _QUOTE_LINE.finditer(body or ""):
        symbol, raw = match.groups()
        cells = raw.split("~")
        if len(cells) < 35 or not _TIMESTAMP.fullmatch(cells[30]):
            continue
        try:
            observed = dt.datetime.strptime(cells[30], "%Y%m%d%H%M%S")
        except ValueError:
            continue
        latest, prev_close = _number(cells[3]), _number(cells[4])
        opening, highest, lowest = (_number(cells[5]), _number(cells[33]),
                                     _number(cells[34]))
        if (latest is None or prev_close is None or highest is None
                or lowest is None or min(latest, prev_close, highest, lowest) <= 0
                or lowest > highest or not lowest <= latest <= highest):
            continue
        levels_buy, levels_sell = [], []
        for index in range(5):
            for levels, offset in ((levels_buy, 9), (levels_sell, 19)):
                price = _number(cells[offset + index * 2])
                size = _number(cells[offset + index * 2 + 1])
                if price is not None and price > 0:
                    levels.append({"price": round(price, 3),
                                   "volume": size * 100 if size is not None else None})
        # 腾讯成交量单位为手，金额单位为万元；对字段缺失保持 None。
        hands = _number(cells[6])
        turnover = _number(cells[37]) if len(cells) > 37 else None
        quote = {
            "latest": latest, "preclose": prev_close,
            "open": opening if opening is not None and opening > 0 else None,
            "high": highest, "low": lowest,
            "volume": hands * 100 if hands is not None and hands >= 0 else None,
            "amount": turnover * 10000 if turnover is not None and turnover >= 0 else None,
            "bids": levels_buy, "asks": levels_sell,
            "quote_date": observed.date().isoformat(),
            "quote_time": observed.time().isoformat(),
            "source": "tencent_realtime",
        }
        result[f"{symbol[:2]}.{symbol[2:]}"] = quote
    return result


def _fetch_text(symbols: list[str]) -> str:
    import httpx
    # 独立来源使用短超时；不继承用户系统中的错误代理设置。
    with httpx.Client(timeout=8.0, follow_redirects=True,
                      trust_env=False) as client:
        response = client.get(
            TENCENT_QUOTE_URL + ",".join(symbols),
            headers={"User-Agent": "Mozilla/5.0",
                     "Referer": "https://stockapp.finance.qq.com/"})
        response.raise_for_status()
        return response.content.decode("gbk", "replace")


def fetch_realtime_batch(codes) -> dict[str, dict]:
    """批量查询；单批失败触发短暂冷却，不让高频轮询反复撞击不可用源。"""
    global _retry_after
    symbols = sorted({s for code in codes if (s := _symbol(code)) is not None})
    if not symbols:
        return {}
    with _lock:
        if time.monotonic() < _retry_after:
            return {}
    result: dict[str, dict] = {}
    for start in range(0, len(symbols), MAX_BATCH_CODES):
        batch = symbols[start:start + MAX_BATCH_CODES]
        try:
            fetched = parse_tencent_quotes(_fetch_text(batch))
            result.update(fetched)
            if not fetched:
                raise ValueError("返回空报价或无有效行情时间")
        except Exception as exc:
            log.warning("腾讯行情暂不可用（冷却 %.0f 秒）：%s",
                        FAILURE_COOLDOWN_SECONDS, exc)
            with _lock:
                _retry_after = time.monotonic() + FAILURE_COOLDOWN_SECONDS
            break
    return result
