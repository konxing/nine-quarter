"""每日自动执行流程编排（盘后全流程 + 上午订单处理）。

顺序：交易日历门控 -> 行情更新与覆盖率校验 -> 次日订单撮合（开盘价）->
收盘估值 -> 初筛 -> 新闻 -> AI 选股 -> 生成次日模拟订单 -> 复盘昨日 -> 日报。

数据未就绪抛 DataNotReadyError（调度器稍后重试），绝不用旧行情冒充当日。
AI 失效降级：不产生新选股/订单，仍完成估值与量化复盘。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import sqlite3
import uuid
from zoneinfo import ZoneInfo

from .ai_analysis.client import AIClient, AIError
from .ai_analysis.history import build_history
from .ai_analysis.prompts import PICK_PROMPT_VERSION
from .ai_analysis.stock_pick import PickValidationError, build_payload, pick_stocks
from .ai_analysis.wakeup import capture_quotes
from .config import (
    MORNING_INDUSTRY_LIMIT_DEFAULT,
    MORNING_INDUSTRY_LIMIT_MAX,
    Settings,
)
from .data_sources.baostock_source import BaoStockSource, DataSourceError
from .data_sources.calendar import is_trading_day, prev_trading_day
from .data_sources.collector import active_stock_codes
from .data_sources.info import refresh_market_info
from .data_sources.news_collect import collect_news
from .data_sources.sina_source import reported_quote_at
from .data_sources.update import (
    ensure_calendar,
    latest_available_date,
    refresh_priority_codes,
    refresh_stock_pool,
    update_bars,
    update_indices,
)
from .data_sources.validate import check_coverage, check_indices
from .migrations import SCHEMA_VERSION
from .review.review_pipeline import run_review
from .runtime.jobs import (
    JobHeartbeat,
    LeaseLostError,
    acquire_job,
    database_path,
    ensure_job_owner,
    finish_job,
)
from .runtime.provenance import record_decision_attempt
from .screening.pipeline import run_prescreen
from .simulation.account import ensure_account, get_account, get_positions, mark_to_market
from .simulation.broker import create_order, process_pending_orders
from .simulation.planning import plan_buy
from .simulation.polling import is_trading_session, next_poll_interval
from .simulation.quotes import position_price, save_quotes

log = logging.getLogger("nine-quarter.pipeline")


class DataNotReadyError(RuntimeError):
    """当日行情尚未发布完整，停止并等待重试。"""


def beijing_today() -> str:
    return dt.datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


def make_client(cfg: Settings) -> AIClient | None:
    if not (cfg.ai_base_url and cfg.ai_api_key and cfg.ai_model):
        return None
    return AIClient(cfg.ai_base_url, cfg.ai_api_key, cfg.ai_model,
                    temperature=cfg.ai_temperature, timeout=cfg.ai_timeout,
                    max_tokens=cfg.ai_max_tokens, proxy=cfg.ai_proxy or None)


def _cost_kwargs(cfg: Settings) -> dict:
    return dict(commission_rate=cfg.commission_rate, min_commission=cfg.min_commission,
                stamp_tax_rate=cfg.stamp_tax_rate, transfer_fee_rate=cfg.transfer_fee_rate)


def _bars_on(conn, date, codes=None) -> dict[str, dict]:
    q = ("SELECT code,open,high,low,close,preclose,volume,trade_status,is_st "
         "FROM daily_bars WHERE date=?")
    params = [date]
    if codes is not None:
        if not codes:
            return {}
        q += " AND code IN (%s)" % ",".join("?" * len(codes))
        params += list(codes)
    return {r["code"]: dict(r) for r in conn.execute(q, params)}


def _is_st_on(conn: sqlite3.Connection, code: str, date: str) -> int:
    """盘中快照没有 ST 标记，沿用最近一个不晚于当日的真实标记。"""
    row = conn.execute(
        "SELECT is_st FROM daily_bars WHERE code=? AND date<=? "
        "ORDER BY date DESC LIMIT 1", (code, date)).fetchone()
    return int(row["is_st"] or 0) if row is not None else 0


def _save_screen(conn, screen: dict) -> None:
    conn.execute(
        "INSERT INTO screen_runs(run_date,rule_version,market_env,candidates,created_at) "
        "VALUES (?,?,?,?,datetime('now')) "
        "ON CONFLICT(run_date) DO UPDATE SET rule_version=excluded.rule_version, "
        "market_env=excluded.market_env, candidates=excluded.candidates",
        (screen["run_date"], screen["rule_version"],
         json.dumps(screen["market_env"], ensure_ascii=False),
         json.dumps(screen["candidates"], ensure_ascii=False)))
    conn.commit()


def _save_picks(conn, run_date, result, model, ai_status) -> None:
    conn.execute(
        "INSERT INTO daily_decisions(run_date,model,ai_status,ai_raw,market_comment,created_at) "
        "VALUES (?,?,?,?,?,datetime('now')) "
        "ON CONFLICT(run_date) DO UPDATE SET model=excluded.model, ai_status=excluded.ai_status, "
        "ai_raw=excluded.ai_raw, market_comment=excluded.market_comment",
        (run_date, model, ai_status,
         json.dumps(result.get("raw", {}), ensure_ascii=False),
         result.get("market_comment", "")))
    for p in result.get("picks", []):
        conn.execute(
            "INSERT INTO picks(run_date,code,name,action,ref_price,ref_price_time,reason,"
            "bull_logic,bear_risks,horizon,buy_trigger,invalid_condition,edge_vs_peers,"
            "potential_level,suggested_weight,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now')) "
            "ON CONFLICT(run_date,code) DO UPDATE SET name=excluded.name, "
            "action=excluded.action, ref_price=excluded.ref_price, "
            "ref_price_time=excluded.ref_price_time, reason=excluded.reason, "
            "bull_logic=excluded.bull_logic, bear_risks=excluded.bear_risks, "
            "horizon=excluded.horizon, buy_trigger=excluded.buy_trigger, "
            "invalid_condition=excluded.invalid_condition, "
            "edge_vs_peers=excluded.edge_vs_peers, "
            "potential_level=excluded.potential_level, "
            "suggested_weight=excluded.suggested_weight",
            (run_date, p["code"], p["name"], p["action"], p["ref_price"],
             p["ref_price_time"], p["reason"], p["bull_logic"], p["bear_risks"],
             p["horizon"], p["buy_trigger"], p["invalid_condition"], p["edge_vs_peers"],
             p["potential_level"], p["suggested_weight"]))
        p["id"] = conn.execute(
            "SELECT id FROM picks WHERE run_date=? AND code=?",
            (run_date, p["code"])).fetchone()["id"]
    conn.commit()


def _update_market_data(conn: sqlite3.Connection, cfg: Settings, today: str) -> str:
    """更新行情到当日并校验覆盖率。未就绪抛 DataNotReadyError。返回目标日期。

    AI/持仓优先代码只决定拉取顺序并先提交；完整更新、失败率与覆盖率/指数门禁不变。
    """
    try:
        priority_codes = refresh_priority_codes(conn)
    except Exception as e:  # 优先级只是排序优化，不得阻断行情更新
        log.warning("行情优先代码解析失败，按普通顺序更新：%s", e)
        priority_codes = []
    if priority_codes:
        log.info("盘后日线优先更新 %d 只（AI/持仓/待成交/候选）：%s",
                 len(priority_codes), ", ".join(priority_codes[:20]))
    with BaoStockSource() as bs:
        refresh_stock_pool(conn, bs)
        target = latest_available_date(bs, today)
        if target != today:
            raise DataNotReadyError(f"行情未更新到当日（最新 {target}，期望 {today}）")
        start = (dt.date.fromisoformat(today)
                 - dt.timedelta(days=cfg.backfill_calendar_days)).isoformat()
        stats = update_bars(conn, bs, start, target,
                            priority_codes=priority_codes)
        update_indices(conn, bs, start, target, cfg.index_codes)
    if isinstance(stats, dict) and stats.get("priority_total"):
        log.info("优先代码已先更新并提交：成功 %s 跳过 %s 失败 %s 缺失 %s",
                 stats.get("priority_updated"), stats.get("priority_skipped"),
                 stats.get("priority_failed"), stats.get("priority_missing"))
    ok, _cov, detail = check_coverage(conn, target, cfg.min_data_coverage)
    if not ok:
        raise DataNotReadyError(detail)
    indices_ok, index_detail = check_indices(conn, target, cfg.index_codes)
    if not indices_ok:
        raise DataNotReadyError(index_detail)
    return target


def _finish_leased_job(conn, name, biz_date, owner, status, message=""):
    try:
        finish_job(conn, name, biz_date, owner, status, message)
    except LeaseLostError as e:
        log.warning("任务结束时租约已丢失，不覆盖新执行者：%s", e)


def run_daily(conn: sqlite3.Connection, cfg: Settings, today: str | None = None,
              client: AIClient | None = None) -> dict:
    today = today or beijing_today()
    cfg.ensure_dirs()
    ensure_account(conn, cfg.initial_capital)

    with BaoStockSource() as bs:
        ensure_calendar(conn, bs,
                        (dt.date.fromisoformat(today) - dt.timedelta(days=10)).isoformat(),
                        (dt.date.fromisoformat(today) + dt.timedelta(days=30)).isoformat())
    if not is_trading_day(conn, today):
        log.info("%s 非交易日，跳过", today)
        return {"status": "skipped", "reason": "非交易日", "date": today}

    done = conn.execute(
        "SELECT status FROM job_runs WHERE job_name='daily' AND biz_date=?",
        (today,)).fetchone()
    if done and done["status"] == "success":
        # 当日流程已完成不重跑；但若此前仅因 AI 不可用而留下空结果，
        # 且现在 AI 已配置，则允许重试一次 AI 选股，避免整天缺失主观结论。
        prev = conn.execute(
            "SELECT ai_status FROM daily_decisions WHERE run_date=?",
            (today,)).fetchone()
        ai_failed = prev is not None and prev["ai_status"] != "ok"
        if not (ai_failed and make_client(cfg) is not None):
            return {"status": "skipped", "reason": "当日已完成", "date": today}

    owner = uuid.uuid4().hex
    if not acquire_job(conn, "daily", today, owner):
        return {"status": "skipped", "reason": "任务正在运行", "date": today}
    heartbeat = JobHeartbeat(database_path(conn), "daily", today, owner).start()
    client = client if client is not None else make_client(cfg)
    try:
        ensure_job_owner(conn, "daily", today, owner)
        # 1 行情更新与覆盖率校验
        target = _update_market_data(conn, cfg, today)
        ensure_job_owner(conn, "daily", today, owner)

        # 2 撮合昨日订单（今日开盘价，无未来价格）
        pending_codes = [r["code"] for r in conn.execute(
            "SELECT DISTINCT code FROM orders WHERE status='pending'")]
        bars_today = _bars_on(conn, target, pending_codes)
        fill_events = process_pending_orders(
            conn, target, bars_today, cfg.order_expire_days, _cost_kwargs(cfg),
            max_position_weight=cfg.max_position_weight,
            chinext_min_assets=cfg.chinext_min_assets,
            star_min_assets=cfg.star_min_assets)

        # 3 收盘估值
        held = list(get_positions(conn).keys())
        prices = {c: b["close"] for c, b in _bars_on(conn, target, held).items()
                  if b.get("close") is not None}
        snap = mark_to_market(conn, target, prices)

        # 4 初筛
        screen = run_prescreen(
            conn, target, prescreen_count=cfg.prescreen_count,
            min_history=cfg.min_history_bars, min_avg_amount=cfg.min_avg_amount_20d,
            min_price=cfg.min_price, exclude_st=cfg.exclude_st,
            allow_chinext=snap["total_assets"] >= cfg.chinext_min_assets,
            allow_star=snap["total_assets"] >= cfg.star_min_assets)
        _save_screen(conn, screen)
        cand_codes = [c["code"] for c in screen["candidates"]]

        # 5 新闻
        news_by_code, market_news = collect_news(conn, target, cand_codes, client)

        # 6 AI 选股 + 次日订单
        ai_status = "ok"
        ai_error = ""
        result = {"picks": [], "market_comment": "", "raw": {}}
        holdings_summary = [
            {"code": c, "weight": round(p["cost_amount"] / snap["total_assets"], 4)}
            for c, p in get_positions(conn).items()]
        payload = build_payload(screen, news_by_code, market_news,
                                holdings_summary, cfg.max_position_weight)
        if client is None:
            ai_status = "failed"
            ai_error = "AI 未配置（需 AI_MODEL）"
            result["market_comment"] = f"{ai_error}，当日不产生选股"
        else:
            try:
                result = pick_stocks(
                    client, payload, screen["candidates"], cfg.max_position_weight,
                    history_provider=lambda code, period, limit: build_history(
                        conn, code, period, limit, as_of=target))
            except PickValidationError as e:
                ai_status = "failed"
                ai_error = str(e)
                result["raw"] = e.raw
                result["market_comment"] = f"AI 选股失败：{e}"
                log.warning("AI 选股失败 %s: %s", target, e)
            except (AIError, ValueError) as e:
                ai_status = "failed"
                ai_error = str(e)
                result["market_comment"] = f"AI 选股失败：{e}"
                log.warning("AI 选股失败 %s: %s", target, e)
        ensure_job_owner(conn, "daily", today, owner)
        record_decision_attempt(conn, {
            "run_date": target,
            "rule_version": screen["rule_version"],
            "model": cfg.ai_model,
            "prompt_version": PICK_PROMPT_VERSION,
            "schema_version": SCHEMA_VERSION,
            "ai_temperature": cfg.ai_temperature,
            "screen": screen,
            "input": payload,
            "raw_output": result.get("raw", {}),
            "status": ai_status,
            "error": ai_error,
        })
        _save_picks(conn, target, result, cfg.ai_model, ai_status)

        created_orders = []
        if ai_status == "ok":
            acc = get_account(conn)
            positions = get_positions(conn)
            for p in result["picks"]:
                if p["action"] != "buy_candidate":
                    continue
                held = positions.get(p["code"])
                held_value = (held["shares"] * (prices.get(p["code"]) or held["avg_cost"])
                              if held else 0.0)
                plan = plan_buy(p, snap["total_assets"], acc["cash"],
                                cfg.max_position_weight, held_value=held_value,
                                chinext_min_assets=cfg.chinext_min_assets,
                                star_min_assets=cfg.star_min_assets)
                if plan:
                    oid = create_order(conn, target, plan["code"], plan["name"], "buy",
                                       plan["target_weight"], plan["planned_shares"],
                                       plan["ref_price"], plan["reason"], pick_id=p["id"])
                    created_orders.append(oid)

        ensure_job_owner(conn, "daily", today, owner)
        # 7 复盘昨日决策
        prev = prev_trading_day(conn, target)
        review_status = None
        review_result: dict = {}
        if prev:
            rv = run_review(conn, client or _NoAIClient(), target, prev,
                            cfg.reports_dir,
                            wakeup_max_pending=cfg.wakeup_max_pending,
                            wakeup_min_after_minutes=cfg.wakeup_min_after_minutes,
                            wakeup_max_after_days=cfg.wakeup_max_after_days,
                            wakeup_default_minutes=cfg.wakeup_default_minutes,
                            wakeup_open_time=cfg.wakeup_open_time)
            review_status = rv["ai_status"]
            review_result = rv

        # 8 日报
        _write_daily_report(conn, cfg, target, screen, result, ai_status, snap,
                            fill_events, created_orders, review_status,
                            review_result)
        finish_job(conn, "daily", target, owner, "success",
                   f"picks={len(result['picks'])} orders={len(created_orders)} ai={ai_status}")
        return {"status": "success", "date": target, "ai_status": ai_status,
                "picks": len(result["picks"]), "orders": len(created_orders),
                "fills": len(fill_events), "review": review_status,
                "next_wakeup": review_result.get("next_wakeup_at"),
                "next_wakeups": review_result.get("next_wakeups_at"),
                "wakeup_fallback": review_result.get("wakeup_fallback"),
                "total_assets": snap["total_assets"]}
    except DataNotReadyError as e:
        _finish_leased_job(conn, "daily", today, owner, "data_not_ready", str(e))
        log.warning("数据未就绪 %s: %s", today, e)
        raise
    except Exception as e:
        _finish_leased_job(conn, "daily", today, owner, "failed", str(e))
        log.exception("每日流程失败 %s", today)
        raise
    finally:
        heartbeat.stop()


class _NoAIClient:
    def chat_json(self, *a, **k):
        raise AIError("AI 未配置")


def _write_daily_report(conn, cfg, target, screen, result, ai_status, snap,
                        fills, orders, review_status, review_result=None) -> None:
    lines = [f"# nine-quarter 每日报告 {target}", ""]
    lines.append(f"市场环境：{screen['market_env'].get('regime')}；"
                 f"初筛 {screen['stats']['passed']} 只通过，候选 {len(screen['candidates'])} 只")
    lines.append(f"账户总资产：{snap['total_assets']}；累计收益：{snap['cum_return']:.2%}；"
                 f"最大回撤：{snap['max_drawdown']:.2%}")
    lines.append(f"今日撮合：{len(fills)} 笔；新建模拟订单：{len(orders)} 笔")
    lines.append("")
    lines.append(f"## AI 选股（{ai_status}）")
    lines.append(result.get("market_comment", ""))
    for p in result.get("picks", []):
        lines.append(f"- {p['code']} {p['name']} [{p['action']}] 仓位{p['suggested_weight']:.0%} "
                     f"潜力{p['potential_level']}：{p['reason']}")
        lines.append(f"  - 上涨逻辑：{p['bull_logic']}；风险：{p['bear_risks']}")
    if not result.get("picks"):
        lines.append("- 当日无选股（空仓或 AI 不可用）")
    lines.append("")
    lines.append(f"## 复盘（{review_status}）")
    lines.append(f"详见复盘文件 reports/{target}.md")
    next_wakeup = (review_result or {}).get("next_wakeup_at")
    if next_wakeup:
        fallback = (review_result or {}).get("wakeup_fallback")
        suffix = "（60 分钟兜底）" if fallback else ""
        lines.append(f"下次 AI 唤醒：{next_wakeup}{suffix}")
    (cfg.reports_dir / f"daily-{target}.md").write_text("\n".join(lines) + "\n",
                                                      encoding="utf-8")


def _morning_industry_limit(cfg: Settings) -> int:
    """晨间行业补全上限：配置异常或缺失时回落到默认值，保证永远有界。"""
    value = getattr(cfg, "morning_industry_limit", None)
    if isinstance(value, bool) or not isinstance(value, int):
        return MORNING_INDUSTRY_LIMIT_DEFAULT
    return max(0, min(MORNING_INDUSTRY_LIMIT_MAX, value))


def run_intraday(conn: sqlite3.Connection, cfg: Settings,
                 today: str | None = None,
                 now: dt.datetime | None = None) -> dict:
    """盘中快照执行：不依赖当日完整日线，用实时快照撮合挂单并刷新估值。

    与 run_daily 的区别：run_daily 是盘后完整流程，强制当日日线已发布；
    本函数用于盘中手动触发。拿不到快照的代码记为 missing。撮合优先采用
    数据源的行情时点，同日订单要求 trade_at > decision_at。
    """
    today = today or beijing_today()
    cfg.ensure_dirs()
    ensure_account(conn, cfg.initial_capital)
    try:
        if not is_trading_day(conn, today):
            return {"status": "skipped", "reason": "非交易日", "date": today}
    except ValueError:
        return {"status": "skipped", "reason": "日历未覆盖", "date": today}
    owner = uuid.uuid4().hex
    if not acquire_job(conn, "intraday", today, owner):
        return {"status": "skipped", "reason": "任务正在运行", "date": today}
    heartbeat = JobHeartbeat(database_path(conn), "intraday", today, owner).start()
    try:
        ensure_job_owner(conn, "intraday", today, owner)
        pending_codes = {r["code"] for r in conn.execute(
            "SELECT DISTINCT code FROM orders WHERE status='pending'")}
        codes = sorted(pending_codes | set(get_positions(conn)))
        bars: dict[str, dict] = {}
        prices: dict[str, float] = {}
        missing: list[str] = []
        quote_rows: list[tuple[str, str, float, str, str]] = []
        quote_map = capture_quotes(codes)
        captured = now or dt.datetime.now(ZoneInfo("Asia/Shanghai"))
        quote_at = captured.isoformat()
        for code in codes:
            quote = quote_map.get(code) or {}
            latest = quote.get("latest")
            preclose = quote.get("preclose")
            high = quote.get("high")
            low = quote.get("low")
            volume = quote.get("volume")
            if (quote.get("available") is False or quote.get("stale")
                    or quote.get("timestamp_unverified")
                    or latest is None or preclose is None
                    or high is None or low is None or volume is None):
                missing.append(code)
                continue
            bars[code] = {
                "open": float(latest), "high": float(high), "low": float(low),
                "close": float(latest), "preclose": float(preclose),
                "volume": float(volume), "trade_status": 1,
                "is_st": _is_st_on(conn, code, today),
                "trade_at": (reported_quote_at(quote) or captured).isoformat(),
            }
            prices[code] = float(latest)
            source_at = reported_quote_at(quote)
            quote_rows.append((
                code, today, float(latest),
                source_at.isoformat() if source_at else quote_at,
                quote.get("source") or "snapshot_capture"))
        cash = get_account(conn)["cash"]
        account_assets = cash + sum(
            pos["shares"] * prices.get(code, pos["avg_cost"])
            for code, pos in get_positions(conn).items())
        events = process_pending_orders(
            conn, today, bars, cfg.order_expire_days, _cost_kwargs(cfg),
            price_source="realtime_snapshot",
            max_position_weight=cfg.max_position_weight,
            chinext_min_assets=cfg.chinext_min_assets,
            star_min_assets=cfg.star_min_assets,
            account_total_assets=account_assets,
            unavailable_codes=set(missing))
        if quote_rows:
            save_quotes(conn, quote_rows)
        for code in get_positions(conn):
            if code not in prices:
                price, _, _, _ = position_price(conn, code)
                if price is not None:
                    prices[code] = price
        fills = [e for e in events if e.get("action") == "filled"]
        snap = mark_to_market(conn, today, prices)
        log.info("盘中快照执行 %s：成交%d 笔/尝试%d 笔，快照%d 只，缺失%d 只",
                 today, len(fills), len(events), len(bars), len(missing))
        message = (f"fills={len(fills)} attempts={len(events)} quotes={len(bars)} "
                   f"missing={len(missing)}")
        finish_job(conn, "intraday", today, owner, "success", message)
        return {"status": "success", "date": today, "fills": len(fills),
                "attempts": len(events), "quotes": len(bars),
                "missing_quotes": missing, "quote_at": quote_at,
                "total_assets": snap["total_assets"]}
    except Exception as e:
        _finish_leased_job(conn, "intraday", today, owner, "failed", str(e))
        log.exception("盘中快照执行失败 %s", today)
        raise
    finally:
        heartbeat.stop()


def run_order_poll(conn: sqlite3.Connection, cfg: Settings,
                   now: dt.datetime | None = None) -> dict:
    """交易时段限价委托轮询：只处理 pending 委托，无委托不请求行情。

    返回 next_interval，供调度器按“现价离限价的距离”决定下一轮间隔。
    """
    tz = ZoneInfo(cfg.timezone)
    now = now or dt.datetime.now(tz)
    if now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    else:
        now = now.astimezone(tz)
    max_seconds = max(0.5, float(cfg.order_poll_max_seconds))
    if not is_trading_session(now, cfg.timezone):
        return {"status": "skipped", "reason": "非交易时段",
                "fills": 0, "next_interval": max_seconds}
    today = now.date().isoformat()
    try:
        if not is_trading_day(conn, today):
            return {"status": "skipped", "reason": "非交易日",
                    "fills": 0, "next_interval": max_seconds}
    except ValueError:
        return {"status": "skipped", "reason": "日历未覆盖",
                "fills": 0, "next_interval": max_seconds}

    pending = [dict(r) for r in conn.execute(
        "SELECT * FROM orders WHERE status='pending' ORDER BY id")]
    if not pending:
        return {"status": "idle", "reason": "无待成交委托", "fills": 0,
                "quotes": 0, "next_interval": max_seconds}

    codes = sorted({row["code"] for row in pending})
    quotes = capture_quotes(codes)
    bars: dict[str, dict] = {}
    prices: dict[str, float] = {}
    missing: list[str] = []
    quote_rows: list[tuple[str, str, float, str, str]] = []
    quote_at = now.isoformat()
    for code in codes:
        quote = quotes.get(code) or {}
        latest = quote.get("latest")
        preclose = quote.get("preclose")
        high = quote.get("high")
        low = quote.get("low")
        volume = quote.get("volume")
        # 缺任一关键字段或行情非当日，都视为不可成交，不用最新价/假成交量补齐。
        if (quote.get("available") is False or quote.get("stale")
                    or quote.get("timestamp_unverified")
                or latest is None or preclose is None
                or high is None or low is None or volume is None):
            missing.append(code)
            continue
        bars[code] = {
            "open": float(latest), "high": float(high), "low": float(low),
            "close": float(latest), "preclose": float(preclose),
            "volume": float(volume), "trade_status": 1,
            "is_st": _is_st_on(conn, code, today),
            "trade_at": (reported_quote_at(quote) or now).isoformat(),
        }
        prices[code] = float(latest)
        source_at = reported_quote_at(quote)
        quote_rows.append((
            code, today, float(latest),
            source_at.isoformat() if source_at else quote_at,
            quote.get("source") or "snapshot_capture"))

    cash = get_account(conn)["cash"]
    account_assets = cash + sum(
        pos["shares"] * prices.get(code, pos["avg_cost"])
        for code, pos in get_positions(conn).items())
    events = process_pending_orders(
        conn, today, bars, cfg.order_expire_days, _cost_kwargs(cfg),
        price_source="realtime_snapshot",
        max_position_weight=cfg.max_position_weight,
        chinext_min_assets=cfg.chinext_min_assets,
        star_min_assets=cfg.star_min_assets,
        account_total_assets=account_assets,
        ignore_missing_bars=True)
    remaining = [dict(r) for r in conn.execute(
        "SELECT code,side,limit_price FROM orders WHERE status='pending' ORDER BY id")]
    interval = next_poll_interval(
        remaining, {code: {"latest": px} for code, px in prices.items()},
        cfg.order_poll_min_seconds, cfg.order_poll_max_seconds,
        cfg.order_poll_full_scale_pct)
    fills = [event for event in events if event.get("action") == "filled"]
    if quote_rows:
        save_quotes(conn, quote_rows)
    if fills:
        # 盘中成交会改变现金/持仓，立即按“实时优先、缺价回退收盘”刷新当日快照。
        prices_now: dict[str, float] = {}
        for code in get_positions(conn):
            price = prices.get(code)
            if price is None:
                price, _, _, _ = position_price(conn, code)
            if price is not None:
                prices_now[code] = price
        mark_to_market(conn, today, prices_now)
    return {
        "status": "success", "date": today, "fills": len(fills),
        "attempts": len(events), "quotes": len(bars), "missing_quotes": missing,
        "quote_at": quote_at, "next_interval": interval,
    }


def run_morning(conn: sqlite3.Connection, cfg: Settings,
                today: str | None = None) -> dict:
    """上午按实时可得价格处理昨日订单，随后刷新市值与缺失行业。

    订单失败 -> 任务失败（不刷新行情信息、不伪报成功）。
    行情信息失败/降级 -> 已成功订单不回滚，任务仍成功并明确记录降级原因。
    """
    today = today or beijing_today()
    ensure_account(conn, cfg.initial_capital)
    try:
        if not is_trading_day(conn, today):
            return {"status": "skipped", "reason": "非交易日"}
    except ValueError:
        return {"status": "skipped", "reason": "日历未覆盖"}
    owner = uuid.uuid4().hex
    if not acquire_job(conn, "morning", today, owner):
        return {"status": "skipped", "reason": "任务正在运行", "date": today}
    heartbeat = JobHeartbeat(database_path(conn), "morning", today, owner).start()
    try:
        ensure_job_owner(conn, "morning", today, owner)
        pending = conn.execute(
            "SELECT DISTINCT code FROM orders WHERE status='pending' AND decision_date<?",
            (today,)).fetchall()
        quote_at = dt.datetime.now(ZoneInfo(cfg.timezone)).isoformat()
        held_codes = set(get_positions(conn))
        quote_map = capture_quotes(sorted({r["code"] for r in pending}
                                          | held_codes))
        bars: dict[str, dict] = {}
        quotes: dict[str, float] = {}
        quote_rows: list[tuple[str, str, float, str, str]] = []
        missing_pending: list[str] = []
        for r in pending:
            code = r["code"]
            quote = quote_map.get(code) or {}
            latest = quote.get("latest")
            preclose = quote.get("preclose")
            high = quote.get("high")
            low = quote.get("low")
            volume = quote.get("volume")
            if (quote.get("available") is False or quote.get("stale")
                    or quote.get("timestamp_unverified")
                    or latest is None or preclose is None
                    or high is None or low is None or volume is None):
                missing_pending.append(code)
                continue
            bars[code] = {
                "open": float(latest), "high": float(high), "low": float(low),
                "close": float(latest), "preclose": float(preclose),
                "volume": float(volume), "trade_status": 1,
                "is_st": _is_st_on(conn, code, today),
            }
            quotes[code] = float(latest)
            source_at = reported_quote_at(quote)
            quote_rows.append((
                code, today, float(latest),
                source_at.isoformat() if source_at else quote_at,
                quote.get("source") or "snapshot_capture"))
        # 持仓也要在开盘后刷新估值，页面不能一直停在昨日收盘。
        for code in sorted(held_codes - set(quotes)):
            quote = quote_map.get(code) or {}
            latest = quote.get("latest")
            if (quote.get("available") is False or quote.get("stale")
                    or quote.get("timestamp_unverified")
                    or latest is None):
                continue
            quotes[code] = float(latest)
            source_at = reported_quote_at(quote)
            quote_rows.append((
                code, today, float(latest),
                source_at.isoformat() if source_at else quote_at,
                quote.get("source") or "snapshot_capture"))
        ensure_job_owner(conn, "morning", today, owner)
        cash_now = get_account(conn)["cash"]
        equity_now = cash_now
        for code, pos in get_positions(conn).items():
            price = quotes.get(code)
            if price is None:
                price, _, _, _ = position_price(conn, code)
            if price is None:
                price = pos["avg_cost"]
            equity_now += pos["shares"] * price
        events = process_pending_orders(
            conn, today, bars, cfg.order_expire_days, _cost_kwargs(cfg),
            price_source="realtime_snapshot",
            max_position_weight=cfg.max_position_weight,
            chinext_min_assets=cfg.chinext_min_assets,
            star_min_assets=cfg.star_min_assets,
            account_total_assets=equity_now,
            unavailable_codes=set(missing_pending))
        if quote_rows:
            save_quotes(conn, quote_rows)
        # 成交后持仓可能变化，按“实时优先、缺价回退最近收盘”写当日估值快照。
        prices: dict[str, float] = {}
        for code in get_positions(conn):
            price = quotes.get(code)
            if price is None:
                price, _, _, _ = position_price(conn, code)
            if price is not None:
                prices[code] = price
        snap = mark_to_market(conn, today, prices)
        log.info("上午撮合 %s：%d 笔，估值快照 %.2f",
                 today, len(events), snap["total_assets"])

        # 订单已成功落库后才刷新行情信息；其失败绝不回滚订单，也绝不伪报成功掩盖订单失败。
        # 行业补全按配置上限分批推进，任何情况下都不会无界逐股请求。
        try:
            market_info = refresh_market_info(
                conn, industry_limit=_morning_industry_limit(cfg))
        except Exception as e:
            log.exception("上午行情信息刷新失败（订单处理已成功，不回滚）")
            market_info = {"status": "failed",
                           "message": f"行情信息刷新异常：{e}"}
        market_status = market_info.get("status") or "ok"
        deferred = (market_info.get("industry") or {}).get("deferred") or 0
        message = f"fills={len(events)}"
        if market_status != "ok":
            reason = market_info.get("message") or "行情信息刷新失败"
            message += f"；行情信息降级（{market_status}）：{reason}"
            log.warning("上午行情信息降级 %s：%s", today, reason)
        else:
            if deferred:
                message += f"；行业延后 {deferred}只"
            log.info("上午行情信息刷新完成 %s：%s", today,
                     market_info.get("message", ""))
        finish_job(conn, "morning", today, owner, "success", message)
        return {"status": "success", "date": today, "fills": len(events),
                "market_info": market_info}
    except Exception as e:
        _finish_leased_job(conn, "morning", today, owner, "failed", str(e))
        log.exception("上午撮合失败 %s", today)
        raise
    finally:
        heartbeat.stop()
