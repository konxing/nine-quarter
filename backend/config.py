"""全局配置：环境变量 + .env（敏感信息只放环境变量）。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _bounded_i(name: str, default: int, low: int, high: int) -> int:
    """整数环境变量并夹到安全区间，防止误配成负数或超大值。"""
    return max(low, min(high, _i(name, default)))


# 晨间行业补全：单次最多逐股补多少只缺失行业，避免一次早晨扫数千只股票。
MORNING_INDUSTRY_LIMIT_DEFAULT = 100
MORNING_INDUSTRY_LIMIT_MAX = 1000


@dataclass
class Settings:
    # 路径
    data_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "data")
    reports_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "reports")
    logs_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "logs")

    # 账户与风险
    initial_capital: float = field(default_factory=lambda: _f("INITIAL_CAPITAL", 100000))
    max_position_weight: float = field(default_factory=lambda: _f("MAX_POSITION_WEIGHT", 0.20))
    order_expire_days: int = field(default_factory=lambda: _i("ORDER_EXPIRE_DAYS", 3))
    chinext_min_assets: float = field(
        default_factory=lambda: _f("CHINEXT_MIN_ASSETS", 500000))
    star_min_assets: float = field(
        default_factory=lambda: _f("STAR_MIN_ASSETS", 500000))
    order_poll_min_seconds: float = field(
        default_factory=lambda: _f("ORDER_POLL_MIN_SECONDS", 2))
    order_poll_max_seconds: float = field(
        default_factory=lambda: _f("ORDER_POLL_MAX_SECONDS", 15))
    order_poll_full_scale_pct: float = field(
        default_factory=lambda: _f("ORDER_POLL_FULL_SCALE_PCT", 0.03))

    # 交易时段持仓估值报价的最小刷新间隔；批量取数并与委托轮询共享存储。
    quote_refresh_seconds: int = field(
        default_factory=lambda: _bounded_i("QUOTE_REFRESH_SECONDS", 30, 15, 300))

    # 初筛
    prescreen_count: int = field(default_factory=lambda: _i("PRESCREEN_COUNT", 30))
    min_avg_amount_20d: float = field(default_factory=lambda: _f("MIN_AVG_AMOUNT_20D", 5e7))
    min_price: float = field(default_factory=lambda: _f("MIN_PRICE", 2.0))
    min_history_bars: int = field(default_factory=lambda: _i("MIN_HISTORY_BARS", 60))
    exclude_st: bool = field(default_factory=lambda: os.environ.get("EXCLUDE_ST", "1") == "1")
    min_data_coverage: float = field(default_factory=lambda: _f("MIN_DATA_COVERAGE", 0.90))

    # 费用
    commission_rate: float = field(default_factory=lambda: _f("COMMISSION_RATE", 0.00025))
    min_commission: float = field(default_factory=lambda: _f("MIN_COMMISSION", 5.0))
    stamp_tax_rate: float = field(default_factory=lambda: _f("STAMP_TAX_RATE", 0.0005))
    transfer_fee_rate: float = field(default_factory=lambda: _f("TRANSFER_FEE_RATE", 0.00001))

    # AI（OpenAI 兼容接口）。未显式配置时自动复用环境中的火山方舟 ARK_API_KEY。
    ai_base_url: str = field(default_factory=lambda: os.environ.get("AI_BASE_URL") or (
        "https://ark.cn-beijing.volces.com/api/v3" if os.environ.get("ARK_API_KEY") else ""))
    ai_api_key: str = field(default_factory=lambda: os.environ.get("AI_API_KEY")
                            or os.environ.get("ARK_API_KEY", ""))
    ai_model: str = field(default_factory=lambda: os.environ.get("AI_MODEL", ""))
    ai_temperature: float = field(default_factory=lambda: _f("AI_TEMPERATURE", 0.3))
    ai_timeout: float = field(default_factory=lambda: _f("AI_TIMEOUT", 180))
    ai_max_tokens: int = field(default_factory=lambda: _i("AI_MAX_TOKENS", 8000))
    ai_proxy: str = field(default_factory=lambda: os.environ.get("AI_PROXY", ""))

    # AI 自主唤醒（盘后复盘或唤醒输出决定下次时点）
    wakeup_min_after_minutes: int = field(
        default_factory=lambda: _i("WAKEUP_MIN_AFTER_MINUTES", 15))
    wakeup_max_after_days: int = field(
        default_factory=lambda: _i("WAKEUP_MAX_AFTER_DAYS", 7))
    wakeup_default_minutes: int = field(
        default_factory=lambda: _i("WAKEUP_DEFAULT_MINUTES", 60))
    wakeup_retry_minutes: int = field(
        default_factory=lambda: _i("WAKEUP_RETRY_MINUTES", 30))
    wakeup_open_time: str = field(
        default_factory=lambda: os.environ.get("WAKEUP_OPEN_TIME", "09:35"))
    wakeup_lease_seconds: int = field(
        default_factory=lambda: _i("WAKEUP_LEASE_SECONDS", 1800))
    # 全局待执行唤醒上限，防止多个唤醒链各自追加导致排表膨胀。
    wakeup_max_pending: int = field(
        default_factory=lambda: _bounded_i("WAKEUP_MAX_PENDING", 5, 1, 20))

    # 调度（北京时间）
    timezone: str = "Asia/Shanghai"
    morning_time: str = field(default_factory=lambda: os.environ.get("MORNING_TIME", "09:35"))
    daily_times: str = field(default_factory=lambda: os.environ.get("DAILY_TIMES", "18:00,18:30,19:00,19:30"))
    # 晨间单次行业补全上限：缺失行业逐股补全分多次推进，单次请求有界。
    morning_industry_limit: int = field(
        default_factory=lambda: _bounded_i(
            "MORNING_INDUSTRY_LIMIT", MORNING_INDUSTRY_LIMIT_DEFAULT,
            0, MORNING_INDUSTRY_LIMIT_MAX))

    # 数据
    backfill_calendar_days: int = field(default_factory=lambda: _i("BACKFILL_CALENDAR_DAYS", 150))
    index_codes: tuple = ("sh.000001", "sh.000300", "sz.399006")

    @property
    def db_path(self) -> Path:
        custom = os.environ.get("DB_PATH", "")
        return Path(custom) if custom else self.data_dir / "nine-quarter.db"

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.reports_dir, self.logs_dir):
            p.mkdir(parents=True, exist_ok=True)


settings = Settings()