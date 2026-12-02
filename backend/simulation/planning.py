"""仓位计划：把 AI 建议权重/持仓建议转成可执行模拟订单（股数由 Python 计算）。"""
from __future__ import annotations

from .rules import (
    CHINEXT_MIN_ASSETS_DEFAULT,
    STAR_MIN_ASSETS_DEFAULT,
    board_buy_block_reason,
    round_buy_shares,
)


def plan_buy(pick: dict, total_assets: float, cash: float,
             max_weight: float, held_value: float = 0.0,
             chinext_min_assets: float = CHINEXT_MIN_ASSETS_DEFAULT,
             limit_price: float | None = None,
             star_min_assets: float = STAR_MIN_ASSETS_DEFAULT) -> dict | None:
    weight = min(float(pick.get("suggested_weight", 0.0)), max_weight)
    price = float(pick.get("ref_price") or 0.0)
    if weight <= 0 or price <= 0 or total_assets <= 0:
        return None
    if board_buy_block_reason(pick["code"], total_assets,
                              chinext_min_assets, star_min_assets):
        return None
    # 单只股票总仓位上限：已持有市值计入，只补剩余空间，避免重复加仓超限
    room = max_weight * total_assets - held_value
    if room <= 0:
        return None
    alloc = min(weight * total_assets, room, cash)
    shares = round_buy_shares(pick["code"], int(alloc / price))
    if shares <= 0:
        return None
    return {
        "code": pick["code"], "name": pick.get("name", ""), "side": "buy",
        "target_weight": round(weight, 4), "planned_shares": shares,
        "ref_price": price, "limit_price": limit_price,
        "reason": pick.get("reason", ""),
    }


def plan_sell(code: str, name: str, action: str, held_shares: int,
              reason: str, limit_price: float | None = None) -> dict | None:
    if action not in ("sell", "reduce") or held_shares <= 0:
        return None
    if action == "sell":
        shares = held_shares
    else:
        half = held_shares // 2
        # 减仓卖出整手；不足一手时卖光，避免留下无法单独卖出的零股。
        shares = (half // 100) * 100 if half >= 100 else min(100, held_shares)
    if shares <= 0:
        return None
    return {
        "code": code, "name": name, "side": "sell", "target_weight": 0.0,
        "planned_shares": shares, "ref_price": 0.0, "limit_price": limit_price,
        "reason": reason,
    }