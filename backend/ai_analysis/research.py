"""AI 按需取数循环：最多 3 轮、每轮 5 条，只允许候选/持仓代码。

历史日/周/月线来自本地库；唤醒可通过 ``allowed_periods`` 额外开放当日
分时、逐笔与最新盘口，由调用方提供对应 ``history_provider``。
"""
from __future__ import annotations

from typing import Callable

from .history import PERIOD_DEFAULT_LIMIT, PERIOD_MAX_LIMIT, clamp_limit
from .intraday import INTRADAY_PERIODS, clamp_intraday_limit

MAX_ROUNDS = 3
MAX_REQUESTS_PER_ROUND = 5
HISTORY_PERIODS = frozenset(PERIOD_DEFAULT_LIMIT)
ALL_PERIODS = HISTORY_PERIODS | INTRADAY_PERIODS
PERIOD_ORDER = ("day", "week", "month", "1m", "5m", "15m", "30m", "60m",
                "tick", "realtime")


class ResearchError(ValueError):
    """AI 在取数轮次用尽后仍不给出最终结论。"""


def normalize_data_requests(raw: dict, allowed_codes,
                            allowed_periods=None
                            ) -> tuple[list[dict], list[str]]:
    """校验 data_requests；无效条目拒绝但不编造数据。

    ``allowed_periods`` 默认只允许日/周/月；唤醒额外允许当日分时与逐笔。
    """
    if not isinstance(raw, dict) or "data_requests" not in raw:
        return [], []
    spec = raw.get("data_requests")
    if not isinstance(spec, list):
        return [], ["data_requests：必须是数组"]
    allowed = set(allowed_codes or ())
    periods = (set(allowed_periods) if allowed_periods is not None
               else set(HISTORY_PERIODS))
    period_text = "/".join(p for p in PERIOD_ORDER if p in periods)
    valid: list[dict] = []
    rejected: list[str] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(spec, 1):
        if len(valid) >= MAX_REQUESTS_PER_ROUND:
            rejected.append(f"第 {index} 条：超过每轮 {MAX_REQUESTS_PER_ROUND} 条上限")
            continue
        if not isinstance(item, dict):
            rejected.append(f"第 {index} 条：格式非法")
            continue
        code = item.get("code")
        period = item.get("period")
        if not isinstance(code, str) or not code.strip():
            rejected.append(f"第 {index} 条：缺少代码")
            continue
        code = code.strip()
        period = period.strip().lower() if isinstance(period, str) else ""
        if code not in allowed:
            rejected.append(f"{code}：不在候选/持仓白名单")
            continue
        if period not in periods:
            rejected.append(f"{code}：period 须为 {period_text}")
            continue
        key = (code, period)
        if key in seen:
            rejected.append(f"{code} {period}：重复请求")
            continue
        seen.add(key)
        limit = (clamp_intraday_limit(period, item.get("limit"))
                 if period in INTRADAY_PERIODS
                 else clamp_limit(period, item.get("limit")))
        valid.append({"code": code, "period": period, "limit": limit})
    return valid, rejected


def chat_with_research(client, system: str, payload: dict,
                       serialize: Callable[[dict], str], allowed_codes,
                       history_provider: Callable[[str, str, int], dict],
                       max_rounds: int = MAX_ROUNDS,
                       allowed_periods=None
                       ) -> tuple[dict, list[dict], str]:
    """调用 AI；遇到 data_requests 时取历史/盘中行情后重问，直到最终结论。

    返回 ``(final_output, trace, last_user_input)``。最多 ``max_rounds`` 轮取数，
    第 ``max_rounds + 1`` 次仍请求数据视为失败，避免以不完整输出继续交易。
    """
    trace: list[dict] = []
    last_user = serialize(payload)
    for call_no in range(max_rounds + 1):
        raw = client.chat_json(system, last_user, retries=1)
        if not isinstance(raw, dict) or "data_requests" not in raw:
            return raw, trace, last_user
        requests, rejected = normalize_data_requests(
            raw, allowed_codes, allowed_periods=allowed_periods)
        if not requests:
            if rejected:
                if call_no >= max_rounds:
                    raise ResearchError("取数轮次已用尽，仍未给出最终结论")
                payload.setdefault("research_history", []).append({
                    "round": call_no + 1, "requests": [], "data": [],
                    "rejected": rejected,
                    "notice": "请求全部无效，请修正后重新请求或直接给出最终结论",
                })
                trace.append({"round": call_no + 1, "requests": [],
                              "data": [], "rejected": rejected})
                last_user = serialize(payload)
                continue
            return raw, trace, last_user
        if call_no >= max_rounds:
            raise ResearchError("取数轮次已用尽，仍未给出最终结论")
        results: list[dict] = []
        for req in requests:
            try:
                data = history_provider(req["code"], req["period"], req["limit"])
            except Exception as exc:  # 本地数据异常不伪造，只把错误反馈给 AI
                data = {"code": req["code"], "period": req["period"],
                        "bars": [], "error": str(exc)[:300]}
            results.append(data)
        payload.setdefault("research_history", []).append({
            "round": call_no + 1, "requests": requests, "data": results,
            "rejected": rejected,
        })
        trace.append({"round": call_no + 1, "requests": requests,
                      "data": results, "rejected": rejected})
        if call_no + 1 >= max_rounds:
            payload["research_notice"] = (
                "取数轮次已用尽，必须基于现有数据给出最终结论，"
                "不得再返回 data_requests")
        last_user = serialize(payload)
    raise ResearchError("取数轮次已用尽，仍未给出最终结论")