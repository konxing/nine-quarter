"""AI 自主唤醒：解析下次时点、校验动作、按真实行情执行模拟交易并写入不可变复盘。

设计约束：
- AI 调用与实时行情抓取全部在数据库事务之外完成，事务只做短写。
- 每个唤醒通过 ``ai-wakeup:<id>`` 跨进程数据库租约保证只执行一次；
  唤醒状态与租约所有权在最终事务前再次校验。
- 喂给 AI 的只有真实账户/持仓/成交/候选数据与真实实时行情；拿不到行情就标记
  不可用，绝不伪造价格。实时行情没有原生日志时间，抓取成功后立即记录
  Asia/Shanghai 的 aware 时间。
- 执行行情在决策之后重新抓取，并以同一快照的最新价作为成交价（日开盘价仅作
  provenance 保留），统一盖章为最后一次抓取完成后的同一 aware 时间戳，从而满足
  broker 的同日 ``trade_at > decision_at`` 守卫，且涨跌停检查与成交价同源。
- 一次唤醒的订单创建、撮合成交、审计记录与下次唤醒写入属于同一个 SQLite
  事务；任何失败整体回滚，随后在独立事务中写入 failed run 与新的 retry 唤醒。
- 失败唤醒标记为终态 ``failed``，绝不以同一唤醒 ID 重试；重试使用新唤醒
  （source=``retry``）。AI 未配置时不生成重试链。
- ``input_json`` 精确等于喂给 AI 的文本；决策时点/兜底标记/被拒动作等审计信息
  单独写入输出侧的 ``audit`` 对象，不在 AI 调用后改写 payload。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import sqlite3
import uuid
from zoneinfo import ZoneInfo

from ..config import Settings
from ..data_sources.akshare_source import fetch_realtime, fetch_realtime_bulk
from ..data_sources.calendar import is_trading_day, next_trading_day
from ..data_sources.sina_source import fetch_realtime_batch, reported_quote_at
from ..data_sources.tencent_source import fetch_realtime_batch as fetch_tencent_batch
from ..db import transaction
from ..migrations import SCHEMA_VERSION
from ..runtime.jobs import (
    JobHeartbeat,
    LeaseLostError,
    acquire_job,
    database_path,
    ensure_job_owner,
    finish_job,
)
from ..runtime.provenance import canonical_json
from ..simulation.account import (
    eligible_shares,
    get_account,
    get_positions,
    mark_to_market,
)
from ..simulation.broker import create_order, process_pending_orders
from ..simulation.planning import plan_buy, plan_sell
from ..simulation.rules import board_buy_block_reason, is_chinext, is_star
from .client import AIClient, AIError
from .history import build_history
from .intraday import INTRADAY_PERIODS, build_intraday
from .prompts import WAKEUP_PROMPT_VERSION, WAKEUP_SYSTEM
from .research import (
    ALL_PERIODS,
    MAX_REQUESTS_PER_ROUND,
    MAX_ROUNDS,
    chat_with_research,
)

log = logging.getLogger("nine-quarter.wakeup")

SHANGHAI = ZoneInfo("Asia/Shanghai")
MIN_AFTER_MINUTES = 15
MAX_AFTER_DAYS = 7
DEFAULT_AFTER_MINUTES = 60
MAX_NEXT_REVIEWS = 5
DEFER_OPEN_TIME = "09:35"
_ACTIONS = {"buy", "sell", "reduce", "hold", "cancel"}


class _AbortRun(RuntimeError):
    """最终事务中发现重复/丢失租约，放弃写入（不产生第二条记录）。"""


# ---------------------------------------------------------------- time helpers

def beijing_now() -> dt.datetime:
    return dt.datetime.now(SHANGHAI)


def _now() -> dt.datetime:
    """可被测试替换的当前北京时间（aware）。"""
    return beijing_now()


def _to_shanghai(value: dt.datetime | str) -> dt.datetime:
    """aware 时间统一到上海；naive 时间按北京时间解释。"""
    if isinstance(value, str):
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    elif isinstance(value, dt.datetime):
        parsed = value
    else:
        raise ValueError("非法时间类型")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=SHANGHAI)
    return parsed.astimezone(SHANGHAI)


def _parse_time(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _to_shanghai(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _iso(value: dt.datetime) -> str:
    # 保留微秒：同日成交守卫必须能区分“决策后”的毫秒级执行行情。
    return _to_shanghai(value).isoformat()


def _defer_seconds() -> int:
    hour, minute = DEFER_OPEN_TIME.split(":")
    return int(hour) * 3600 + int(minute) * 60


# ---------------------------------------------------------------- schedule parsing

def _parse_review_spec(spec, now: dt.datetime, *,
                       min_after_minutes: int = MIN_AFTER_MINUTES,
                       max_after_days: int = MAX_AFTER_DAYS
                       ) -> dt.datetime | None:
    if not isinstance(spec, dict):
        return None
    now = _to_shanghai(now)
    target: dt.datetime | None = None
    explicit = spec.get("next_review_at")
    if explicit not in (None, ""):
        # 必须包含具体时刻；仅日期（YYYY-MM-DD）不算合法未来时点。
        if isinstance(explicit, str) and "T" not in explicit and " " not in explicit:
            target = None
        else:
            target = _parse_time(explicit)
    elif spec.get("after_minutes") is not None:
        minutes = spec.get("after_minutes")
        if (isinstance(minutes, (int, float)) and not isinstance(minutes, bool)
                and math.isfinite(float(minutes))):
            try:
                target = now + dt.timedelta(minutes=float(minutes))
            except (OverflowError, ValueError):
                return None
    if target is None:
        return None
    target = target.astimezone(SHANGHAI)
    lower = now + dt.timedelta(minutes=min_after_minutes)
    upper = now + dt.timedelta(days=max_after_days)
    if target < lower or target > upper:
        return None
    return target


def parse_next_reviews(raw: dict, now: dt.datetime, *,
                       min_after_minutes: int = MIN_AFTER_MINUTES,
                       max_after_days: int = MAX_AFTER_DAYS,
                       default_minutes: int = DEFAULT_AFTER_MINUTES,
                       max_reviews: int = MAX_NEXT_REVIEWS,
                       fallback_allowed: bool = True
                       ) -> tuple[list[dt.datetime], bool, list[str]]:
    """解析 0~5 个下次时点；兼容单个 next_review。

    返回 ``(scheduled_times, fallback, rejected)``。显式空数组表示不新增；
    缺失或全部无效时，仅在 ``fallback_allowed`` 为真时使用 60 分钟兜底。
    已有待执行排表时传 False，避免每次唤醒都机械追加一条兜底。
    """
    now = _to_shanghai(now)
    fallback_at = now + dt.timedelta(minutes=default_minutes)

    def no_new(rejected: list[str]) -> tuple[list[dt.datetime], bool, list[str]]:
        reason = "已有待执行唤醒，不再追加兜底"
        return [], False, rejected + [reason]

    if not isinstance(raw, dict):
        if not fallback_allowed:
            return no_new([])
        return [fallback_at], True, ["未提供下次唤醒时间"]
    if isinstance(raw.get("next_reviews"), list):
        specs = raw["next_reviews"]
        label = "next_reviews"
        if not specs:
            return [], False, ["next_reviews 为空：不新增"]
    elif isinstance(raw.get("next_review"), dict):
        specs = [raw["next_review"]]
        label = "next_review"
    else:
        if not fallback_allowed:
            return no_new([])
        return [fallback_at], True, ["未提供下次唤醒时间"]

    valid: list[dt.datetime] = []
    rejected: list[str] = []
    seen: set[str] = set()
    for index, spec in enumerate(specs, 1):
        if len(valid) >= max_reviews:
            rejected.append(f"{label} 第 {index} 项：超过 {max_reviews} 个上限")
            continue
        target = _parse_review_spec(
            spec, now, min_after_minutes=min_after_minutes,
            max_after_days=max_after_days)
        if target is None:
            rejected.append(f"{label} 第 {index} 项：时间非法或超出范围")
            continue
        key = target.replace(second=0, microsecond=0).isoformat()
        if key in seen:
            rejected.append(f"{label} 第 {index} 项：重复时间")
            continue
        seen.add(key)
        valid.append(target)
    if not valid:
        if fallback_allowed:
            return [fallback_at], True, rejected or [f"{label} 无有效时间"]
        return no_new(rejected)
    valid.sort()
    return valid, False, rejected


def parse_next_review(raw: dict, now: dt.datetime, *,
                      min_after_minutes: int = MIN_AFTER_MINUTES,
                      max_after_days: int = MAX_AFTER_DAYS,
                      default_minutes: int = DEFAULT_AFTER_MINUTES
                      ) -> tuple[dt.datetime, bool]:
    """单时点兼容入口；返回第一个时点与是否兜底。"""
    times, fallback, _ = parse_next_reviews(
        raw, now, min_after_minutes=min_after_minutes,
        max_after_days=max_after_days, default_minutes=default_minutes)
    return times[0], fallback


def _defer_to_next_open(conn: sqlite3.Connection, when: dt.datetime,
                        open_time: str = DEFER_OPEN_TIME) -> dt.datetime:
    """非交易日目标顺延到下一交易日 09:35；日历未覆盖时不擅自猜测。"""
    day = when.date().isoformat()
    try:
        trading = is_trading_day(conn, day)
    except ValueError:
        return when
    if trading:
        return when
    following = next_trading_day(conn, day)
    if not following:
        return when
    hour, minute = open_time.split(":")
    return dt.datetime.combine(
        dt.date.fromisoformat(following), dt.time(int(hour), int(minute)),
        tzinfo=SHANGHAI)


def schedule_wakeup(conn: sqlite3.Connection, scheduled_at: dt.datetime | str,
                    source: str = "", reason: str = "",
                    commit: bool = True,
                    open_time: str = DEFER_OPEN_TIME) -> int:
    """插入一条 pending 唤醒；非交易日自动顺延到下一交易日 09:35。"""
    when = _defer_to_next_open(conn, _to_shanghai(scheduled_at), open_time)
    cur = conn.execute(
        "INSERT INTO ai_wakeups(scheduled_at,status,source,reason,last_error,"
        "created_at,completed_at) VALUES (?,'pending',?,?,'',datetime('now'),'')",
        (_iso(when), str(source or ""), str(reason or "")))
    if commit:
        conn.commit()
    return int(cur.lastrowid)


def pending_wakeups(conn: sqlite3.Connection, exclude_id: int | None = None,
                    limit: int = 50) -> list[dict]:
    """已有待执行排表（送给 AI 的上下文；当前正在执行的唤醒排除）。"""
    rows = conn.execute(
        "SELECT id,scheduled_at,source,reason FROM ai_wakeups "
        "WHERE status='pending' ORDER BY scheduled_at, id").fetchall()
    out = [dict(r) for r in rows
           if exclude_id is None or r["id"] != exclude_id]
    out.sort(key=lambda item: _parse_time(item["scheduled_at"])
             or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    return out[:max(0, int(limit))]


def _minute_key(value) -> str:
    try:
        parsed = _to_shanghai(value)
    except (TypeError, ValueError, OverflowError):
        return str(value)
    return parsed.replace(second=0, microsecond=0).isoformat()


def schedule_wakeups(conn: sqlite3.Connection, times: list[dt.datetime],
                     source: str, reason_prefix: str, *,
                     max_pending: int, fallback: bool = False,
                     open_time: str = DEFER_OPEN_TIME
                     ) -> tuple[list[int], list[str], list[str]]:
    """统一新增排程：对已有 pending 去重，并限制全局待执行总数。

    返回 ``(ids, scheduled_isos, rejected)``。``reason_prefix`` 用于普通排程；
    fallback=True 时使用固定的 60 分钟兜底原因。
    """
    existing = pending_wakeups(conn, limit=1000)
    if fallback and existing:
        return [], [], ["已有待执行唤醒，不再追加兜底"]
    existing_keys = {_minute_key(item["scheduled_at"]) for item in existing}
    remaining = max(0, int(max_pending) - len(existing))
    ids: list[int] = []
    isos: list[str] = []
    rejected: list[str] = []
    for index, scheduled_at in enumerate(times, 1):
        planned = _defer_to_next_open(conn, scheduled_at, open_time)
        key = _minute_key(planned)
        if key in existing_keys:
            rejected.append(f"第 {index} 项：与已有待执行唤醒时间重复")
            continue
        if remaining <= 0:
            rejected.append(
                f"第 {index} 项：已有 {len(existing)} 个待执行唤醒，"
                f"达到上限 {max_pending}，不再新增")
            continue
        reason = ("唤醒未给出有效下次时间，60 分钟兜底" if fallback else
                  reason_prefix)
        if len(times) > 1:
            reason = f"{reason} {index}/{len(times)}"
        wake_id = schedule_wakeup(conn, planned, source, reason, commit=False,
                                  open_time=open_time)
        actual = conn.execute(
            "SELECT scheduled_at FROM ai_wakeups WHERE id=?",
            (wake_id,)).fetchone()["scheduled_at"]
        ids.append(wake_id)
        isos.append(actual)
        existing_keys.add(key)
        remaining -= 1
    return ids, isos, rejected


def _lease_active(conn: sqlite3.Connection, wakeup_id: int,
                  now: dt.datetime) -> bool:
    row = conn.execute(
        "SELECT status,lease_until FROM job_runs WHERE job_name=? "
        "ORDER BY started_at DESC, id DESC LIMIT 1",
        (f"ai-wakeup:{wakeup_id}",)).fetchone()
    if row is None or row["status"] != "running":
        return False
    expires = _parse_time(row["lease_until"])
    return expires is not None and expires > now


def due_wakeups(conn: sqlite3.Connection, now: dt.datetime,
                limit: int = 10) -> list[sqlite3.Row]:
    """到期 pending + 租约已过期的 running 唤醒；按计划时间升序。"""
    now = _to_shanghai(now)
    due: list[tuple[dt.datetime, int, sqlite3.Row]] = []
    for row in conn.execute(
            "SELECT * FROM ai_wakeups WHERE status='pending' ORDER BY id"):
        scheduled = _parse_time(row["scheduled_at"])
        if scheduled is not None and scheduled <= now:
            due.append((scheduled, row["id"], row))
    for row in conn.execute(
            "SELECT * FROM ai_wakeups WHERE status='running' ORDER BY id"):
        if _lease_active(conn, row["id"], now):
            continue
        scheduled = _parse_time(row["scheduled_at"])
        if scheduled is None:
            scheduled = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
        due.append((scheduled, row["id"], row))
    due.sort(key=lambda item: (item[0], item[1]))
    limit = int(limit)
    if limit <= 0:
        return []
    return [item[2] for item in due[:limit]]


# ---------------------------------------------------------------- action validation

def _action_direction(action: str) -> str:
    return "sell" if action in ("sell", "reduce") else action


def _normalize_actions_detailed(
        raw: dict, candidate_codes, held_codes,
        pending_orders: dict | None = None) -> tuple[list[dict], list[str]]:
    candidates = set(candidate_codes or ())
    held = set(held_codes or ())
    pending = pending_orders or {}
    if not isinstance(raw, dict) or not isinstance(raw.get("actions"), list):
        return [], []
    valid: list[dict] = []
    rejected: list[str] = []
    seen: set[tuple[str, str]] = set()

    def reject(code, action, reason):
        rejected.append(f"{code or '?'} {action or '?'}：{reason}")

    for item in raw["actions"]:
        if not isinstance(item, dict):
            reject("", "", "动作格式非法")
            continue
        code = item.get("code")
        action = item.get("action")
        if not isinstance(code, str) or not code:
            reject("", action, "缺少代码")
            continue
        if action not in _ACTIONS:
            reject(code, action, "非法动作")
            continue
        side = None
        if action == "cancel":
            side = item.get("side")
            if side not in ("buy", "sell"):
                reject(code, action, "撤单缺少买卖方向")
                continue
            if (code, side) not in pending:
                reject(code, action, "没有对应的待成交委托")
                continue
            direction = f"cancel:{side}"
        else:
            if action == "buy" and code not in candidates:
                reject(code, action, "买入代码不在候选白名单")
                continue
            if action in ("sell", "reduce") and code not in held:
                reject(code, action, "卖出/减仓代码不在持仓白名单")
                continue
            if action == "hold" and code not in (candidates | held):
                reject(code, action, "持有代码不在候选或持仓白名单")
                continue
            direction = _action_direction(action)
        if (code, direction) in seen:
            reject(code, action, "同一代码同一方向重复")
            continue
        weight = 0.0
        if action == "buy":
            raw_weight = item.get("weight")
            if (not isinstance(raw_weight, (int, float))
                    or isinstance(raw_weight, bool)
                    or not math.isfinite(float(raw_weight))
                    or float(raw_weight) <= 0 or float(raw_weight) > 1):
                reject(code, action, "权重非法")
                continue
            weight = round(float(raw_weight), 4)
            if item.get("limit_price") is None:
                reject(code, action, "买入缺少限价")
                continue
        limit_price = None
        if action in ("buy", "sell", "reduce") and item.get("limit_price") is not None:
            raw_limit = item.get("limit_price")
            if isinstance(raw_limit, bool):
                reject(code, action, "限价非法")
                continue
            try:
                limit_price = float(raw_limit)
            except (TypeError, ValueError):
                reject(code, action, "限价非法")
                continue
            if not math.isfinite(limit_price) or limit_price <= 0:
                reject(code, action, "限价非法")
                continue
            limit_price = round(limit_price, 3)
        seen.add((code, direction))
        normalized = {
            "code": code, "action": action, "weight": weight,
            "reason": str(item.get("reason", "")), "limit_price": limit_price,
            "held": code in held,
        }
        if side is not None:
            normalized["side"] = side
            normalized["order_id"] = pending.get((code, side), {}).get("id")
        valid.append(normalized)
    return valid, rejected


def normalize_actions(raw, candidate_codes, held_codes,
                      pending_orders: dict | None = None) -> list[dict]:
    """只保留代码白名单内、动作合法、权重合法且同向去重的动作。"""
    return _normalize_actions_detailed(
        raw, candidate_codes, held_codes, pending_orders)[0]


def normalize_data_priority(raw, candidate_codes, held_codes
                            ) -> tuple[list[str], list[str]]:
    """把 AI 的 data_priority 限制在候选+持仓白名单内，返回 (有效代码, 拒绝说明)。

    缺失/空对象视为没有偏好；未知代码、非字符串、重复项一律拒绝或去重，
    绝不把编造代码交给行情更新。只影响更新顺序，不改变任何校验门槛。
    """
    whitelist = set(candidate_codes or ()) | set(held_codes or ())
    if not isinstance(raw, dict):
        return [], []
    spec = raw.get("data_priority")
    if spec is None and isinstance(raw.get("codes"), list):
        spec = raw  # 容忍直接给出 {"codes": [...]} 的形态
    if spec is None:
        return [], []
    if not isinstance(spec, dict):
        return [], ["data_priority：格式非法"]
    codes = spec.get("codes")
    if not isinstance(codes, list):
        return [], ["data_priority.codes：缺少代码数组"]
    valid: list[str] = []
    rejected: list[str] = []
    seen: set[str] = set()
    for item in codes:
        if not isinstance(item, str) or not item.strip():
            rejected.append("data_priority：代码格式非法")
            continue
        code = item.strip()
        if code not in whitelist:
            rejected.append(f"{code}：不在候选/持仓白名单")
            continue
        if code in seen:
            rejected.append(f"{code}：重复优先代码")
            continue
        seen.add(code)
        valid.append(code)
    return valid, rejected


# ---------------------------------------------------------------- data loading

def make_client(cfg: Settings) -> AIClient | None:
    if not (cfg.ai_base_url and cfg.ai_api_key and cfg.ai_model):
        return None
    return AIClient(cfg.ai_base_url, cfg.ai_api_key, cfg.ai_model,
                    temperature=cfg.ai_temperature, timeout=cfg.ai_timeout,
                    max_tokens=cfg.ai_max_tokens, proxy=cfg.ai_proxy or None)


def _num(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _normalize_quote(raw) -> dict | None:
    """结构化真实盘口；latest/high/low/preclose 缺一即不可用，绝不补齐价格。

    ``open`` 只用于展示/溯源：缺失时保留 None，不用最新价冒充开盘价。
    """
    if not isinstance(raw, dict):
        return None
    latest = _num(raw.get("latest"))
    preclose = _num(raw.get("preclose"))
    high = _num(raw.get("high"))
    low = _num(raw.get("low"))
    if (latest is None or preclose is None or high is None or low is None
            or latest <= 0 or preclose <= 0 or high <= 0 or low <= 0):
        return None
    open_ = _num(raw.get("open"))
    normalized = {
        "latest": latest, "open": open_ if open_ is not None and open_ > 0 else None,
        "preclose": preclose, "high": high, "low": low,
    }
    for key in ("volume", "amount"):
        value = _num(raw.get(key))
        if value is not None:
            normalized[key] = value
    for key in ("quote_date", "quote_time"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            normalized[key] = value.strip()
    for key in ("bids", "asks"):
        levels = raw.get(key)
        if not isinstance(levels, list):
            continue
        clean = []
        for level in levels[:5]:
            if not isinstance(level, dict):
                continue
            price = _num(level.get("price"))
            volume = _num(level.get("volume"))
            if price is None or price <= 0:
                continue
            clean.append({"price": round(price, 3), "volume": volume})
        if clean:
            normalized[key] = clean
    return normalized


def _load_candidates(conn, today: str | None = None) -> list[dict]:
    if today:
        row = conn.execute(
            "SELECT candidates FROM screen_runs WHERE run_date<=? "
            "ORDER BY run_date DESC LIMIT 1", (today,)).fetchone()
    else:
        row = conn.execute(
            "SELECT candidates FROM screen_runs ORDER BY run_date DESC LIMIT 1").fetchone()
    if row is None:
        return []
    try:
        parsed = json.loads(row["candidates"])
    except (TypeError, ValueError):
        return []
    return [c for c in parsed if isinstance(c, dict) and c.get("code")]


def _stock_name(conn, code: str) -> str:
    row = conn.execute("SELECT name FROM stocks WHERE code=?", (code,)).fetchone()
    return row["name"] if row else ""


def _is_st(conn, code: str, today: str) -> bool:
    row = conn.execute(
        "SELECT is_st FROM daily_bars WHERE code=? AND date<=? "
        "ORDER BY date DESC LIMIT 1", (code, today)).fetchone()
    return bool(row["is_st"]) if row else False


def _positions_view(conn, today: str) -> list[dict]:
    out = []
    for code, pos in get_positions(conn).items():
        out.append({
            "code": code, "name": _stock_name(conn, code),
            "shares": int(pos["shares"]), "avg_cost": round(pos["avg_cost"], 4),
            "cost_amount": round(pos["cost_amount"], 2),
            "sellable_shares": int(eligible_shares(conn, code, today)),
        })
    return out


def _recent_trades(conn, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        "SELECT code,side,trade_date,trade_at,price,shares,amount,price_source "
        "FROM trades ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in reversed(rows)]


def _recent_orders(conn, limit: int = 10) -> list[dict]:
    rows = conn.execute(
        "SELECT id,decision_date,decision_at,code,side,status,target_weight,"
        "planned_shares,ref_price,limit_price,filled_price,reason,updated_at "
        "FROM orders ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in reversed(rows)]


def _pending_orders_map(conn) -> dict[tuple[str, str], dict]:
    rows = conn.execute(
        "SELECT id,code,side,limit_price,planned_shares,reason FROM orders "
        "WHERE status='pending'").fetchall()
    return {(r["code"], r["side"]): dict(r) for r in rows}


def _capture_quotes(codes: list[str]) -> dict[str, dict]:
    """新浪 -> 腾讯 -> 东方财富，分批兜底，不重复抓取已经成功的代码。

    新浪/腾讯返回的报价时间与当前上海日期不符时视为过期，继续换源。
    东方财富单股/全市场行情没有可信时间戳：保留分析功能但显式标记，
    不能让资产刷新或同日成交把 HTTP 请求时间伪装成实际行情时间。
    """
    wanted = sorted(set(codes))
    if not wanted:
        return {}
    quotes: dict[str, dict] = {}
    today = _now().date().isoformat()
    try:
        batch = fetch_realtime_batch(wanted)
    except Exception as exc:
        log.warning("新浪批量行情异常，转腾讯兜底：%s", exc)
        batch = {}

    missing: list[str] = []
    for code in wanted:
        normalized = _normalize_quote(batch.get(code))
        if normalized is None:
            quotes[code] = {"available": False}
            missing.append(code)
            continue
        entry = dict(normalized, captured_at=_iso(_now()), source="sina_realtime")
        if entry.get("quote_date") and entry["quote_date"] != today:
            entry["stale"] = True
            quotes[code] = entry
            missing.append(code)
        else:
            if reported_quote_at(entry) is None:
                entry["timestamp_unverified"] = True
            quotes[code] = entry
    if not missing:
        return quotes

    try:
        tencent = fetch_tencent_batch(missing)
    except Exception as exc:
        log.warning("腾讯批量行情异常，转东方财富兜底：%s", exc)
        tencent = {}
    pending: list[str] = []
    for code in missing:
        normalized = _normalize_quote(tencent.get(code))
        if normalized is None or normalized.get("quote_date") != today \
                or reported_quote_at(normalized) is None:
            pending.append(code)
            continue
        quotes[code] = dict(normalized, captured_at=_iso(_now()),
                            source="tencent_realtime")
    # 不能用“不带源时间戳”的东方财富快照去覆盖明确属于前一日的
    # 新浪报价；否则旧数据会在 AI 审计里伪装成当前行情。
    pending = [code for code in pending if not quotes.get(code, {}).get("stale")]
    if not pending:
        return quotes

    # 一次全市场批量快照，避免每只股票都请求 push2。
    try:
        bulk = fetch_realtime_bulk(pending)
    except Exception as exc:
        log.warning("东方财富批量行情异常：%s", exc)
        bulk = {}
    still_missing: list[str] = []
    for code in pending:
        normalized = _normalize_quote(bulk.get(code))
        if normalized is None:
            still_missing.append(code)
            continue
        quotes[code] = dict(normalized, captured_at=_iso(_now()),
                            source="akshare_bulk_snapshot",
                            timestamp_unverified=True)
    # 最后才逐只请求，限额保护：只尝试至多 10 只；其余保持 unavailable/stale。
    for code in still_missing[:10]:
        raw = fetch_realtime(code)
        normalized = _normalize_quote(raw)
        if normalized is None:
            continue
        quotes[code] = dict(normalized, captured_at=_iso(_now()),
                            source="akshare_realtime",
                            timestamp_unverified=True)
    return quotes


def capture_quotes(codes: list[str]) -> dict[str, dict]:
    """供订单轮询复用的批量实时行情抓取（新浪优先、东财兜底）。"""
    return _capture_quotes(codes)


def _estimate_equity(conn, prices: dict[str, float]) -> float:
    cash = get_account(conn)["cash"]
    total = cash
    for code, pos in get_positions(conn).items():
        price = prices.get(code)
        if price is None:
            row = conn.execute(
                "SELECT close FROM daily_bars WHERE code=? AND close IS NOT NULL "
                "ORDER BY date DESC LIMIT 1", (code,)).fetchone()
            price = float(row["close"]) if row is not None else pos["avg_cost"]
        total += pos["shares"] * price
    return total


def _latest_total_assets(conn, as_of: str) -> float:
    row = conn.execute(
        "SELECT total_assets FROM account_daily WHERE date<=? "
        "ORDER BY date DESC LIMIT 1", (as_of,)).fetchone()
    if row is not None and row["total_assets"] is not None:
        return float(row["total_assets"])
    return _estimate_equity(conn, {})


def _research_data(conn, code: str, period: str, limit: int,
                  as_of: str) -> dict:
    """唤醒取数：分时/逐笔走实时源，日/周/月仍走本地历史库。"""
    if period in INTRADAY_PERIODS:
        return build_intraday(code, period, limit)
    return build_history(conn, code, period, limit, as_of=as_of)


def _build_input(conn, cfg: Settings, wakeup_id: int, client,
                 today: str) -> tuple[dict, list[str], dict[str, dict]]:
    candidates = _load_candidates(conn, today)
    # 资产不足时，旧 screen_runs 中残留的创业板/科创板候选也不能送到 AI 眼前。
    assets = _latest_total_assets(conn, today)
    if assets < cfg.chinext_min_assets:
        candidates = [c for c in candidates if not is_chinext(c["code"])]
    if assets < cfg.star_min_assets:
        candidates = [c for c in candidates if not is_star(c["code"])]
    candidate_codes = [c["code"] for c in candidates]
    positions = _positions_view(conn, today)
    held_codes = [p["code"] for p in positions]
    pending_orders = [dict(r) for r in conn.execute(
        "SELECT id,decision_date,code,name,side,limit_price,planned_shares,reason "
        "FROM orders WHERE status='pending' ORDER BY id")]
    pending_codes = sorted({row["code"] for row in pending_orders})
    # 待成交委托即使不在候选/持仓中，AI 撤销前也需要它的现价。
    quote_codes = sorted(set(candidate_codes) | set(held_codes)
                         | set(pending_codes))
    quotes = _capture_quotes(quote_codes)

    price_map: dict[str, float] = {}
    for code, entry in quotes.items():
        if entry.get("available") is not False and entry.get("latest"):
            price_map[code] = float(entry["latest"])

    candidate_rows = []
    for cand in candidates:
        ind = cand.get("indicators") or {}
        candidate_rows.append({
            "code": cand["code"], "name": cand.get("name", ""),
            "industry": cand.get("industry", ""),
            "screen_score": cand.get("score"),
            "close": ind.get("close"), "last_date": ind.get("last_date"),
            "ret_5d": ind.get("ret_5d"), "ret_20d": ind.get("ret_20d"),
        })
    cash = get_account(conn)["cash"]
    payload = {
        "as_of": _iso(_now()),
        "account": {
            "cash": round(cash, 2),
            "total_assets_estimate": round(_estimate_equity(conn, price_map), 2),
            "initial_capital": get_account(conn)["initial_capital"],
            "realized_pnl": round(get_account(conn)["realized_pnl"], 2),
            "position_count": len(positions),
            "is_fully_cash": not positions,
        },
        "positions": positions,
        "recent_trades": _recent_trades(conn),
        "recent_orders": _recent_orders(conn),
        "pending_orders": pending_orders,
        "scheduled_wakeups": pending_wakeups(conn, exclude_id=wakeup_id),
        "candidates": candidate_rows,
        "quotes": quotes,
        "allowed_codes": {
            "candidates": candidate_codes,
            "held": held_codes,
            "pending": pending_codes,
        },
        "constraints": {
            "max_position_weight": cfg.max_position_weight,
            "min_after_minutes": cfg.wakeup_min_after_minutes,
            "max_after_days": cfg.wakeup_max_after_days,
            "default_after_minutes": cfg.wakeup_default_minutes,
            "max_next_reviews": MAX_NEXT_REVIEWS,
            "max_pending_wakeups": cfg.wakeup_max_pending,
            "research_max_rounds": MAX_ROUNDS,
            "research_max_requests_per_round": MAX_REQUESTS_PER_ROUND,
            "sell_requires_t1": True,
            "limit_prices_from_ai": True,
            "execution_prices_from_market": True,
            "limit_price_rules": {
                "buy": "latest_price <= limit_price",
                "sell": "latest_price >= limit_price",
                "cancel_requires_side": True,
            },
        },
        "provenance": {
            "wakeup_id": wakeup_id,
            "prompt_version": WAKEUP_PROMPT_VERSION,
            "model": getattr(client, "model", ""),
            "temperature": getattr(client, "temperature", None),
            "schema_version": SCHEMA_VERSION,
            "quote_timestamp": "captured_after_successful_fetch_asia_shanghai",
        },
    }
    return payload, candidate_codes, {p["code"]: p for p in positions}


# ---------------------------------------------------------------- execution quotes

def _bar_from_quote(conn, code: str, quote: dict | None, today: str) -> dict | None:
    """把决策后的实时快照转成执行 bar：成交价 = 快照最新价。

    broker 以 ``bar["open"]`` 成交，因此这里必须放决策后的 ``latest``；当日的
    真实开盘价不参与撮合，仅以 ``snapshot_open`` 保留用于溯源展示。
    """
    normalized = _normalize_quote(quote)
    if normalized is None:
        return None
    quote_date = normalized.get("quote_date")
    if quote_date and quote_date != today:
        # 盘前或源滞后时会返回上一交易日快照，不能当作今日成交价。
        return None
    if normalized["high"] <= normalized["low"]:
        return None
    latest = normalized["latest"]
    return {
        "open": latest, "high": normalized["high"],
        "low": normalized["low"], "close": latest,
        "preclose": normalized["preclose"], "volume": 1,
        "trade_status": 1, "is_st": int(_is_st(conn, code, today)),
        "snapshot_open": normalized["open"],
    }


def _fetch_execution_bars(conn, codes: list[str], decision_at: dt.datetime,
                          today: str) -> tuple[dict[str, dict], str, list[str]]:
    """抓取成交行情并统一盖章；任何不足都记录缺失代码（不伪造）。"""
    missing: list[str] = []
    bars: dict[str, dict] = {}
    try:
        batch = fetch_realtime_batch(codes)
    except Exception as exc:
        log.warning("执行前新浪批量行情异常：%s", exc)
        batch = {}

    # 新浪缺价或数据时点早于 AI 决策时，先尝试独立的腾讯批量接口。
    # 凡用于同日决策后成交的腾讯报价，必须带真实的、晚于决策的时间戳。
    needs_tencent = []
    for code in codes:
        raw = batch.get(code)
        observed_at = reported_quote_at(raw) if isinstance(raw, dict) else None
        if (_bar_from_quote(conn, code, raw, today) is None
                or observed_at is not None and observed_at <= decision_at):
            needs_tencent.append(code)
    try:
        tencent = fetch_tencent_batch(needs_tencent) if needs_tencent else {}
    except Exception as exc:
        log.warning("执行前腾讯批量行情异常：%s", exc)
        tencent = {}

    source_times: dict[str, dt.datetime] = {}
    for code in codes:
        raw = batch.get(code)
        reported_at = reported_quote_at(raw) if isinstance(raw, dict) else None
        bar = _bar_from_quote(conn, code, raw, today)
        if (bar is None or
                (reported_at is not None and reported_at <= decision_at)):
            backup = tencent.get(code)
            backup_at = (reported_quote_at(backup)
                         if isinstance(backup, dict) else None)
            backup_bar = _bar_from_quote(conn, code, backup, today)
            if backup_bar is not None and backup_at is not None \
                    and backup_at > decision_at:
                bar, reported_at = backup_bar, backup_at
            else:
                if reported_at is not None and reported_at <= decision_at:
                    missing.append(code)
                    continue
                quote_date = ((raw or {}).get("quote_date")
                              if isinstance(raw, dict) else None)
                if reported_at is not None or (quote_date and quote_date != today):
                    # 已知时间落后时不允许换成无时点快照冒充新成交。
                    missing.append(code)
                    continue
                # 保留既有 AKShare 逐股末级兜底；没有真实时点的报价不会
                # 被赋予“源报告时间”，仅在既有撮合规则允许时使用。
                raw = fetch_realtime(code)
                bar = _bar_from_quote(conn, code, raw, today)
                reported_at = reported_quote_at(raw) if isinstance(raw, dict) else None
        if bar is None:
            missing.append(code)
        else:
            bars[code] = bar
            if reported_at is not None:
                source_times[code] = reported_at
    quote_at = _now()
    if quote_at <= decision_at:
        quote_at = decision_at + dt.timedelta(microseconds=1)
    stamp = _iso(quote_at)
    for code in list(bars):
        reported_at = source_times.get(code)
        if reported_at is not None and reported_at > quote_at:
            missing.append(code)
            del bars[code]
            continue
        bars[code]["trade_at"] = _iso(reported_at) if reported_at is not None else stamp
    return bars, stamp, missing


# ---------------------------------------------------------------- run persistence

def _finish_leased(conn, job_name, biz_date, owner, status, message=""):
    try:
        finish_job(conn, job_name, biz_date, owner, status, message)
    except LeaseLostError as exc:
        log.warning("唤醒任务结束时租约已丢失，不覆盖新执行者：%s", exc)


def _audit_output(raw, audit: dict) -> str:
    """把 AI 原始输出与决策审计分开保存：output 原样保留，audit 单独成区。"""
    return canonical_json({"audit": dict(audit), "output": raw})


def _run_input_json(payload) -> str:
    """喂给 AI 的输入文本：调用方直接给已发送字符串时逐字节保留。"""
    return payload if isinstance(payload, str) else canonical_json(payload)


def _write_run_row(conn, wakeup_id: int, run_at: str, trigger: str,
                   payload, raw_output, status: str, error: str,
                   next_review_at: str) -> int:
    """写入不可变复盘记录；input 精确对应 AI 收到的文本，hash 同源。"""
    input_json = _run_input_json(payload)
    output_json = (raw_output if isinstance(raw_output, str)
                   else canonical_json(raw_output))
    cur = conn.execute(
        "INSERT INTO ai_review_runs(wakeup_id,run_at,trigger,input_json,"
        "input_sha256,raw_output,output_sha256,status,error,next_review_at,"
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now'))",
        (wakeup_id, run_at, trigger, input_json,
         hashlib.sha256(input_json.encode("utf-8")).hexdigest(),
         output_json,
         hashlib.sha256(output_json.encode("utf-8")).hexdigest(), status,
         error[:2000], next_review_at))
    return int(cur.lastrowid)


def _run_exists(conn, wakeup_id: int) -> bool:
    return conn.execute("SELECT 1 FROM ai_review_runs WHERE wakeup_id=? LIMIT 1",
                        (wakeup_id,)).fetchone() is not None


def _cost_kwargs(cfg: Settings) -> dict:
    return dict(commission_rate=cfg.commission_rate,
                min_commission=cfg.min_commission,
                stamp_tax_rate=cfg.stamp_tax_rate,
                transfer_fee_rate=cfg.transfer_fee_rate)


def _record_failure(conn, cfg: Settings, wakeup_id: int, job_name: str,
                    biz_date: str, owner: str, payload, raw,
                    error: str, schedule_retry: bool = True) -> dict:
    """失败：failed run + 终态 failed 唤醒；重试用**新的**唤醒，绝不复用本 ID。

    ``schedule_retry`` 为 False（AI 未配置）时不生成重试唤醒，避免无限失败链。
    """
    attempted = _now()
    attempted_iso = _iso(attempted)
    retry_wakeup_id = None
    retry_iso = ""
    audit = {
        "wakeup_id": wakeup_id,
        "status": "failed",
        "error": error[:500],
        "next_review_fallback": None,
        "rejected_actions": [],
    }
    try:
        with transaction(conn):
            status_row = conn.execute(
                "SELECT status FROM ai_wakeups WHERE id=?", (wakeup_id,)
            ).fetchone()
            if status_row is None or status_row["status"] != "running":
                raise _AbortRun("唤醒已结束")
            if _run_exists(conn, wakeup_id):
                raise _AbortRun("该唤醒已有复盘记录")
            cur = conn.execute(
                "UPDATE ai_wakeups SET status='failed', last_error=?, "
                "completed_at=? WHERE id=? AND status='running'",
                (error[:1000], attempted_iso, wakeup_id))
            if cur.rowcount != 1:
                raise _AbortRun("唤醒状态已被其他执行者改变")
            if schedule_retry:
                retry_at = attempted + dt.timedelta(minutes=cfg.wakeup_retry_minutes)
                retry_ids, retry_times, retry_rejected = schedule_wakeups(
                    conn, [retry_at], "retry", f"唤醒 #{wakeup_id} 失败重试",
                    max_pending=cfg.wakeup_max_pending, open_time=cfg.wakeup_open_time)
                if retry_ids:
                    retry_wakeup_id = retry_ids[0]
                    retry_iso = retry_times[0]
                if retry_rejected:
                    audit["retry_rejected"] = retry_rejected
            run_id = _write_run_row(
                conn, wakeup_id, attempted_iso, "wakeup", payload or {},
                _audit_output(raw if raw is not None else "", audit),
                "failed", error, "")
    except _AbortRun:
        _finish_leased(conn, job_name, biz_date, owner, "skipped", "重复唤醒")
        return {"status": "skipped", "wakeup_id": wakeup_id,
                "reason": "duplicate"}
    _finish_leased(conn, job_name, biz_date, owner, "failed", error[:500])
    log.warning("AI 唤醒 %s 失败：%s", wakeup_id, error)
    return {"status": "failed", "wakeup_id": wakeup_id, "run_id": run_id,
            "error": error, "retry_at": retry_iso,
            "retry_wakeup_id": retry_wakeup_id, "orders": 0}


def _record_projection(conn, wakeup_id: int, today: str, actions: list[dict],
                       name_map: dict[str, str], price_map: dict[str, float]) -> None:
    for action in actions:
        if action["action"] not in ("hold", "reduce", "sell"):
            continue
        # 候选股的 hold 只是“继续观察”，不代表持仓；只有真实持仓才写决策。
        if action["action"] == "hold" and not action.get("held"):
            continue
        code = action["code"]
        conn.execute(
            "INSERT INTO position_decisions(decision_date,code,name,action,reason,"
            "ref_price,created_at) VALUES (?,?,?,?,?,?,datetime('now')) "
            "ON CONFLICT(decision_date,code) DO UPDATE SET action=excluded.action, "
            "reason=excluded.reason, ref_price=excluded.ref_price",
            (today, code, name_map.get(code, ""), action["action"],
             action["reason"], price_map.get(code)))


# ---------------------------------------------------------------- wake execution

def run_wakeup(conn: sqlite3.Connection, cfg: Settings, wakeup_id: int,
               client=None) -> dict:
    """执行一个到期唤醒：租约 -> 真实输入 -> AI -> 真实执行行情 -> 订单 -> 单事务落库。"""
    wake = conn.execute("SELECT * FROM ai_wakeups WHERE id=?",
                        (wakeup_id,)).fetchone()
    if wake is None:
        return {"status": "skipped", "wakeup_id": wakeup_id, "reason": "不存在"}
    if wake["status"] not in ("pending", "running"):
        return {"status": "skipped", "wakeup_id": wakeup_id, "reason": "已完成"}

    now = _now()
    if wake["status"] == "pending":
        scheduled = _parse_time(wake["scheduled_at"])
        if scheduled is not None and scheduled > now:
            return {"status": "skipped", "wakeup_id": wakeup_id, "reason": "未到期"}

    today = now.date().isoformat()
    biz_date = today
    job_name = f"ai-wakeup:{wakeup_id}"
    owner = uuid.uuid4().hex
    if not acquire_job(conn, job_name, biz_date, owner,
                       lease_seconds=cfg.wakeup_lease_seconds):
        return {"status": "skipped", "wakeup_id": wakeup_id, "reason": "任务正在运行"}
    heartbeat = JobHeartbeat(database_path(conn), job_name, biz_date, owner,
                             lease_seconds=cfg.wakeup_lease_seconds).start()
    try:
        fresh = conn.execute("SELECT * FROM ai_wakeups WHERE id=?",
                             (wakeup_id,)).fetchone()
        if fresh is None or fresh["status"] not in ("pending", "running"):
            _finish_leased(conn, job_name, biz_date, owner, "skipped", "重复唤醒")
            return {"status": "skipped", "wakeup_id": wakeup_id, "reason": "已完成"}
        try:
            trading = is_trading_day(conn, today)
        except ValueError:
            trading = True
        if not trading:
            deferred = _defer_to_next_open(conn, now, cfg.wakeup_open_time)
            conn.execute(
                "UPDATE ai_wakeups SET status='pending', scheduled_at=?, "
                "reason=? WHERE id=?",
                (_iso(deferred), (fresh["reason"] + "（非交易日顺延）").strip(),
                 wakeup_id))
            conn.commit()
            _finish_leased(conn, job_name, biz_date, owner, "success", "非交易日顺延")
            return {"status": "deferred", "wakeup_id": wakeup_id,
                    "scheduled_at": _iso(deferred)}
        cur = conn.execute(
            "UPDATE ai_wakeups SET status='running' WHERE id=? "
            "AND status IN ('pending','running')", (wakeup_id,))
        if cur.rowcount != 1:
            conn.rollback()
            _finish_leased(conn, job_name, biz_date, owner, "skipped", "重复唤醒")
            return {"status": "skipped", "wakeup_id": wakeup_id, "reason": "重复"}
        conn.commit()

        if client is None:
            return _record_failure(conn, cfg, wakeup_id, job_name, biz_date,
                                   owner, {}, "", "AI 未配置，无法唤醒",
                                   schedule_retry=False)

        research_trace: list[dict] = []
        try:
            payload, candidate_codes, held_map = _build_input(
                conn, cfg, wakeup_id, client, today)
            user_input = canonical_json(payload)
            research_codes = set(candidate_codes) | set(held_map)
            research_codes |= {
                row["code"] for row in payload.get("pending_orders", [])
                if isinstance(row, dict) and row.get("code")}
            raw, research_trace, user_input = chat_with_research(
                client, WAKEUP_SYSTEM, payload, canonical_json,
                research_codes,
                lambda code, period, limit: _research_data(
                    conn, code, period, limit, today),
                allowed_periods=ALL_PERIODS)
        except (AIError, ValueError, OSError) as exc:
            return _record_failure(conn, cfg, wakeup_id, job_name, biz_date,
                                   owner, locals().get("payload"), "",
                                   f"AI 调用失败：{exc}")

        decision_at = _now()  # AI 响应后立即记录决策时点
        decision_iso = _iso(decision_at)
        if not isinstance(raw, dict):
            return _record_failure(conn, cfg, wakeup_id, job_name, biz_date,
                                   owner, payload, raw, "唤醒输出非 JSON 对象")
        if not isinstance(raw.get("actions"), list):
            return _record_failure(conn, cfg, wakeup_id, job_name, biz_date,
                                   owner, payload, raw, "唤醒输出缺少 actions 数组")

        actions, rejected = _normalize_actions_detailed(
            raw, candidate_codes, list(held_map), _pending_orders_map(conn))
        data_priority_codes, data_priority_rejected = normalize_data_priority(
            raw, candidate_codes, list(held_map))
        feasible: list[dict] = []
        for action in actions:
            if action["action"] == "buy" and \
                    action["weight"] > cfg.max_position_weight + 1e-9:
                rejected.append(
                    f"{action['code']} buy：权重 {action['weight']} 超过单票上限 "
                    f"{cfg.max_position_weight}")
                continue
            feasible.append(action)

        has_existing = bool(payload.get("scheduled_wakeups"))
        scheduled_times, fallback, next_rejected = parse_next_reviews(
            raw, decision_at,
            min_after_minutes=cfg.wakeup_min_after_minutes,
            max_after_days=cfg.wakeup_max_after_days,
            default_minutes=cfg.wakeup_default_minutes,
            fallback_allowed=not has_existing)
        next_iso = ""
        next_ids: list[int] = []
        next_isos: list[str] = []

        execution_codes = sorted({
            a["code"] for a in feasible if a["action"] in ("buy", "sell", "reduce")}
            | {r["code"] for r in conn.execute(
                "SELECT DISTINCT code FROM orders WHERE status='pending'")}
            | set(held_map))
        bars, quote_at, missing = _fetch_execution_bars(
            conn, execution_codes, decision_at, today)
        action_codes = {a["code"] for a in feasible
                        if a["action"] in ("buy", "sell", "reduce")}
        missing_actions = sorted(action_codes & set(missing))
        if missing_actions:
            return _record_failure(
                conn, cfg, wakeup_id, job_name, biz_date, owner, payload, raw,
                f"无法获取真实执行行情：{', '.join(missing_actions)}")

        ensure_job_owner(conn, job_name, biz_date, owner)
        price_map = {code: bar["open"] for code, bar in bars.items()}
        equity = _estimate_equity(conn, price_map)
        cash = get_account(conn)["cash"]
        positions = get_positions(conn)
        name_map = {p["code"]: p["name"] for p in held_map.values()}
        for cand in _load_candidates(conn, today):
            name_map.setdefault(cand["code"], cand.get("name", ""))

        order_ids: list[int] = []
        cancelled_ids: list[int] = []
        events: list[dict] = []
        run_id = None
        error_note = ""
        try:
            # 订单创建、撮合成交、审计记录、唤醒完成与下次唤醒属于同一个事务：
            # 任何一步失败都整体回滚（不留下无审计的成交），随后由外层异常处理
            # 在独立事务中写入 failed run 与新的 retry 唤醒。
            with transaction(conn):
                # 事务内再次确认租约、唤醒状态与一次性约束（durable checks）
                ensure_job_owner(conn, job_name, biz_date, owner)
                status_row = conn.execute(
                    "SELECT status FROM ai_wakeups WHERE id=?",
                    (wakeup_id,)).fetchone()
                if status_row is None or status_row["status"] != "running":
                    raise _AbortRun("唤醒已结束")
                if _run_exists(conn, wakeup_id):
                    raise _AbortRun("该唤醒已有复盘记录")

                for action in feasible:
                    code = action["code"]
                    if action["action"] == "cancel":
                        side = action["side"]
                        row = conn.execute(
                            "SELECT id,reason FROM orders WHERE id=? AND code=? "
                            "AND side=? AND status='pending'",
                            (action.get("order_id"), code, side)).fetchone()
                        if row is None:
                            rejected.append(f"{code} cancel：委托已不存在")
                            continue
                        note = action.get("reason") or ""
                        old = row["reason"] or ""
                        reason = f"AI 撤销：{note}" + (
                            f"；原委托理由：{old}" if old else "")
                        conn.execute(
                            "UPDATE orders SET status='cancelled', reason=?, "
                            "updated_at=datetime('now') WHERE id=? "
                            "AND status='pending'", (reason, row["id"]))
                        cancelled_ids.append(row["id"])
                        continue
                    if code not in bars:
                        continue
                    if action["action"] == "buy":
                        blocked = board_buy_block_reason(
                            code, equity, cfg.chinext_min_assets,
                            cfg.star_min_assets)
                        if blocked:
                            rejected.append(f"{code} buy：{blocked}")
                            continue
                        held_value = (positions.get(code, {}).get("shares", 0)
                                      * bars[code]["open"])
                        plan = plan_buy(
                            {"code": code, "name": name_map.get(code, ""),
                             "suggested_weight": action["weight"],
                             "ref_price": bars[code]["open"],
                             "reason": action["reason"]},
                            equity, cash, cfg.max_position_weight,
                            held_value=held_value,
                            chinext_min_assets=cfg.chinext_min_assets,
                            star_min_assets=cfg.star_min_assets,
                            limit_price=action.get("limit_price"))
                        if plan is None:
                            rejected.append(f"{code} buy：无法生成买入计划")
                            continue
                        order_ids.append(create_order(
                            conn, today, code, plan["name"], "buy",
                            plan["target_weight"], plan["planned_shares"],
                            plan["ref_price"], plan["reason"], commit=False,
                            decision_at=decision_iso,
                            limit_price=plan.get("limit_price")))
                    elif action["action"] in ("sell", "reduce"):
                        held = positions.get(code)
                        if held is None:
                            rejected.append(f"{code} {action['action']}：当前无持仓")
                            continue
                        plan = plan_sell(code, name_map.get(code, ""),
                                         action["action"], held["shares"],
                                         action["reason"],
                                         limit_price=action.get("limit_price"))
                        if plan is None:
                            rejected.append(f"{code} {action['action']}：无法生成卖出计划")
                            continue
                        order_ids.append(create_order(
                            conn, today, code, plan["name"], "sell", 0.0,
                            plan["planned_shares"], bars[code]["open"],
                            plan["reason"], commit=False, decision_at=decision_iso,
                            limit_price=plan.get("limit_price")))

                events = process_pending_orders(
                    conn, today, bars, cfg.order_expire_days, _cost_kwargs(cfg),
                    price_source="realtime_snapshot",
                    max_position_weight=cfg.max_position_weight,
                    chinext_min_assets=cfg.chinext_min_assets,
                    star_min_assets=cfg.star_min_assets,
                    account_total_assets=equity,
                    unavailable_codes=set(missing))

                error_note = "；".join(rejected)[:2000]
                next_source = "fallback" if fallback else "wakeup"
                next_ids, next_isos, schedule_rejected = schedule_wakeups(
                    conn, scheduled_times, next_source,
                    f"AI 唤醒 #{wakeup_id} 安排下次复盘",
                    max_pending=cfg.wakeup_max_pending,
                    fallback=fallback, open_time=cfg.wakeup_open_time)
                next_rejected.extend(schedule_rejected)
                next_iso = next_isos[0] if next_isos else ""
                fallback = fallback and bool(next_ids)
                quotes = payload.get("quotes") or {}
                quotes_available = sum(
                    1 for q in quotes.values()
                    if isinstance(q, dict) and q.get("available") is not False)
                audit = {
                    "wakeup_id": wakeup_id,
                    "decision_at": decision_iso,
                    "quote_at": quote_at,
                    "next_review_fallback": fallback,
                    "next_wakeups_at": next_isos,
                    "next_wakeup_ids": next_ids,
                    "next_reviews_rejected": list(next_rejected),
                    "research": research_trace,
                    "rejected_actions": list(rejected),
                    "cancelled_order_ids": list(cancelled_ids),
                    "held_codes": sorted(held_map),
                    "is_fully_cash": not positions,
                    "quotes_total": len(quotes),
                    "quotes_available": quotes_available,
                    "quotes_missing": sorted(
                        code for code, q in quotes.items()
                        if not isinstance(q, dict) or q.get("available") is False),
                    "data_priority": data_priority_codes,
                    "data_priority_rejected": data_priority_rejected,
                    "prompt_version": WAKEUP_PROMPT_VERSION,
                    "model": getattr(client, "model", ""),
                }
                run_id = _write_run_row(
                    conn, wakeup_id, decision_iso, wake["source"] or "wakeup",
                    user_input, _audit_output(raw, audit), "ok", error_note,
                    next_iso)
                _record_projection(conn, wakeup_id, today, feasible, name_map,
                                   price_map)
                completed_at = _iso(_now())
                cur = conn.execute(
                    "UPDATE ai_wakeups SET status='completed', completed_at=?, "
                    "last_error='' WHERE id=? AND status='running'",
                    (completed_at, wakeup_id))
                if cur.rowcount != 1:
                    raise _AbortRun("唤醒状态已被其他执行者改变")
        except _AbortRun:
            _finish_leased(conn, job_name, biz_date, owner, "skipped", "重复唤醒")
            return {"status": "skipped", "wakeup_id": wakeup_id, "reason": "duplicate"}
        _finish_leased(conn, job_name, biz_date, owner, "success",
                       f"actions={len(feasible)} orders={len(order_ids)} "
                       f"cancelled={len(cancelled_ids)}")
        try:
            # 唤醒成交后立刻刷新当日快照，避免页面汇总/曲线落后于持仓估值。
            mark_to_market(conn, today, price_map)
        except Exception:
            log.warning("唤醒后刷新估值快照失败", exc_info=True)
        return {
            "status": "ok", "wakeup_id": wakeup_id, "run_id": run_id,
            "decision_at": decision_iso, "quote_at": quote_at,
            "actions": feasible, "rejected": rejected,
            "orders": len(order_ids), "cancelled": len(cancelled_ids),
            "fills": len(events),
            "next_wakeup_at": next_iso, "next_wakeups_at": next_isos,
            "next_wakeup_ids": next_ids, "fallback": fallback,
            "next_reviews_rejected": next_rejected,
            "research_rounds": len(research_trace), "error": error_note,
        }
    except LeaseLostError as exc:
        log.warning("唤醒租约丢失，停止写入：%s", exc)
        return {"status": "skipped", "wakeup_id": wakeup_id, "reason": "租约丢失"}
    except Exception as exc:
        log.exception("AI 唤醒 %s 异常", wakeup_id)
        try:
            return _record_failure(conn, cfg, wakeup_id, job_name, biz_date,
                                   owner, None, "", f"唤醒执行异常：{exc}")
        except Exception:
            log.exception("唤醒失败记录也失败 %s", wakeup_id)
            return {"status": "failed", "wakeup_id": wakeup_id, "error": str(exc)}
    finally:
        heartbeat.stop()


def run_due_wakeups(cfg: Settings) -> list[dict]:
    """调度器每分钟调用：消费所有到期唤醒；单个失败不影响其他。"""
    from ..db import connect
    conn = connect(cfg.db_path)
    client = None
    results: list[dict] = []
    try:
        due = due_wakeups(conn, _now())
        if not due:
            return results
        client = make_client(cfg)
        for row in due:
            try:
                results.append(run_wakeup(conn, cfg, row["id"], client))
            except Exception:
                log.exception("到期唤醒 %s 处理异常", row["id"])
    finally:
        # 每分钟任务自行创建/释放 httpx 连接池，避免长期运行时累积。
        http_client = getattr(client, "_client", None)
        if http_client is not None and hasattr(http_client, "close"):
            try:
                http_client.close()
            except Exception:  # 关闭失败不影响结果
                log.debug("AI 客户端关闭失败", exc_info=True)
        conn.close()
    return results
