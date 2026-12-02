"""只读日线缺口审计：缺失行、异常行与停牌行的区分。"""
import sqlite3

import pytest

from backend.data_sources.gap_audit import audit_bar_gaps
from backend.db import SCHEMA


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    c.executemany("INSERT INTO trade_calendar VALUES (?,1)",
                  [("2026-11-06",), ("2026-11-09",), ("2026-11-10",)])
    c.executemany(
        "INSERT INTO stocks(code,code_num,name,list_date,type,status,updated_at) "
        "VALUES (?,?,?,?,'1','1','now')",
        [("sh.600000", "600000", "浦发银行", "2026-11-06"),
         ("sh.600001", "600001", "次新股", "2026-11-09")])
    c.commit()
    yield c
    c.close()


def _bar(conn, code, date, close=10.0, status=1, volume=1000):
    conn.execute(
        "INSERT INTO daily_bars(code,date,close,trade_status,volume) VALUES (?,?,?,?,?)",
        (code, date, close, status, volume))


def test_missing_and_suspension_are_reported_separately(conn):
    _bar(conn, "sh.600000", "2026-11-06")
    _bar(conn, "sh.600000", "2026-11-10", close=None, status=0, volume=0)
    _bar(conn, "sh.600001", "2026-11-09")
    _bar(conn, "sh.600001", "2026-11-10")
    conn.commit()

    result = audit_bar_gaps(conn, days=10)

    assert result["start"] == "2026-11-06"
    assert result["end"] == "2026-11-10"
    assert result["trading_days"] == 3
    assert result["checked_stocks"] == 2
    assert result["missing_rows"] == 1
    assert result["bad_rows"] == 0
    assert result["suspension_rows"] == 1
    assert result["stocks_with_gaps"] == 1
    assert result["complete"] is False
    top = result["top"][0]
    assert top["code"] == "sh.600000"
    assert top["missing_count"] == 1
    assert top["missing_sample"] == ["2026-11-09"]
    assert top["suspension_count"] == 1


def test_list_date_prevents_pre_ipo_false_gaps(conn):
    # 次新股 11-09 才上市：11-06 不应算缺口。
    _bar(conn, "sh.600001", "2026-11-09")
    _bar(conn, "sh.600001", "2026-11-10")
    conn.commit()

    result = audit_bar_gaps(conn, days=10)

    assert result["missing_rows"] == 3  # 仅 sh.600000 的 11-06/09/10 全缺
    assert result["stocks_with_gaps"] == 1
    assert result["top"][0]["code"] == "sh.600000"
    assert result["top"][0]["missing_count"] == 3


def test_bad_close_is_not_counted_as_missing(conn):
    _bar(conn, "sh.600000", "2026-11-06")
    _bar(conn, "sh.600000", "2026-11-09", close=None, status=1, volume=1000)
    _bar(conn, "sh.600000", "2026-11-10")
    _bar(conn, "sh.600001", "2026-11-09")
    _bar(conn, "sh.600001", "2026-11-10")
    conn.commit()

    result = audit_bar_gaps(conn, days=10)

    top = result["top"][0]
    assert top["missing_count"] == 0
    assert top["bad_count"] == 1
    assert top["bad_sample"] == ["2026-11-09"]
    assert result["bad_rows"] == 1
    assert result["complete"] is False


def test_complete_when_all_expected_rows_are_valid(conn):
    for date in ("2026-11-06", "2026-11-09", "2026-11-10"):
        _bar(conn, "sh.600000", date)
    for date in ("2026-11-09", "2026-11-10"):
        _bar(conn, "sh.600001", date)
    conn.commit()

    result = audit_bar_gaps(conn, days=10)

    assert result["complete"] is True
    assert result["missing_rows"] == 0
    assert result["bad_rows"] == 0
    assert result["top"] == []