"""复盘编排：时点量化摘要 -> AI 复盘 -> 原子保存报告、建议、持仓判断与卖单。

AI 失效时降级为纯量化报告。收盘价口径与账户成交口径始终分开。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from ..ai_analysis.client import AIError
from ..ai_analysis.prompts import REVIEW_PROMPT_VERSION, REVIEW_SYSTEM
from ..ai_analysis.wakeup import (
    DEFAULT_AFTER_MINUTES,
    DEFER_OPEN_TIME,
    MAX_AFTER_DAYS,
    MIN_AFTER_MINUTES,
    beijing_now,
    parse_next_reviews,
    pending_wakeups,
    schedule_wakeups,
)
from ..db import transaction
from ..migrations import SCHEMA_VERSION
from ..runtime.provenance import record_review_attempt
from ..simulation.broker import create_order
from ..simulation.ledger import replay
from ..simulation.planning import plan_sell
from .tracker import update_outcomes, update_position_outcomes

log = logging.getLogger("nine-quarter.review")


def _latest_price(conn, code, date):
    r = conn.execute("SELECT close FROM daily_bars WHERE code=? AND date=?",
                     (code, date)).fetchone()
    return float(r["close"]) if r and r["close"] is not None else None


def _account_view(conn, pick_id: int, state: dict,
                  mark_price: float | None) -> dict:
    """只归因到该推荐关联订单产生的买入及后续 FIFO 卖出。"""
    view = state["pick_views"].get(pick_id)
    if view is None:
        linked = conn.execute(
            "SELECT 1 FROM orders WHERE pick_id=? LIMIT 1", (pick_id,)).fetchone()
        return {"bought": False,
                "attribution": "no_fill" if linked else "unlinked"}
    bought = int(view["bought_shares"])
    if bought <= 0:
        return {"bought": False, "attribution": "unlinked"}
    remaining_value = (int(view["remaining_shares"]) * mark_price
                       if mark_price is not None else None)
    account_ret = None
    if remaining_value is not None and view["buy_cost"]:
        account_ret = ((remaining_value + view["net_sell_proceeds"])
                       / view["buy_cost"] - 1) * 100
    return {
        "bought": True,
        "attribution": "exact",
        "fill_date": view["first_fill_date"],
        "fill_price": round(view["buy_amount"] / bought, 4),
        "unit_cost": round(view["buy_cost"] / bought, 4),
        "shares": bought,
        "remaining_shares": int(view["remaining_shares"]),
        "sold_shares": int(view["sold_shares"]),
        "fees": round(view["buy_fees"] + view["sell_fees"], 2),
        "net_sell_proceeds": round(view["net_sell_proceeds"], 2),
        "mark_price": mark_price,
        "account_ret_pct": round(account_ret, 4) if account_ret is not None else None,
    }


def build_quant_summary(conn, target_date: str, eval_date: str,
                        index_code: str = "sh.000300") -> dict:
    state = replay(conn, eval_date)
    picks = []
    for p in conn.execute("SELECT * FROM picks WHERE run_date=? ORDER BY id",
                          (target_date,)):
        outcomes = [dict(o) for o in conn.execute(
            "SELECT checkpoint,eval_date,ret_pct,industry_ret_pct,index_ret_pct,"
            "excess_vs_index FROM pick_outcomes WHERE pick_id=? ORDER BY checkpoint",
            (p["id"],))]
        d = dict(p)
        d["outcomes"] = outcomes
        d["account_view"] = _account_view(
            conn, p["id"], state, _latest_price(conn, p["code"], eval_date))
        picks.append(d)

    holdings = []
    for code, pos in state["positions"].items():
        px = _latest_price(conn, code, eval_date)
        name = conn.execute("SELECT name FROM stocks WHERE code=?", (code,)).fetchone()
        mv = pos["shares"] * (px if px is not None else pos["avg_cost"])
        holdings.append({
            "code": code, "name": name["name"] if name else "",
            "shares": pos["shares"], "avg_cost": round(pos["avg_cost"], 3),
            "latest_price": px, "market_value": round(mv, 2),
            "unrealized_pnl": round(mv - pos["cost_amount"], 2),
        })
    idx0 = conn.execute("SELECT close FROM index_bars WHERE code=? AND date=?",
                        (index_code, target_date)).fetchone()
    idx1 = conn.execute("SELECT close FROM index_bars WHERE code=? AND date=?",
                        (index_code, eval_date)).fetchone()
    index_ret = None
    if idx0 and idx1 and idx0["close"]:
        index_ret = round((idx1["close"] / idx0["close"] - 1) * 100, 4)
    trades = [dict(t) for t in conn.execute(
        "SELECT code,side,trade_date,price,shares FROM trades "
        "WHERE trade_date>? AND trade_date<=? ORDER BY trade_date",
        (target_date, eval_date))]
    position_decisions = []
    for d in conn.execute(
            "SELECT * FROM position_decisions WHERE decision_date=? ORDER BY id",
            (target_date,)):
        outcomes = [dict(o) for o in conn.execute(
            "SELECT checkpoint,eval_date,ret_pct,index_ret_pct "
            "FROM position_decision_outcomes WHERE decision_id=? ORDER BY checkpoint",
            (d["id"],))]
        dd = dict(d)
        dd["outcomes"] = outcomes
        position_decisions.append(dd)
    return {
        "target_date": target_date, "eval_date": eval_date,
        "picks": picks, "holdings": holdings, "trades": trades,
        "position_decisions": position_decisions,
        "account": {"cash": round(state["cash"], 2),
                    "realized_pnl": round(state["realized_pnl"], 2),
                    "initial_capital": state["initial_capital"]},
        "index_code": index_code, "index_ret_pct": index_ret,
        "ledger_exact": state["exact"],
    }


def _normalize_review(raw: dict) -> dict:
    def _list(key):
        v = raw.get(key, [])
        return v if isinstance(v, list) else []
    advice = []
    for a in _list("position_advice"):
        if isinstance(a, dict) and a.get("action") in ("hold", "reduce", "sell") and a.get("code"):
            advice.append(a)
    return {
        "summary": str(raw.get("summary", "")),
        "correct_judgments": _list("correct_judgments"),
        "mistakes": [m for m in _list("mistakes") if isinstance(m, dict)],
        "uncertain": _list("uncertain"),
        "improvements": [m for m in _list("improvements") if isinstance(m, dict)],
        "position_advice": advice,
        "next_review": (raw.get("next_review")
                        if isinstance(raw.get("next_review"), dict) else None),
        "next_reviews": (raw.get("next_reviews")
                         if isinstance(raw.get("next_reviews"), list) else None),
    }


def _validate_advice(report: dict, quant: dict) -> None:
    held = [h["code"] for h in quant["holdings"]]
    advised = [a["code"] for a in report["position_advice"]]
    if len(advised) != len(held) or set(advised) != set(held):
        raise ValueError("持仓建议必须完整覆盖当时持仓，且不得包含非持仓代码")


def _render_md(quant: dict, report: dict, ai_status: str) -> str:
    lines = [f"# 每日复盘 {quant['eval_date']}（复盘 {quant['target_date']} 决策）", ""]
    lines.append(f"基准 {quant['index_code']} 区间涨跌：{quant['index_ret_pct']}%")
    lines.append(f"账本口径：{'评估日精确重放' if quant['ledger_exact'] else '旧数据当前持仓降级'}")
    lines.append("")
    lines.append("## 昨日推荐表现")
    for p in quant["picks"]:
        oc = ", ".join(
            f"第{o['checkpoint']}日 {o['ret_pct']}%(超额{o['excess_vs_index']})"
            for o in p["outcomes"] if o.get("ret_pct") is not None)
        lines.append(f"- {p['code']} {p['name']} [{p['action']}] 参考价{p['ref_price']}：{oc or '暂无后续数据'}")
        av = p.get("account_view") or {}
        if av.get("bought"):
            c1 = next((o for o in p["outcomes"] if o["checkpoint"] == 1), None)
            close_ret = f"{c1['ret_pct']}%" if c1 and c1.get("ret_pct") is not None else "暂无"
            acc_ret = (f"{av['account_ret_pct']}%" if av.get("account_ret_pct") is not None
                       else "暂无评估日价格")
            sold = (f"，已卖{av['sold_shares']}股，净回款{av['net_sell_proceeds']}"
                    if av["sold_shares"] else "")
            lines.append(f"  - 账户口径：{av['fill_date']} 成交价{av['fill_price']}"
                         f"（含费用单位成本{av['unit_cost']}）买入{av['shares']}股，"
                         f"剩余{av['remaining_shares']}股{sold}，"
                         f"账户收益{acc_ret} vs 收盘价口径{close_ret}")
        elif av.get("attribution") == "no_fill":
            lines.append("  - 账户口径：未成交，仅观察，不产生账户收益")
        elif p["action"] == "buy_candidate":
            lines.append("  - 账户口径：无法精确归因（旧数据未关联推荐订单）")
        else:
            lines.append("  - 账户口径：未买入，仅观察，不产生账户收益")
    lines.append("")
    lines.append("## 当前持仓")
    for h in quant["holdings"]:
        lines.append(f"- {h['code']} {h['name']} {h['shares']}股 成本{h['avg_cost']} "
                     f"现价{h['latest_price']} 浮盈{h['unrealized_pnl']}")
    if not quant["holdings"]:
        lines.append("- 空仓")
    lines.append("")
    if ai_status == "ok":
        lines.append("## AI 复盘")
        lines.append(report.get("summary", ""))
        lines.append("\n### 主要正确判断")
        lines += [f"- {x}" for x in report.get("correct_judgments", [])]
        lines.append("\n### 主要决策失误")
        lines += [f"- [{m.get('type','')}] {m.get('detail','')}" for m in report.get("mistakes", [])]
        lines.append("\n### 尚无法确定")
        lines += [f"- {x}" for x in report.get("uncertain", [])]
        lines.append("\n### 改进建议（仅保存，待验证）")
        lines += [f"- [{m.get('category','')}] {m.get('content','')}" for m in report.get("improvements", [])]
        lines.append("\n### 持仓建议")
        lines += [f"- {a.get('code','')} {a.get('action','')}：{a.get('reason','')}" for a in report.get("position_advice", [])]
    else:
        lines.append("## AI 复盘不可用")
        lines.append("本日 AI 接口失效或输出不完整，仅保留上方量化数据，不产生主观结论与交易订单。")
    return "\n".join(lines) + "\n"


def run_review(conn, client, review_date: str, target_date: str,
               reports_dir: Path, index_code: str = "sh.000300",
               now=None, wakeup_max_pending: int = 5,
               wakeup_min_after_minutes: int = MIN_AFTER_MINUTES,
               wakeup_max_after_days: int = MAX_AFTER_DAYS,
               wakeup_default_minutes: int = DEFAULT_AFTER_MINUTES,
               wakeup_open_time: str = DEFER_OPEN_TIME) -> dict:
    reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    update_outcomes(conn, review_date, index_code)
    update_position_outcomes(conn, review_date, index_code)
    quant = build_quant_summary(conn, target_date, review_date, index_code)
    quant["scheduled_wakeups"] = pending_wakeups(conn)
    quant["max_pending_wakeups"] = wakeup_max_pending

    prev = conn.execute("SELECT ai_status FROM reviews WHERE review_date=?",
                        (review_date,)).fetchone()
    already_ok = prev is not None and prev["ai_status"] == "ok"
    ai_configured = bool(getattr(client, "model", ""))
    ai_status = "ok"
    ai_error = ""
    report: dict = {}
    raw: dict = {}
    if not quant["ledger_exact"] and quant["holdings"]:
        ai_status = "failed"
        ai_error = "旧数据缺少成交账本，无法精确还原评估日持仓"
        log.warning("AI 复盘降级 %s: %s", review_date, ai_error)
    else:
        try:
            raw = client.chat_json(REVIEW_SYSTEM, json.dumps(quant, ensure_ascii=False), retries=1)
            if not isinstance(raw, dict):
                raise ValueError("复盘输出非对象")
            report = _normalize_review(raw)
            _validate_advice(report, quant)
        except (AIError, ValueError) as e:
            ai_status = "failed"
            ai_error = str(e)
            log.warning("AI 复盘失败 %s: %s", review_date, e)

    report_md = _render_md(quant, report, ai_status)
    side_effects_status = "done" if ai_status == "ok" else "not_required"
    next_wakeup_at = None
    next_wakeups_at: list[str] = []
    next_wakeup_ids: list[int] = []
    wakeup_fallback = None
    wakeup_reason = ""
    wakeup_rejected: list[str] = []
    with transaction(conn):
        # 已成功的复盘不因后续失败重跑而覆盖；失败尝试仍写入 provenance。
        if not (already_ok and ai_status != "ok"):
            conn.execute(
                "INSERT INTO reviews(review_date,target_date,ai_status,quant_json,report_md,ai_raw,created_at) "
                "VALUES (?,?,?,?,?,?,datetime('now')) "
                "ON CONFLICT(review_date) DO UPDATE SET target_date=excluded.target_date, "
                "ai_status=excluded.ai_status, quant_json=excluded.quant_json, "
                "report_md=excluded.report_md, ai_raw=excluded.ai_raw",
                (review_date, target_date, ai_status, json.dumps(quant, ensure_ascii=False),
                 report_md, json.dumps(raw, ensure_ascii=False)))
        record_review_attempt(conn, {
            "review_date": review_date,
            "target_date": target_date,
            "input": quant,
            "raw_output": raw,
            "status": ai_status,
            "error": ai_error,
            "side_effects_status": side_effects_status,
            "model": getattr(client, "model", ""),
            "ai_temperature": getattr(client, "temperature", None),
            "prompt_version": REVIEW_PROMPT_VERSION,
            "schema_version": SCHEMA_VERSION,
        }, commit=False)

        if ai_status == "ok" and not already_ok:
            for m in report.get("improvements", []):
                conn.execute(
                    "INSERT INTO suggestions(review_date,category,content,status,created_at) "
                    "VALUES (?,?,?,'proposed',datetime('now'))",
                    (review_date, m.get("category", ""), m.get("content", "")))
            positions = {h["code"]: h for h in quant["holdings"]}
            for a in report.get("position_advice", []):
                code = a["code"]
                if code not in positions:
                    continue
                name_row = conn.execute("SELECT name FROM stocks WHERE code=?", (code,)).fetchone()
                name = name_row["name"] if name_row else ""
                ref_price = _latest_price(conn, code, review_date)
                conn.execute(
                    "INSERT INTO position_decisions(decision_date,code,name,action,reason,"
                    "ref_price,created_at) VALUES (?,?,?,?,?,?,datetime('now')) "
                    "ON CONFLICT(decision_date,code) DO UPDATE SET action=excluded.action, "
                    "reason=excluded.reason, ref_price=excluded.ref_price",
                    (review_date, code, name, a["action"], a.get("reason", ""), ref_price))
                plan = plan_sell(code, name, a["action"], positions[code]["shares"],
                                 a.get("reason", ""))
                if plan:
                    create_order(conn, review_date, code, plan["name"], "sell", 0.0,
                                 plan["planned_shares"], ref_price or 0.0,
                                 plan["reason"], commit=False)

        # 仅当 AI 真实配置且复盘输出通过校验、首次成功时才创建下次唤醒。
        if ai_status == "ok" and not already_ok and ai_configured:
            has_existing = bool(quant["scheduled_wakeups"])
            scheduled_times, wakeup_fallback, wakeup_rejected = parse_next_reviews(
                report, now if now is not None else beijing_now(),
                min_after_minutes=wakeup_min_after_minutes,
                max_after_days=wakeup_max_after_days,
                default_minutes=wakeup_default_minutes,
                fallback_allowed=not has_existing)
            next_wakeup_ids, next_wakeups_at, schedule_rejected = schedule_wakeups(
                conn, scheduled_times, "daily_review",
                "AI 复盘成功，安排下次唤醒",
                max_pending=wakeup_max_pending, fallback=wakeup_fallback,
                open_time=wakeup_open_time)
            wakeup_rejected.extend(schedule_rejected)
            next_wakeup_at = next_wakeups_at[0] if next_wakeups_at else None
            wakeup_fallback = wakeup_fallback and bool(next_wakeup_ids)
            if wakeup_fallback:
                wakeup_reason = (
                    f"复盘未给出有效下次时间，{wakeup_default_minutes} 分钟兜底")
            elif next_wakeups_at:
                wakeup_reason = f"AI 复盘成功，安排 {len(next_wakeups_at)} 个下次唤醒"
            else:
                wakeup_reason = "；".join(wakeup_rejected)

    if already_ok and ai_status != "ok":
        kept = conn.execute(
            "SELECT report_md FROM reviews WHERE review_date=?",
            (review_date,)).fetchone()
        if kept is not None and kept["report_md"]:
            report_md = kept["report_md"]

    try:
        (reports_dir / f"{review_date}.md").write_text(report_md, encoding="utf-8")
    except OSError as e:
        log.warning("复盘数据库已提交，但 Markdown 文件写入失败 %s: %s", review_date, e)
    return {"ai_status": ai_status, "review_date": review_date,
            "target_date": target_date, "report_md": report_md,
            "next_wakeup_at": next_wakeup_at,
            "next_wakeups_at": next_wakeups_at,
            "next_wakeup_ids": next_wakeup_ids,
            "next_wakeup_rejected": wakeup_rejected,
            "wakeup_fallback": wakeup_fallback,
            "next_wakeup_reason": wakeup_reason}
