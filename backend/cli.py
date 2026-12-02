"""命令行入口：手动运行/回补/状态查询（自动调度之外的运维手段）。

用法：python -m backend.cli <command>
  init       初始化数据库
  backfill   首次全量回填（日历+股票池+日线+指数）
  status     查看数据与任务状态
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3

from .config import settings
from .db import connect, init_db
from .logging_setup import setup_logging

log = logging.getLogger("nine-quarter.cli")


def cmd_init(args) -> None:
    init_db(settings.db_path)
    print(f"数据库已初始化: {settings.db_path}")


def cmd_backfill(args) -> None:
    from .data_sources.update import run_initial
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        stats = run_initial(conn, settings)
        print(json.dumps(stats, ensure_ascii=False, indent=2, default=str))
    finally:
        conn.close()


def cmd_status(args) -> None:
    conn = connect(settings.db_path)
    try:
        for t in ("stocks", "daily_bars", "index_bars", "trade_calendar",
                  "picks", "orders", "trades", "reviews", "job_runs"):
            n = conn.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]
            print(f"{t}: {n}")
        row = conn.execute("SELECT MAX(date) d FROM daily_bars").fetchone()
        print("最新日线日期:", row["d"])
        row = conn.execute(
            "SELECT COUNT(*) n FROM stocks WHERE type='1' AND status='1'").fetchone()
        print("在市股票数:", row["n"])
        row = conn.execute(
            "SELECT COUNT(*) n FROM stocks WHERE industry!='' AND industry IS NOT NULL").fetchone()
        print("已有行业信息:", row["n"])
    finally:
        conn.close()


def _require_current_date(value: str | None) -> None:
    from .pipeline import beijing_today

    if value and value != beijing_today():
        raise SystemExit("历史或未来日期不可回放；生产流程只允许北京时间当前日期")


def cmd_daily(args) -> None:
    from .ai_config import apply_ai_overrides, load_ai_overrides
    from .pipeline import DataNotReadyError, run_daily
    _require_current_date(args.date)
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        apply_ai_overrides(settings, load_ai_overrides(conn))
        res = run_daily(conn, settings, today=args.date)
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    except DataNotReadyError as e:
        print(f"数据未就绪（稍后重试）: {e}")
    finally:
        conn.close()


def cmd_morning(args) -> None:
    from .ai_config import apply_ai_overrides, load_ai_overrides
    from .pipeline import run_morning
    _require_current_date(args.date)
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        apply_ai_overrides(settings, load_ai_overrides(conn))
        res = run_morning(conn, settings, today=args.date)
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    finally:
        conn.close()


def cmd_intraday(args) -> None:
    from .ai_config import apply_ai_overrides, load_ai_overrides
    from .pipeline import run_intraday
    _require_current_date(args.date)
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        apply_ai_overrides(settings, load_ai_overrides(conn))
        res = run_intraday(conn, settings, today=args.date)
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    finally:
        conn.close()


def cmd_info(args) -> None:
    from .data_sources.info import update_stock_info
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        stats = update_stock_info(conn, force=args.force)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    finally:
        conn.close()


def cmd_gaps(args) -> None:
    """只读审计：最近 N 个交易日的日线缺口，不自动回填。"""
    from .data_sources.gap_audit import audit_bar_gaps
    try:
        conn = sqlite3.connect(settings.db_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            result = audit_bar_gaps(
                conn, days=args.days, end=args.end, max_codes=args.limit)
        finally:
            conn.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, sqlite3.Error) as e:
        raise SystemExit(str(e))


def cmd_serve(args) -> None:
    import uvicorn
    uvicorn.run("backend.main:app", host=args.host, port=args.port, reload=False)


def main() -> None:
    settings.ensure_dirs()
    setup_logging(settings.logs_dir)
    p = argparse.ArgumentParser(prog="nine-quarter")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init").set_defaults(fn=cmd_init)
    sub.add_parser("backfill").set_defaults(fn=cmd_backfill)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    d = sub.add_parser("daily")
    d.add_argument("--date", default=None, help="YYYY-MM-DD，只允许北京时间当前日期")
    d.set_defaults(fn=cmd_daily)
    m = sub.add_parser("morning")
    m.add_argument("--date", default=None, help="YYYY-MM-DD，只允许北京时间当前日期")
    m.set_defaults(fn=cmd_morning)
    it = sub.add_parser("intraday")
    it.add_argument("--date", default=None, help="YYYY-MM-DD，只允许北京时间当前日期")
    it.set_defaults(fn=cmd_intraday)
    inf = sub.add_parser("info")
    inf.add_argument("--force", action="store_true", help="强制刷新已有行业")
    inf.set_defaults(fn=cmd_info)
    gp = sub.add_parser("gaps")
    gp.add_argument("--days", type=int, default=60, help="最近多少个交易日，1-500")
    gp.add_argument("--end", default=None, help="YYYY-MM-DD，默认数据库最新日线日")
    gp.add_argument("--limit", type=int, default=50, help="最多输出多少只股票明细")
    gp.set_defaults(fn=cmd_gaps)
    sv = sub.add_parser("serve")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    sv.set_defaults(fn=cmd_serve)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
