"""AI 按需取数循环：最多 3 轮、每轮 5 条，只允许候选/持仓代码。"""
from __future__ import annotations

from typing import Callable

from .history import PERIOD_DEFAULT_LIMIT, PERIOD_MAX_LIMIT, clamp_limit

MAX_ROUNDS = 3
MAX_REQUESTS_PER_ROUND = 5


class ResearchError(ValueError):
    """AI 在取数轮次用尽后仍不给出最终结论。"""


def normalize_data_requests(raw: dict, allowed_codes) -> tuple[list[dict], list[str]]:
    """校验 data_requests；无效条目拒绝但不编造数据。"""
    if not isinstance(raw, dict) or "data_requests" not in raw:
        return [], []
    spec = raw.get("data_requests")
    if not isinstance(spec, list):
        return [], ["data_requests：必须是数组"]
    allowed = set(allowed_codes or ())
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
        if period not in PERIOD_DEFAULT_LIMIT:
            rejected.append(f"{code}：period 须为 day/week/month")
            continue
        key = (code, period)
        if key in seen:
            rejected.append(f"{code} {period}：重复请求")
            continue
        seen.add(key)
        valid.append({"code": code, "period": period,
                      "limit": clamp_limit(period, item.get("limit"))})
    return valid, rejected


def chat_with_research(client, system: str, payload: dict,
                       serialize: Callable[[dict], str], allowed_codes,
                       history_provider: Callable[[str, str, int], dict],
                       max_rounds: int = MAX_ROUNDS
                       ) -> tuple[dict, list[dict], str]:
    """调用 AI；遇到 data_requests 时取本地历史行情后重问，直到最终结论。

    返回 ``(final_output, trace, last_user_input)``。最多 ``max_rounds`` 轮取数，
    第 ``max_rounds + 1`` 次仍请求数据视为失败，避免以不完整输出继续交易。
    """
    trace: list[dict] = []
    last_user = serialize(payload)
    for call_no in range(max_rounds + 1):
        raw = client.chat_json(system, last_user, retries=1)
        if not isinstance(raw, dict) or "data_requests" not in raw:
            return raw, trace, last_user
        requests, rejected = normalize_data_requests(raw, allowed_codes)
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