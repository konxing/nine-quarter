"""APScheduler 调度：北京时间，工作日触发，内部按交易日历门控节假日。

盘后全流程在多个时间点重试（数据未就绪时），成功则幂等跳过。
单实例 + coalesce 防止重叠；任务异常隔离，不影响调度器存活。
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from ..config import Settings
from ..data_sources.calendar import is_trading_day
from ..db import connect, init_db
from ..runtime.jobs import active_job
from ..simulation.account import ensure_account

log = logging.getLogger("nine-quarter.scheduler")
_scheduler: BackgroundScheduler | None = None
_order_poll_lock = threading.Lock()
_next_order_poll_at: dt.datetime | None = None


def _daily_safe(cfg: Settings) -> None:
    from ..pipeline import DataNotReadyError, run_daily
    conn = connect(cfg.db_path)
    try:
        run_daily(conn, cfg)
    except DataNotReadyError as e:
        log.info("盘后数据未就绪，等待下一重试时段: %s", e)
    except Exception:
        log.exception("盘后任务异常")
    finally:
        conn.close()


def _morning_safe(cfg: Settings) -> None:
    from ..pipeline import run_morning
    conn = connect(cfg.db_path)
    try:
        result = run_morning(conn, cfg)
        if result.get("status") == "success":
            market = result.get("market_info") or {}
            log.info("上午任务完成：fills=%s，行情信息=%s",
                     result.get("fills"), market.get("status") or "ok")
            if (market.get("status") or "ok") != "ok":
                log.warning("上午行情信息降级：%s", market.get("message", ""))
    except Exception:
        log.exception("上午任务异常")
    finally:
        conn.close()


def _wakeup_safe(cfg: Settings) -> None:
    """每分钟消费到期 AI 唤醒；异常隔离，绝不影响调度器存活。"""
    from ..ai_analysis.wakeup import run_due_wakeups
    try:
        run_due_wakeups(cfg)
    except Exception:
        log.exception("AI 唤醒任务异常")


def _order_poll_safe(cfg: Settings) -> None:
    """交易时段限价委托轮询；下一轮间隔由现价与限价的距离决定。"""
    global _next_order_poll_at
    tz = ZoneInfo(cfg.timezone)
    now = dt.datetime.now(tz)
    with _order_poll_lock:
        if _next_order_poll_at is not None and now < _next_order_poll_at:
            return
        # 先占位，防止极端情况下同一进程内重入。
        _next_order_poll_at = now + dt.timedelta(
            seconds=max(0.5, cfg.order_poll_max_seconds))
    from ..pipeline import run_order_poll
    conn = connect(cfg.db_path)
    try:
        result = run_order_poll(conn, cfg, now=now)
        interval = float(result.get("next_interval") or cfg.order_poll_max_seconds)
        if result.get("fills"):
            log.info("限价轮询成交：fills=%s attempts=%s next=%.1fs",
                     result.get("fills"), result.get("attempts"), interval)
    except Exception:
        log.exception("限价委托轮询异常")
        interval = max(0.5, cfg.order_poll_max_seconds)
    finally:
        conn.close()
    with _order_poll_lock:
        _next_order_poll_at = dt.datetime.now(tz) + dt.timedelta(
            seconds=max(0.5, interval))


def should_catchup(conn, cfg: Settings, now: dt.datetime | None = None) -> bool:
    """Only the current trading day may be caught up after the first daily slot."""
    tz = ZoneInfo(cfg.timezone)
    now = now or dt.datetime.now(tz)
    if now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    today = now.date().isoformat()
    first_slot = cfg.daily_times.split(",")[0].strip()
    if not first_slot or now.strftime("%H:%M") < first_slot:
        return False
    try:
        if not is_trading_day(conn, today):
            return False
    except ValueError:
        return False
    if active_job(conn, "daily", today):
        return False
    row = conn.execute(
        "SELECT status FROM job_runs WHERE job_name='daily' AND biz_date=?",
        (today,)).fetchone()
    if row is not None and row["status"] == "success":
        prev = conn.execute(
            "SELECT ai_status FROM daily_decisions WHERE run_date=?", (today,)).fetchone()
        ai_failed = prev is not None and prev["ai_status"] != "ok"
        if not (ai_failed and cfg.ai_base_url and cfg.ai_api_key and cfg.ai_model):
            return False
    return True


def schedule_startup_catchup(cfg: Settings) -> bool:
    conn = connect(cfg.db_path)
    try:
        if not should_catchup(conn, cfg):
            return False
    finally:
        conn.close()
    threading.Thread(target=_daily_safe, args=[cfg], daemon=True).start()
    log.info("启动补跑当前交易日未完成流程")
    return True


def start_scheduler(cfg: Settings) -> BackgroundScheduler:
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    init_db(cfg.db_path)
    conn = connect(cfg.db_path)
    try:
        ensure_account(conn, cfg.initial_capital)
    finally:
        conn.close()
    sched = BackgroundScheduler(timezone=cfg.timezone)
    mh, mm = cfg.morning_time.split(":")
    sched.add_job(
        _morning_safe, CronTrigger(day_of_week="mon-fri", hour=int(mh), minute=int(mm),
                                   timezone=cfg.timezone),
        args=[cfg], id="morning", coalesce=True, max_instances=1, misfire_grace_time=600)
    for slot in cfg.daily_times.split(","):
        slot = slot.strip()
        if not slot:
            continue
        dh, dm = slot.split(":")
        sched.add_job(
            _daily_safe, CronTrigger(day_of_week="mon-fri", hour=int(dh), minute=int(dm),
                                     timezone=cfg.timezone),
            args=[cfg], id=f"daily-{slot}", coalesce=True, max_instances=1,
            misfire_grace_time=1800)
    sched.add_job(
        _wakeup_safe, CronTrigger(minute="*", timezone=cfg.timezone),
        args=[cfg], id="wakeup", coalesce=True, max_instances=1,
        misfire_grace_time=55)
    global _next_order_poll_at
    _next_order_poll_at = None
    if cfg.order_poll_max_seconds > 0:
        # 1 秒心跳只做本地到期判断；真实行情请求由动态间隔门控。
        tick = min(1.0, max(0.5, cfg.order_poll_min_seconds))
        sched.add_job(
            _order_poll_safe, IntervalTrigger(seconds=tick, timezone=cfg.timezone),
            args=[cfg], id="order-poll", coalesce=True, max_instances=1,
            misfire_grace_time=5)
    sched.start()
    _scheduler = sched
    schedule_startup_catchup(cfg)
    log.info("调度器已启动：上午 %s，盘后 %s，AI 唤醒每分钟，限价轮询 %.1f~%.1fs（%s）",
             cfg.morning_time, cfg.daily_times, cfg.order_poll_min_seconds,
             cfg.order_poll_max_seconds, cfg.timezone)
    return sched


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None