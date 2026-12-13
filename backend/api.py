"""FastAPI 只读查询接口 + 手动任务触发。数据全部来自 SQLite（真实数据）。"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .ai_analysis.client import AIError
from .ai_config import (
    apply_ai_overrides,
    load_ai_overrides,
    mask_key,
    probe_ai,
    save_ai_overrides,
)
from .config import settings
from .db import connect
from .migrations import SCHEMA_VERSION
from .runtime.jobs import active_job
from .simulation.quotes import position_price
from .version import APP_VERSION

router = APIRouter(prefix="/api")
_job_lock = threading.Lock()


def _conn() -> sqlite3.Connection:
    return connect(settings.db_path)


def _rows(conn, q, params=()) -> list[dict]:
    return [dict(r) for r in conn.execute(q, params)]


def _json_value(raw, default=None):
    """数据库中的 JSON 文本损坏时返回 default，不让只读接口 500。"""
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _json_list(raw) -> list | None:
    value = _json_value(raw)
    return value if isinstance(value, list) else None


def _clamp_limit(value: int, default: int, maximum: int = 500) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, maximum))


def _parse_datetime(value: object) -> datetime | None:
    """Parse persisted ISO timestamps and normalize comparisons to aware UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _next_ai_wakeup(conn: sqlite3.Connection) -> dict | None:
    now = datetime.now(timezone.utc)
    candidates = []
    for row in _rows(conn, "SELECT * FROM ai_wakeups WHERE status='pending'"):
        scheduled_at = _parse_datetime(row["scheduled_at"])
        if scheduled_at is not None and scheduled_at > now:
            candidates.append((scheduled_at, row["id"], row))
    return min(candidates, key=lambda item: (item[0], item[1]))[2] if candidates else None


def _latest_ai_review(conn: sqlite3.Connection) -> dict | None:
    candidates = []
    for row in _rows(conn, "SELECT * FROM ai_review_runs"):
        run_at = _parse_datetime(row["run_at"])
        if run_at is not None:
            candidates.append((run_at, row["id"], row))
    if not candidates:
        return None
    latest = dict(max(candidates, key=lambda item: (item[0], item[1]))[2])
    # 列表页只需要决策摘要；完整输入与哈希不通过网络返回，避免页面载荷膨胀。
    for key in ("input_json", "input_sha256", "output_sha256"):
        latest.pop(key, None)
    return latest



def _price_is_stale(price_date: str | None, price_time: str | None,
                    price_source: str | None) -> bool:
    """区分非当日价格和交易时段内超过三分钟未更新的报价。"""
    now = datetime.now(ZoneInfo(settings.timezone))
    today = now.date().isoformat()
    if not price_date:
        return True
    if price_date != today:
        return True
    if price_source == "realtime_snapshot":
        from .simulation.polling import is_trading_session
        if is_trading_session(now):
            observed_at = _parse_datetime(price_time)
            return observed_at is None or (now - observed_at).total_seconds() > 180
    return False

def _live_snapshot(account, positions: list[dict],
                   snapshots: list[dict]) -> dict | None:
    """按同一次查询读到的现金、持仓、价格重算资产，不以旧快照充当当前资产。

    旧版使用 max(持仓行情日期) 作为实时点日期，若最后一次记账日更晚，
    就放弃实时估值，导致持仓已变化而顶部总资产/收益仍显示旧账。
    对可估值持仓取日期与最近记账日期的较大值；保留实际行情日期供前端
    标注过期，不会冒充今天的实时价格。
    """
    cash = float(account["cash"])
    realized = float(account["realized_pnl"])
    initial = float(account["initial_capital"])
    today = datetime.now(ZoneInfo(settings.timezone)).date().isoformat()
    latest_saved = snapshots[0]["date"] if snapshots else ""

    if positions:
        if any(p.get("market_value") is None for p in positions):
            return None
        market_value = sum(float(p["market_value"]) for p in positions)
        unrealized = sum(float(p["unrealized_pnl"]) for p in positions)
        dates = [p["price_date"] for p in positions if p.get("price_date")]
        newest_price_date = max(dates) if dates else ""
        oldest_price_date = min(dates) if dates else ""
        date = max(newest_price_date, latest_saved) or today
        price_source = (
            "realtime_snapshot"
            if any(p.get("price_source") == "realtime_snapshot" for p in positions)
            else "daily_close")
    else:
        # 全部卖出后，即使现金与已实现盈亏恰好等于旧快照，
        # 旧快照的市值不一定为零；必须用现金重算总资产。
        if snapshots and float(snapshots[0]["market_value"]) == 0 \
                and abs(float(snapshots[0]["cash"]) - cash) < 1e-6 \
                and abs(float(snapshots[0]["total_assets"]) - cash) < 1e-6 \
                and abs(float(snapshots[0]["realized_pnl"]) - realized) < 1e-6:
            return None
        market_value = 0.0
        unrealized = 0.0
        oldest_price_date = ""
        date = max(today, latest_saved)
        price_source = "cash"

    prev = next((row for row in snapshots if row["date"] < date), None)
    prev_peak = float(prev["peak_assets"]) if prev and prev["peak_assets"] is not None \
        else initial
    prev_mdd = float(prev["max_drawdown"]) if prev and prev["max_drawdown"] is not None \
        else 0.0
    total = cash + market_value
    peak = max(prev_peak, total)
    drawdown = (peak - total) / peak if peak else 0.0
    return {
        "date": date, "cash": round(cash, 2),
        "market_value": round(market_value, 2),
        "total_assets": round(total, 2),
        "unrealized_pnl": round(unrealized, 2),
        "realized_pnl": round(realized, 2),
        "cum_return": round(total / initial - 1, 6) if initial else 0.0,
        "peak_assets": round(peak, 2),
        "max_drawdown": round(max(prev_mdd, drawdown), 6),
        "is_live": True, "price_source": price_source,
        "valuation_price_date": oldest_price_date or None,
        "valuation_stale": any(bool(p.get("price_stale")) for p in positions),
    }


def _merge_live_snapshot(snapshots: list[dict],
                         live: dict | None) -> list[dict]:
    if live is None:
        return snapshots
    if not snapshots or live["date"] > snapshots[0]["date"]:
        return [live, *snapshots]
    if live["date"] == snapshots[0]["date"]:
        return [live, *snapshots[1:]]
    return snapshots


@router.get("/health")
def health():
    conn = _conn()
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("SELECT 1")
            conn.rollback()
            database = "ok"
        except sqlite3.Error:
            database = "error"
        schema_version = conn.execute("PRAGMA user_version").fetchone()[0]
        latest_bar = conn.execute("SELECT MAX(date) FROM daily_bars").fetchone()[0]
        active = conn.execute(
            "SELECT job_name,biz_date,status,started_at FROM job_runs "
            "WHERE status='running' AND lease_until>? "
            "ORDER BY started_at DESC LIMIT 1",
            (datetime.now(timezone.utc).isoformat(),)).fetchone()
        ready = database == "ok" and schema_version == SCHEMA_VERSION and latest_bar is not None
        payload = {
            "name": "nine-quarter", "version": APP_VERSION,
            "schema_version": schema_version, "database": database,
            "latest_bar_date": latest_bar,
            "active_job": dict(active) if active else None,
            "ready": ready,
        }
        return payload if database == "ok" else (payload, 503)
    finally:
        conn.close()


@router.get("/status")
def status():
    conn = _conn()
    try:
        counts = {}
        for t in ("stocks", "daily_bars", "picks", "orders", "trades", "reviews"):
            counts[t] = conn.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]
        latest_bar = conn.execute("SELECT MAX(date) d FROM daily_bars").fetchone()["d"]
        active = conn.execute(
            "SELECT COUNT(*) n FROM stocks WHERE type='1' AND status='1'").fetchone()["n"]
        jobs = _rows(conn, "SELECT job_name,biz_date,status,started_at,finished_at,message "
                           "FROM job_runs ORDER BY started_at DESC LIMIT 10")
        acc = conn.execute("SELECT * FROM account WHERE id=1").fetchone()
        snap = conn.execute(
            "SELECT * FROM account_daily ORDER BY date DESC LIMIT 1").fetchone()
        ai_configured = bool(settings.ai_base_url and settings.ai_api_key and settings.ai_model)
        missing_dates = []
        if latest_bar:
            missing_dates = [r["date"] for r in conn.execute(
                "SELECT date FROM trade_calendar c WHERE c.is_trading_day=1 "
                "AND c.date<=? AND NOT EXISTS "
                "(SELECT 1 FROM daily_decisions d WHERE d.run_date=c.date) "
                "ORDER BY c.date DESC LIMIT 10", (latest_bar,))]
        schema_version = conn.execute("PRAGMA user_version").fetchone()[0]
        return {
            "version": APP_VERSION, "schema_version": schema_version,
            "missing_decision_dates": missing_dates,
            "counts": counts, "latest_bar_date": latest_bar, "active_stocks": active,
            "jobs": jobs, "ai_configured": ai_configured, "ai_model": settings.ai_model,
            "account": dict(acc) if acc else None,
            "latest_snapshot": dict(snap) if snap else None,
        }
    finally:
        conn.close()


@router.get("/picks")
def picks(date: str | None = None):
    conn = _conn()
    try:
        if date is None:
            r = conn.execute("SELECT MAX(run_date) d FROM daily_decisions").fetchone()
            date = r["d"]
        if date is None:
            return {"date": None, "picks": [], "decision": None, "market_env": None}
        ps = _rows(conn, "SELECT * FROM picks WHERE run_date=? ORDER BY "
                         "CASE action WHEN 'buy_candidate' THEN 0 ELSE 1 END, id", (date,))
        for p in ps:
            p["outcomes"] = _rows(
                conn, "SELECT checkpoint,eval_date,ret_pct,industry_ret_pct,"
                      "index_ret_pct,excess_vs_index FROM pick_outcomes "
                      "WHERE pick_id=? ORDER BY checkpoint", (p["id"],))
        dec = conn.execute("SELECT * FROM daily_decisions WHERE run_date=?", (date,)).fetchone()
        screen = conn.execute("SELECT market_env,candidates,rule_version FROM screen_runs "
                              "WHERE run_date=?", (date,)).fetchone()
        attempt = conn.execute(
            "SELECT attempt_no FROM decision_attempts WHERE run_date=? "
            "ORDER BY attempt_no DESC LIMIT 1", (date,)).fetchone()
        candidates = _json_list(screen["candidates"]) if screen else None
        return {
            "date": date, "picks": ps,
            "decision": dict(dec) if dec else None,
            "market_env": _json_value(screen["market_env"]) if screen else None,
            "rule_version": screen["rule_version"] if screen else None,
            "candidate_count": len(candidates) if candidates is not None else None,
            "attempt_no": attempt["attempt_no"] if attempt else None,
        }
    finally:
        conn.close()


@router.get("/account")
def account():
    conn = _conn()
    try:
        # 账户 GET 按最短刷新间隔共用一次实时批量请求；交易时段外不联网。
        from .simulation.quote_refresh import refresh_held_quotes
        refresh_held_quotes(conn, settings.quote_refresh_seconds)
        acc = conn.execute("SELECT * FROM account WHERE id=1").fetchone()
        if acc is None:
            raise HTTPException(404, "账户未初始化")
        snaps = _rows(conn, "SELECT * FROM account_daily ORDER BY date DESC LIMIT 60")
        positions = []
        lots = _rows(conn, "SELECT code,SUM(shares) shares,COALESCE(SUM(cost_amount),0) cost "
                           "FROM position_lots GROUP BY code HAVING SUM(shares)>0")
        for lot in lots:
            code = lot["code"]
            price, price_source, price_time, price_date = position_price(conn, code)
            provider_row = (conn.execute(
                "SELECT source FROM quote_marks WHERE code=? AND trade_date=?",
                (code, price_date)).fetchone()
                if price_source == "realtime_snapshot" and price_date else None)
            name = conn.execute("SELECT name,industry FROM stocks WHERE code=?",
                                (code,)).fetchone()
            cost = lot["cost"]
            priced = price is not None
            mv = lot["shares"] * price if priced else None
            unrealized_pnl = round(mv - cost, 2) if priced else None
            advice = conn.execute(
                "SELECT decision_date,action,reason,ref_price FROM position_decisions "
                "WHERE code=? ORDER BY decision_date DESC, id DESC LIMIT 1",
                (code,)).fetchone()
            last_buy = conn.execute(
                "SELECT id,filled_date,decision_date,filled_price,reason FROM orders "
                "WHERE code=? AND side='buy' AND status='filled' "
                "ORDER BY CASE WHEN filled_date IS NOT NULL AND filled_date<>'' "
                "THEN filled_date ELSE decision_date END DESC, id DESC LIMIT 1",
                (code,)).fetchone()
            positions.append({
                "code": code, "name": name["name"] if name else "",
                "industry": name["industry"] if name else "",
                "shares": lot["shares"], "avg_cost": round(cost / lot["shares"], 3),
                "cost_amount": cost,
                "latest_price": price, "price_date": price_date,
                "price_stale": _price_is_stale(price_date, price_time, price_source),
                "quote_provider": provider_row["source"] if provider_row else None,
                "price_source": price_source, "price_time": price_time,
                "valuation_available": priced,
                "market_value": round(mv, 2) if mv is not None else None,
                "unrealized_pnl": unrealized_pnl,
                "unrealized_pct": (unrealized_pnl / cost
                                   if priced and cost else None),
                "weight": None,
                "last_buy_date": ((last_buy["filled_date"] or last_buy["decision_date"])
                                  if last_buy else None),
                "last_buy_price": last_buy["filled_price"] if last_buy else None,
                "last_buy_reason": (last_buy["reason"] or None) if last_buy else None,
                "last_buy_order_id": last_buy["id"] if last_buy else None,
                "ai_advice": dict(advice) if advice else None,
            })
        live = _live_snapshot(acc, positions, snaps)
        if live is not None and live.get("total_assets"):
            view_total = float(live["total_assets"])
        elif snaps and snaps[0]["total_assets"]:
            view_total = float(snaps[0]["total_assets"])
        else:
            view_total = float(acc["cash"])
        for p in positions:
            if p["market_value"] is not None and view_total:
                p["weight"] = round(float(p["market_value"]) / view_total, 4)
        snaps = _merge_live_snapshot(snaps, live)
        return {
            "account": dict(acc), "snapshots": snaps, "positions": positions,
            "next_ai_wakeup": _next_ai_wakeup(conn),
            "latest_ai_review": _latest_ai_review(conn),
        }
    finally:
        conn.close()


@router.get("/orders")
def orders(status: str | None = None, limit: int = 100):
    conn = _conn()
    try:
        q = "SELECT * FROM orders"
        params: list = []
        if status:
            q += " WHERE status=?"
            params.append(status)
        q += " ORDER BY id DESC LIMIT ?"
        params.append(_clamp_limit(limit, 100))
        return {"orders": _rows(conn, q, params)}
    finally:
        conn.close()


@router.get("/trades")
def trades(limit: int = 100):
    conn = _conn()
    try:
        return {"trades": _rows(conn, "SELECT * FROM trades ORDER BY id DESC LIMIT ?",
                                (_clamp_limit(limit, 100),))}
    finally:
        conn.close()


@router.get("/wakeups")
def wakeups(limit: int = 50):
    """AI 自调度唤醒排表：只返回待执行/执行中，不展示已完成历史。"""
    conn = _conn()
    try:
        ws = _rows(
            conn,
            "SELECT id,scheduled_at,status,source,reason,last_error,created_at,"
            "completed_at FROM ai_wakeups "
            "WHERE status IN ('pending','running') "
            "ORDER BY scheduled_at ASC, id ASC LIMIT ?", (_clamp_limit(limit, 50),))
        for w in ws:
            run = conn.execute(
                "SELECT id,run_at,status,error,next_review_at FROM ai_review_runs "
                "WHERE wakeup_id=? ORDER BY id DESC LIMIT 1", (w["id"],)).fetchone()
            w["latest_run"] = dict(run) if run else None
        return {"wakeups": ws}
    finally:
        conn.close()


@router.get("/reviews")
def reviews(date: str | None = None):
    conn = _conn()
    try:
        if date is None:
            r = conn.execute("SELECT MAX(review_date) d FROM reviews").fetchone()
            date = r["d"]
        if date is None:
            return {"date": None, "review": None}
        r = conn.execute("SELECT * FROM reviews WHERE review_date=?", (date,)).fetchone()
        suggestions = _rows(conn, "SELECT * FROM suggestions WHERE review_date=? ORDER BY id",
                            (date,))
        pds = _rows(conn, "SELECT * FROM position_decisions WHERE decision_date=? ORDER BY id",
                    (date,))
        for pd in pds:
            pd["outcomes"] = _rows(
                conn, "SELECT checkpoint,eval_date,ret_pct,index_ret_pct "
                      "FROM position_decision_outcomes WHERE decision_id=? "
                      "ORDER BY checkpoint", (pd["id"],))
        return {"date": date, "review": dict(r) if r else None,
                "suggestions": suggestions, "position_decisions": pds}
    finally:
        conn.close()


@router.get("/history")
def history(limit: int = 60):
    conn = _conn()
    try:
        decisions = _rows(conn, "SELECT run_date,model,ai_status,market_comment,created_at "
                                "FROM daily_decisions ORDER BY run_date DESC LIMIT ?", (_clamp_limit(limit, 60),))
        for d in decisions:
            d["pick_count"] = conn.execute(
                "SELECT COUNT(*) n FROM picks WHERE run_date=?", (d["run_date"],)).fetchone()["n"]
            d["buy_count"] = conn.execute(
                "SELECT COUNT(*) n FROM picks WHERE run_date=? AND action='buy_candidate'",
                (d["run_date"],)).fetchone()["n"]
            snap = conn.execute("SELECT total_assets,cum_return,max_drawdown FROM account_daily "
                                "WHERE date=?", (d["run_date"],)).fetchone()
            d["account"] = dict(snap) if snap else None
            review = conn.execute(
                "SELECT review_date FROM reviews WHERE target_date=? "
                "ORDER BY review_date DESC LIMIT 1", (d["run_date"],)).fetchone()
            d["review_date"] = review["review_date"] if review else None
        return {"history": decisions}
    finally:
        conn.close()


@router.get("/suggestions")
def suggestions(limit: int = 100):
    conn = _conn()
    try:
        return {"suggestions": _rows(
            conn, "SELECT * FROM suggestions ORDER BY id DESC LIMIT ?",
            (_clamp_limit(limit, 100),))}
    finally:
        conn.close()


class AISettingsIn(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key: str = ""


def _ai_state() -> dict:
    configured = bool(settings.ai_base_url and settings.ai_api_key and settings.ai_model)
    conn = _conn()
    try:
        overrides = load_ai_overrides(conn)
    finally:
        conn.close()
    return {
        "base_url": settings.ai_base_url,
        "model": settings.ai_model,
        "key_configured": bool(settings.ai_api_key),
        "key_masked": mask_key(settings.ai_api_key),
        "source": "db" if overrides else ("env" if configured else "none"),
    }


def _validate_ai(body: AISettingsIn) -> tuple[str, str, str]:
    base = (body.base_url or "").strip().rstrip("/")
    model = (body.model or "").strip()
    if not base or not model:
        raise HTTPException(400, "接口地址与模型名必填")
    if not (base.startswith("http://") or base.startswith("https://")):
        raise HTTPException(400, "接口地址必须以 http:// 或 https:// 开头")
    key = (body.api_key or "").strip() or settings.ai_api_key
    if not key:
        raise HTTPException(400, "API Key 未配置")
    return base, model, key


@router.get("/settings/ai")
def get_ai_settings():
    return _ai_state()


@router.post("/settings/ai")
def save_ai_settings(body: AISettingsIn):
    """保存本机配置并立即覆盖当前进程的 AI 设置（无需重启）。"""
    base, model, key = _validate_ai(body)
    conn = _conn()
    try:
        save_ai_overrides(conn, base, model, (body.api_key or "").strip())
        apply_ai_overrides(settings, load_ai_overrides(conn))
    finally:
        conn.close()
    return _ai_state()


@router.post("/settings/ai/test")
def test_ai_settings(body: AISettingsIn):
    """用表单值（不落库）做一次最小请求，验证地址/模型/Key 是否可用。"""
    base, model, key = _validate_ai(body)
    try:
        reply = probe_ai(base, key, model, settings.ai_proxy or None)
    except AIError as e:
        return {"ok": False, "message": str(e)}
    return {"ok": True, "message": f"连接成功：{reply}"}


@router.post("/jobs/run")
def run_job(job: str = "daily"):
    """手动触发（运维/测试用）。后台线程执行，立即返回；状态见 /api/status。"""
    if job not in ("daily", "morning"):
        raise HTTPException(400, "job 须为 daily 或 morning")
    from .pipeline import beijing_today

    today = beijing_today()
    conn = _conn()
    try:
        if active_job(conn, job, today):
            raise HTTPException(409, "已有任务在运行")
    finally:
        conn.close()
    if not _job_lock.acquire(blocking=False):
        raise HTTPException(409, "已有任务在运行")

    def _work():
        from .pipeline import run_daily, run_morning
        conn = _conn()
        try:
            if job == "daily":
                run_daily(conn, settings)
            else:
                run_morning(conn, settings)
        except Exception:
            pass  # 已记录到 job_runs / 日志
        finally:
            conn.close()
            _job_lock.release()

    threading.Thread(target=_work, daemon=True).start()
    return {"status": "started", "job": job}