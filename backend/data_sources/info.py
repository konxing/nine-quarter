"""个股行业与市值更新。

行业用于初筛相对行业强弱与复盘行业对比；缺失时相关因子降级为中性，不阻塞主流程。
晨间优先用一次全市场快照刷新市值；快照失败或无可用市值时降级为优先/持仓代码
逐股更新，并明确记录降级。行业只补缺失、不覆盖已有值，且每次运行按上限分批推进，
剩余部分如实记为延后（deferred），不会让任务失败。
"""
from __future__ import annotations

import logging
import math
import sqlite3
import time

from .akshare_source import fetch_market_snapshot, fetch_stock_info
from .collector import active_stock_codes

log = logging.getLogger("nine-quarter.info")


def _valid_mv(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def refresh_priority_codes(conn: sqlite3.Connection, limit: int = 100) -> list[str]:
    """行情刷新优先代码（便捷入口，实现位于 update 模块）。"""
    from .update import refresh_priority_codes as _refresh
    return _refresh(conn, limit=limit)


def update_market_caps(conn: sqlite3.Connection, rows: list[dict]) -> dict:
    """只更新既有股票的总市值；返回 matched/updated/unmatched。

    一次事务写完全部行；流通市值不落库（无该列），缺失或非法市值绝不用 0 伪装。
    """
    total = matched = updated = skipped = 0
    unmatched_codes: list[str] = []
    existing = {r["code"] for r in conn.execute("SELECT code FROM stocks")}
    try:
        for row in rows or ():
            if not isinstance(row, dict):
                skipped += 1
                continue
            total += 1
            code = row.get("code")
            if not isinstance(code, str) or not code.strip():
                skipped += 1
                continue
            if code not in existing:
                unmatched_codes.append(code)
                continue
            matched += 1
            total_mv = _valid_mv(row.get("total_mv"))
            if total_mv is None:
                skipped += 1
                continue
            conn.execute("UPDATE stocks SET total_mv=? WHERE code=?",
                         (total_mv, code))
            updated += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"total": total, "matched": matched, "updated": updated,
            "unmatched": len(unmatched_codes),
            "unmatched_codes": unmatched_codes, "skipped": skipped}


def _apply_stock_info(conn: sqlite3.Connection, code: str, info: dict
                      ) -> tuple[bool, bool]:
    """写入单股信息：市值仅在有效时更新，行业仅在缺失时补全。"""
    total_mv = _valid_mv(info.get("total_mv"))
    industry = str(info.get("industry") or "").strip()
    was_missing = conn.execute(
        "SELECT 1 FROM stocks WHERE code=? "
        "AND (industry IS NULL OR industry='')", (code,)).fetchone() is not None
    cur = conn.execute(
        "UPDATE stocks SET total_mv=COALESCE(?, total_mv), "
        "industry=CASE WHEN (industry IS NULL OR industry='') AND ?<>'' "
        "THEN ? ELSE industry END WHERE code=?",
        (total_mv, industry, industry, code))
    conn.commit()
    return total_mv is not None, was_missing and industry != "" and cur.rowcount == 1


def _fallback_individual(conn: sqlite3.Connection, codes: list[str],
                         sleep: float = 0.05) -> dict:
    """批量快照不可用时，仅逐股刷新优先/持仓代码。"""
    result = {"codes": list(codes), "updated": 0, "industry_filled": 0,
              "failed": 0}
    for code in codes:
        try:
            info = fetch_stock_info(code)
        except Exception as exc:  # 单股失败不阻断其余代码
            log.warning("单股信息获取异常 %s: %s", code, exc)
            info = None
        if info is None:
            result["failed"] += 1
        else:
            market, industry = _apply_stock_info(conn, code, info)
            if market or industry:
                result["updated"] += 1
            if industry:
                result["industry_filled"] += 1
        if sleep:
            time.sleep(sleep)
    return result


def _industry_cap(limit) -> int | None:
    """行业补全上限：None 表示调用方显式要求不限；非法值按 0（本次不补）处理。"""
    if limit is None:
        return None
    if isinstance(limit, bool) or not isinstance(limit, int):
        return 0
    return max(0, limit)


def _refresh_missing_industry(conn: sqlite3.Connection,
                              priority_codes: list[str],
                              sleep: float = 0.05,
                              limit: int | None = None,
                              only_codes: set[str] | None = None) -> dict:
    """只补行业缺失的在市股票；优先代码排前，单次最多补 limit 只。

    剩余缺失以 remaining/deferred 如实返回：deferred 是因上限或降级范围
    本轮未尝试的数量，延后不是失败，调用方不得据此判为降级或失败。
    """
    cap = _industry_cap(limit)
    missing = [r["code"] for r in conn.execute(
        "SELECT code FROM stocks WHERE type='1' AND status='1' "
        "AND (industry IS NULL OR industry='')")]
    rank = {code: i for i, code in enumerate(priority_codes or ())}
    missing.sort(key=lambda code: (rank.get(code, len(rank)), code))
    eligible = missing if only_codes is None else [
        code for code in missing if code in only_codes]
    selected = eligible if cap is None else eligible[:cap]
    deferred = len(missing) - len(selected)
    attempted = updated = failed = 0
    for code in selected:
        attempted += 1
        try:
            info = fetch_stock_info(code)
        except Exception as exc:
            log.warning("行业信息获取异常 %s: %s", code, exc)
            info = None
        if info is None:
            failed += 1
        else:
            _, industry = _apply_stock_info(conn, code, info)
            if industry:
                updated += 1
        if sleep:
            time.sleep(sleep)
    remaining = conn.execute(
        "SELECT COUNT(*) AS n FROM stocks WHERE type='1' AND status='1' "
        "AND (industry IS NULL OR industry='')").fetchone()["n"]
    return {"attempted": attempted, "updated": updated, "failed": failed,
            "remaining": remaining, "deferred": deferred}


def refresh_market_info(conn: sqlite3.Connection,
                        priority_codes: list[str] | None = None,
                        sleep: float = 0.05,
                        industry_limit: int | None = None) -> dict:
    """晨间行情信息刷新：批量市值 -> 缺失行业；批量无可用结果时降级。

    批量快照失败或没有任何可用总市值（空行/列漂移/全为 None）都判为
    degraded 并只对优先代码做单股兜底；行业补全单次最多 industry_limit 只，
    优先代码在前。剩余延后只记录在消息里，绝不让任务失败或误报降级。
    """
    if priority_codes is None:
        try:
            priority_codes = refresh_priority_codes(conn)
        except Exception as exc:  # 优先级不可算不得阻断行情刷新
            log.warning("行情优先代码解析失败，按普通顺序刷新：%s", exc)
            priority_codes = []
    priority_codes = [c for c in (priority_codes or ())
                      if isinstance(c, str) and c.strip()]
    result: dict = {"status": "ok", "message": "", "priority_codes": priority_codes,
                    "batch": None, "fallback": None, "industry": None}
    degraded_reason = ""
    try:
        rows = fetch_market_snapshot()
        stats = update_market_caps(conn, rows)
        result["batch"] = {"status": "ok", "rows": len(rows), **stats}
        if stats["updated"] <= 0:
            degraded_reason = (
                "批量快照无可用总市值"
                f"（rows={len(rows)}，matched={stats['matched']}，"
                f"skipped={stats['skipped']}）")
            result["batch"]["status"] = "empty"
            log.warning("批量行情快照为空或无可用市值，降级为优先/持仓代码"
                        "单股更新：rows=%s matched=%s skipped=%s",
                        len(rows), stats["matched"], stats["skipped"])
    except Exception as exc:
        log.warning("批量行情快照失败，降级为优先/持仓代码单股更新：%s", exc)
        degraded_reason = f"批量快照失败：{exc}"
        result["batch"] = {"status": "failed", "rows": 0, "matched": 0,
                           "updated": 0, "unmatched": 0, "skipped": 0,
                           "error": str(exc)[:300]}
    if degraded_reason:
        result["status"] = "degraded"
        result["fallback"] = _fallback_individual(conn, priority_codes, sleep=sleep)
        # 降级只允许补当前持仓/候选（优先集），绝不逐股扫全市场。
        result["industry"] = _refresh_missing_industry(
            conn, priority_codes, sleep=sleep, limit=industry_limit,
            only_codes=set(priority_codes))
        message = f"{degraded_reason}，已降级为优先代码单股更新"
    else:
        result["industry"] = _refresh_missing_industry(
            conn, priority_codes, sleep=sleep, limit=industry_limit)
        message = (f"批量市值更新 {result['batch']['updated']}只；"
                   f"行业补齐 {result['industry']['updated']}只")
    deferred = result["industry"].get("deferred") or 0
    if deferred:
        message += f"；行业延后 {deferred}只"
    result["message"] = message
    return result


def update_stock_info(conn: sqlite3.Connection, force: bool = False,
                      progress_every: int = 200, sleep: float = 0.05) -> dict:
    codes = active_stock_codes(conn)
    updated = skipped = failed = 0
    for i, code in enumerate(codes, 1):
        if not force:
            row = conn.execute("SELECT industry FROM stocks WHERE code=?", (code,)).fetchone()
            if row and row["industry"]:
                skipped += 1
                continue
        info = fetch_stock_info(code)
        if info is None:
            failed += 1
        else:
            conn.execute("UPDATE stocks SET industry=?, total_mv=? WHERE code=?",
                         (info.get("industry", ""), info.get("total_mv"), code))
            conn.commit()
            updated += 1
        if i % progress_every == 0 or i == len(codes):
            log.info("个股信息进度 %d/%d（更新%d 跳过%d 失败%d）",
                     i, len(codes), updated, skipped, failed)
        if sleep:
            time.sleep(sleep)
    return dict(total=len(codes), updated=updated, skipped=skipped, failed=failed)
