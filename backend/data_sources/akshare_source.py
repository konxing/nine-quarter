"""AKShare 数据源封装：新闻、公告、实时盘口、个股信息。

AKShare 聚合东方财富等公开免费接口，个人非商业研究使用。
每个 fetch_* 独立 try/except：单一来源失败不影响整体，失败抛 DataSourceError
由调用方决定跳过。绝不伪造数据。中文列名按实测接口固定映射。
"""
from __future__ import annotations

import logging
import math
import threading
import time

from .baostock_source import DataSourceError

log = logging.getLogger("nine-quarter.akshare")

# 东方财富全市场接口要分页抓取，临时封禁时官方建议等待数分钟，
# 因此共用近期成功的快照，并在异常后统一冷却而不是每只股票重试。
_EM_BULK_CACHE_SECONDS = 60.0
_EM_FAILURE_COOLDOWN_SECONDS = 300.0
_em_lock = threading.Lock()
_em_frame = None
_em_frame_until = 0.0
_em_retry_at = 0.0
_em_single_retry_at: dict[str, float] = {}



def _s(v) -> str:
    if v is None:
        return ""
    return str(v).strip()


def _f(v) -> float | None:
    s = _s(v)
    if s in ("", "-", "--", "—", "nan", "None"):
        return None
    try:
        number = float(s)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _first_value(row, *names):
    for name in names:
        if name in row and row[name] is not None:
            return row[name]
    return ""


def rows_from_global(df) -> list[dict]:
    out = []
    for _, r in df.iterrows():
        title = _s(_first_value(r, "标题", "新闻标题", "title"))
        if not title:
            continue
        out.append({
            "title": title,
            "summary": _s(_first_value(r, "摘要", "内容", "新闻内容", "summary")),
            "publish_time": _s(_first_value(r, "发布时间", "时间", "publish_time")),
            "url": _s(_first_value(r, "链接", "新闻链接", "url")),
            "source": "东方财富全球快讯", "scope": "market", "stock_code": "",
            "category": "news",
        })
    return out


def rows_from_stock_news(df, code: str) -> list[dict]:
    out = []
    for _, r in df.iterrows():
        title = _s(r.get("新闻标题"))
        if not title:
            continue
        out.append({
            "title": title, "summary": _s(r.get("新闻内容"))[:500],
            "publish_time": _s(r.get("发布时间")), "source": _s(r.get("文章来源")),
            "url": _s(r.get("新闻链接")), "scope": "stock", "stock_code": code,
            "category": "news",
        })
    return out


def rows_from_announcements(df) -> list[dict]:
    out = []
    for _, r in df.iterrows():
        title = _s(r.get("公告标题"))
        if not title:
            continue
        out.append({
            "title": title, "summary": _s(r.get("公告类型")),
            "publish_time": _s(r.get("公告日期")), "url": _s(r.get("网址")),
            "source": "东方财富公告", "scope": "stock",
            "stock_code": _s(r.get("代码")), "name": _s(r.get("名称")),
            "category": "announcement",
        })
    return out


def realtime_from_bid_ask(df) -> dict:
    m = {_s(r["item"]): r["value"] for _, r in df.iterrows()}
    return {
        "latest": _f(m.get("最新")), "open": _f(m.get("今开")),
        "preclose": _f(m.get("昨收")), "high": _f(m.get("最高")),
        "low": _f(m.get("最低")), "upper_limit": _f(m.get("涨停")),
        "lower_limit": _f(m.get("跌停")),
    }


def normalize_stock_code(value) -> str:
    """把六位 A 股代码归一为 BaoStock 风格前缀；不支持的板块返回空串。

    6/9 开头 -> sh.；0/3 开头 -> sz.；其余（如北交所 4/8）一律跳过，绝不猜测。
    """
    text = _s(value)
    if not text:
        return ""
    if text.startswith(("sh.", "sz.")):
        number = text.split(".", 1)[1]
    else:
        number = text
    if number.endswith(".0"):
        number = number[:-2]
    if not number.isdigit():
        return ""
    number = number.zfill(6)
    if len(number) != 6:
        return ""
    if number[0] in ("6", "9"):
        return f"sh.{number}"
    if number[0] in ("0", "3"):
        return f"sz.{number}"
    return ""


def rows_from_market_snapshot(df) -> list[dict]:
    """东方财富全市场快照 -> 归一化行；缺列/异常值保留 None，绝不补造。"""
    out: list[dict] = []
    for _, r in df.iterrows():
        code = normalize_stock_code(r.get("代码"))
        if not code:
            continue
        out.append({
            "code": code,
            "name": _s(r.get("名称")),
            "total_mv": _f(r.get("总市值")),
            "circulating_mv": _f(r.get("流通市值")),
        })
    return out


def info_from_individual(df) -> dict:
    m = {_s(r["item"]): r["value"] for _, r in df.iterrows()}
    return {
        "industry": _s(m.get("行业")), "total_mv": _f(m.get("总市值")),
        "name": _s(m.get("股票简称")),
    }


# ---- 网络调用（真实运行验收）----

def fetch_global_news(limit: int = 100) -> list[dict]:
    import akshare as ak
    # AKShare 1.20.41 将 stock_info_global_em 更名为 stock_news_global_em。
    fn = getattr(ak, "stock_news_global_em", None) or getattr(
        ak, "stock_info_global_em", None)
    if fn is None:
        raise DataSourceError("当前 AKShare 版本没有全球快讯接口")
    try:
        try:
            df = fn()
        except TypeError:
            df = fn(symbol="全部")
        return rows_from_global(df)[:limit]
    except Exception as e:
        raise DataSourceError(f"全球快讯获取失败: {e}") from e


def fetch_stock_news(code: str) -> list[dict]:
    import akshare as ak
    num = code.split(".")[-1]
    try:
        df = ak.stock_news_em(symbol=num)
        return rows_from_stock_news(df, code)
    except Exception as e:
        raise DataSourceError(f"个股新闻获取失败 {code}: {e}") from e


def fetch_announcements(date_yyyymmdd: str) -> list[dict]:
    import akshare as ak
    try:
        df = ak.stock_notice_report(symbol="全部", date=date_yyyymmdd)
        return rows_from_announcements(df)
    except Exception as e:
        raise DataSourceError(f"公告获取失败 {date_yyyymmdd}: {e}") from e


def fetch_realtime(code: str) -> dict | None:
    """东方财富个股盘口；失败按代码冷却，防止高频轮询反复撞限流。"""
    global _em_single_retry_at
    import akshare as ak

    num = code.split(".")[-1]
    if time.monotonic() < _em_single_retry_at.get(code, 0.0):
        return None
    try:
        df = ak.stock_bid_ask_em(symbol=num)
        quote = realtime_from_bid_ask(df)
        if quote.get("latest") is None:
            _em_single_retry_at[code] = time.monotonic() + 60.0
            return None
        return quote
    except Exception as e:
        _em_single_retry_at[code] = (
            time.monotonic() + _EM_FAILURE_COOLDOWN_SECONDS)
        log.warning("实时盘口获取失败 %s（5分钟冷却）: %s", code, e)
        return None


def fetch_stock_info(code: str) -> dict | None:
    import akshare as ak
    num = code.split(".")[-1]
    try:
        df = ak.stock_individual_info_em(symbol=num)
        return info_from_individual(df)
    except Exception as e:
        log.warning("个股信息获取失败 %s: %s", code, e)
        return None


def quotes_from_market_snapshot(df, codes) -> dict[str, dict]:
    """全市场快照 -> 指定代码的实时盘口；缺字段保留 None，由调用方校验。"""
    wanted = set(codes)
    out: dict[str, dict] = {}
    for _, r in df.iterrows():
        code = normalize_stock_code(r.get("代码"))
        if not code or code not in wanted:
            continue
        out[code] = {
            "latest": _f(r.get("最新价")), "open": _f(r.get("今开")),
            "preclose": _f(r.get("昨收")), "high": _f(r.get("最高")),
            "low": _f(r.get("最低")),
            "upper_limit": _f(r.get("涨停")), "lower_limit": _f(r.get("跌停")),
        }
    return out


def fetch_realtime_bulk(codes) -> dict[str, dict]:
    """东方财富全市场快照：60秒复用缓存，失败后冷却5分钟，避免触发封 IP。"""
    import akshare as ak

    global _em_frame, _em_frame_until, _em_retry_at
    wanted = {c for c in codes if c}
    if not wanted:
        return {}
    now = time.monotonic()
    if _em_frame is not None and now < _em_frame_until:
        return quotes_from_market_snapshot(_em_frame, wanted)
    if now < _em_retry_at:
        return {}
    if not _em_lock.acquire(blocking=False):
        return {}
    try:
        now = time.monotonic()
        if _em_frame is not None and now < _em_frame_until:
            return quotes_from_market_snapshot(_em_frame, wanted)
        if now < _em_retry_at:
            return {}
        df = ak.stock_zh_a_spot_em()
        _em_frame = df
        _em_frame_until = time.monotonic() + _EM_BULK_CACHE_SECONDS
        _em_retry_at = 0.0
        return quotes_from_market_snapshot(df, wanted)
    except Exception as e:
        _em_retry_at = time.monotonic() + _EM_FAILURE_COOLDOWN_SECONDS
        log.warning("批量实时行情获取失败（5分钟冷却）: %s", e)
        return {}
    finally:
        _em_lock.release()


def fetch_market_snapshot() -> list[dict]:
    """一次批量拉取全市场总市值/流通市值快照（东方财富）。失败抛 DataSourceError。"""
    import akshare as ak
    try:
        df = ak.stock_zh_a_spot_em()
        return rows_from_market_snapshot(df)
    except Exception as e:
        raise DataSourceError(f"全市场行情快照获取失败: {e}") from e
