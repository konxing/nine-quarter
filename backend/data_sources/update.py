"""数据更新编排：日历、股票池、日线增量/回填、指数。

断点续传：每股按 last_bar_date 续接；已达标股票跳过 -> 任务中断可重跑。
容错：单股失败记录并继续；失败比例过高（>20%）抛 DataSourceError，
调用方停止，不得用残缺数据冒充完整行情。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import sqlite3

from ..simulation.account import get_positions
from .baostock_source import BaoStockSource, DataSourceError
from .collector import (
    active_stock_codes,
    last_bar_date,
    upsert_bars,
    upsert_calendar,
    upsert_index_bars,
    upsert_stocks,
)
from .validate import check_coverage, check_indices

log = logging.getLogger("nine-quarter.update")

PRIORITY_LIMIT = 100


def _latest_ai_priority_codes(conn: sqlite3.Connection) -> list[str]:
    """最近一次成功唤醒的 data_priority.codes；任何损坏都返回空列表。"""
    try:
        row = conn.execute(
            "SELECT raw_output FROM ai_review_runs WHERE status='ok' "
            "ORDER BY id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return []
    if row is None or not row["raw_output"]:
        return []
    try:
        parsed = json.loads(row["raw_output"])
    except (TypeError, ValueError):
        return []
    # 兼容标准 {"audit":..., "output":...} 包装与直接输出两种历史形态。
    for _ in range(2):
        if not isinstance(parsed, str):
            break
        try:
            parsed = json.loads(parsed)
        except (TypeError, ValueError):
            return []
    containers = []
    if isinstance(parsed, dict):
        containers.append(parsed)
        if isinstance(parsed.get("output"), dict):
            containers.append(parsed["output"])
    for container in containers:
        spec = container.get("data_priority")
        if isinstance(spec, dict) and isinstance(spec.get("codes"), list):
            return [c for c in spec["codes"]
                    if isinstance(c, str) and c.strip()]
    return []


def _guaranteed_priority_codes(conn: sqlite3.Connection) -> list[str]:
    """当前持仓、待成交订单、最近一轮买候选/观察：无论 AI 是否指定都优先。"""
    codes = sorted(get_positions(conn).keys())
    codes.extend(r["code"] for r in conn.execute(
        "SELECT DISTINCT code FROM orders WHERE status='pending' ORDER BY code"))
    latest = conn.execute("SELECT MAX(run_date) AS d FROM picks").fetchone()
    if latest is not None and latest["d"]:
        codes.extend(r["code"] for r in conn.execute(
            "SELECT code FROM picks WHERE run_date=? "
            "AND action IN ('buy_candidate','watch') "
            "ORDER BY CASE WHEN action='buy_candidate' THEN 0 ELSE 1 END, "
            "suggested_weight DESC, code", (latest["d"],)))
    return codes


def refresh_priority_codes(conn: sqlite3.Connection,
                           limit: int = PRIORITY_LIMIT) -> list[str]:
    """AI 优先代码在前，其后补齐持仓/待成交/最近候选；去重、限长且只保留在市股票。

    对缺失 AI、损坏 JSON、未知或已退市代码全部安全跳过，绝不伪造。
    """
    try:
        active = set(active_stock_codes(conn))
    except sqlite3.Error:
        return []
    ordered: list[str] = []
    seen: set[str] = set()

    def add(code: str) -> None:
        if code in active and code not in seen:
            seen.add(code)
            ordered.append(code)

    for code in _latest_ai_priority_codes(conn):
        add(code.strip())
    for code in _guaranteed_priority_codes(conn):
        add(code)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        limit = PRIORITY_LIMIT
    return ordered[:limit]


def _split_priority_codes(active: list[str], priority_codes
                          ) -> tuple[list[str], list[str], list[str]]:
    """返回 (有效优先代码, 其余在市代码, 不存在/非在市优先代码)。"""
    active_set = set(active)
    priority: list[str] = []
    missing: list[str] = []
    seen: set[str] = set()
    for code in priority_codes or ():
        if not isinstance(code, str) or not code.strip() or code in seen:
            continue
        seen.add(code)
        if code in active_set:
            priority.append(code)
        else:
            missing.append(code)
    remaining = [c for c in active if c not in seen]
    return priority, remaining, missing


def latest_available_date(bs: BaoStockSource, today: str | None = None) -> str:
    """以沪指最近一根日线确定数据源已发布到的最新日期。"""
    today = today or dt.date.today().isoformat()
    start = (dt.date.fromisoformat(today) - dt.timedelta(days=15)).isoformat()
    rows = bs.index_daily("sh.000001", start, today)
    dates = [r["date"] for r in rows if r.get("date")]
    if not dates:
        raise DataSourceError("无法确定最新可用行情日期（指数无数据）")
    return max(dates)


def ensure_calendar(conn: sqlite3.Connection, bs: BaoStockSource,
                    start: str, end: str) -> int:
    days = bs.trade_dates(start, end)
    return upsert_calendar(conn, days)


def refresh_stock_pool(conn: sqlite3.Connection, bs: BaoStockSource) -> int:
    return upsert_stocks(conn, bs.stock_basic())


def update_bars(conn: sqlite3.Connection, bs: BaoStockSource,
                start: str, end: str, progress_every: int = 200,
                priority_codes=None) -> dict:
    """增量/回填日线到 [start, end]。优先代码先更新并逐股提交，其余随后。

    优先仅决定顺序：全部在市股票仍会更新，失败率与覆盖率门禁不变。
    """
    active = active_stock_codes(conn)
    if not active:
        raise DataSourceError("股票池为空，请先 refresh_stock_pool")
    priority, remaining, missing = _split_priority_codes(active, priority_codes)
    codes = priority + remaining
    total = len(codes)
    done = skipped = failed = inserted = rejected = 0
    priority_set = set(priority)
    p_done = p_skipped = p_failed = 0
    fail_codes: list[str] = []
    if priority:
        log.info("日线优先更新 %d 只：%s", len(priority),
                 ", ".join(priority[:20]))
    for i, code in enumerate(codes, 1):
        is_priority = code in priority_set
        last = last_bar_date(conn, code)
        if last and last >= end:
            skipped += 1
            if is_priority:
                p_skipped += 1
        else:
            s = start
            if last and last >= start:
                s = (dt.date.fromisoformat(last) + dt.timedelta(days=1)).isoformat()
            try:
                bars = bs.daily(code, s, end)
                ins, rej = upsert_bars(conn, bars)
                inserted += ins
                rejected += rej
                done += 1
                if is_priority:
                    p_done += 1
            except Exception as e:
                failed += 1
                fail_codes.append(code)
                if is_priority:
                    p_failed += 1
                log.warning("更新失败 %s: %s", code, e)
        if i % progress_every == 0 or i == total:
            log.info("日线进度 %d/%d（更新%d 跳过%d 失败%d 写入%d 拒收%d）",
                     i, total, done, skipped, failed, inserted, rejected)
    if total and failed / total > 0.20:
        raise DataSourceError(
            f"日线更新失败比例过高 {failed}/{total}，停止（示例 {fail_codes[:5]}）")
    return dict(total=total, updated=done, skipped=skipped, failed=failed,
                inserted=inserted, rejected=rejected, fail_codes=fail_codes,
                priority_total=len(priority),
                priority_updated=p_done,
                priority_skipped=p_skipped,
                priority_failed=p_failed,
                priority_missing=missing)


def update_indices(conn: sqlite3.Connection, bs: BaoStockSource,
                   start: str, end: str, codes: tuple) -> int:
    n = 0
    for code in codes:
        try:
            n += upsert_index_bars(conn, bs.index_daily(code, start, end))
        except Exception as e:
            log.warning("指数更新失败 %s: %s", code, e)
    return n


def run_initial(conn: sqlite3.Connection, cfg, today: str | None = None) -> dict:
    """首次初始化：日历 + 股票池 + 回填 + 指数。"""
    today = today or dt.date.today().isoformat()
    start = (dt.date.fromisoformat(today)
             - dt.timedelta(days=cfg.backfill_calendar_days)).isoformat()
    future = (dt.date.fromisoformat(today) + dt.timedelta(days=30)).isoformat()
    stats: dict = {}
    with BaoStockSource() as bs:
        stats["calendar"] = ensure_calendar(conn, bs, start, future)
        stats["stocks"] = refresh_stock_pool(conn, bs)
        end = latest_available_date(bs, today)
        stats["data_end"] = end
        stats["bars"] = update_bars(conn, bs, start, end)
        stats["indices"] = update_indices(conn, bs, start, end, cfg.index_codes)
    coverage_ok, coverage, coverage_detail = check_coverage(
        conn, end, cfg.min_data_coverage)
    indices_ok, indices_detail = check_indices(conn, end, cfg.index_codes)
    ready = coverage_ok and indices_ok
    stats["readiness"] = {
        "ready": ready, "coverage": coverage,
        "detail": f"{coverage_detail}；{indices_detail}",
    }
    if not ready:
        raise DataSourceError(stats["readiness"]["detail"])
    return stats
