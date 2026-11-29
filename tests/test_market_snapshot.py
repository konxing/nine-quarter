"""全市场快照：东方财富列映射、代码归一、去伪值与只更新既有股票。

全部使用合成 DataFrame 与内存库，绝不触网。
"""
from __future__ import annotations

import sqlite3

import pandas as pd
import pytest

from backend.data_sources.akshare_source import rows_from_market_snapshot
from backend.data_sources.info import update_market_caps
from backend.db import SCHEMA


def fake_spot_dataframe(columns: dict) -> pd.DataFrame:
    """按列字典构造东方财富实时行情 DataFrame（缺失列由解析器安全跳过）。"""
    return pd.DataFrame(columns)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    c.executemany(
        "INSERT INTO stocks(code,code_num,name,industry,type,status,updated_at) "
        "VALUES (?,?,?,?,'1','1','now')",
        [("sh.600000", "600000", "浦发银行", "银行"),
         ("sz.000001", "000001", "平安银行", "银行"),
         ("sh.600001", "600001", "邯郸钢铁", "")])
    c.commit()
    yield c
    c.close()


class TestRowsFromSnapshot:
    def test_market_snapshot_maps_eastmoney_columns(self):
        df = fake_spot_dataframe({
            "代码": ["600000"], "名称": ["浦发银行"],
            "总市值": [1000000000], "流通市值": [900000000]})
        rows = rows_from_market_snapshot(df)
        assert rows == [{"code": "sh.600000", "name": "浦发银行",
                         "total_mv": 1000000000.0,
                         "circulating_mv": 900000000.0}]

    def test_normalizes_shanghai_shenzhen_and_skips_unsupported(self):
        df = fake_spot_dataframe({
            "代码": ["600000", "688001", "900901", "000001", "300750",
                     "830799", "430047", "", "  "],
            "名称": ["浦发", "科创", "B股", "平安", "宁德",
                     "北交", "北交2", "空", "空2"],
            "总市值": [1, 2, 3, 4, 5, 6, 7, 8, 9],
            "流通市值": [1, 2, 3, 4, 5, 6, 7, 8, 9]})
        rows = rows_from_market_snapshot(df)
        assert [r["code"] for r in rows] == [
            "sh.600000", "sh.688001", "sh.900901", "sz.000001", "sz.300750"]

    def test_numeric_and_padded_codes_are_normalized(self):
        df = fake_spot_dataframe({
            "代码": [600000, 600001.0, "000001"],
            "名称": ["整数", "浮点", "字符串"],
            "总市值": [1, 2, 3], "流通市值": [1, 2, 3]})
        assert [r["code"] for r in rows_from_market_snapshot(df)] == [
            "sh.600000", "sh.600001", "sz.000001"]

    def test_malformed_cap_fields_are_none_not_fabricated(self):
        df = fake_spot_dataframe({
            "代码": ["600000", "000001", "600001"],
            "名称": ["空值", "破折号", "非法"],
            "总市值": [None, "--", "not-a-number"],
            "流通市值": [float("nan"), None, "-"]})
        rows = rows_from_market_snapshot(df)
        assert [r["total_mv"] for r in rows] == [None, None, None]
        assert [r["circulating_mv"] for r in rows] == [None, None, None]

    def test_missing_name_or_columns_does_not_invent_values(self):
        df = fake_spot_dataframe({"代码": ["600000"]})
        rows = rows_from_market_snapshot(df)
        assert rows == [{"code": "sh.600000", "name": "",
                         "total_mv": None, "circulating_mv": None}]

    def test_blank_code_rows_are_skipped(self):
        df = fake_spot_dataframe({"代码": [None, "", "sz.000001"],
                                  "名称": ["", "", "平安"],
                                  "总市值": [1, 2, 3]})
        assert [r["code"] for r in rows_from_market_snapshot(df)] == ["sz.000001"]


class TestUpdateMarketCaps:
    def test_updates_existing_rows_only_and_reports_counts(self, conn):
        stats = update_market_caps(conn, [
            {"code": "sh.600000", "name": "浦发银行",
             "total_mv": 336388966830.0, "circulating_mv": 1.0},
            {"code": "sz.000001", "name": "平安银行", "total_mv": 200.0},
            {"code": "sh.600099", "name": "未入库", "total_mv": 300.0},
        ])
        assert stats["matched"] == 2
        assert stats["updated"] == 2
        assert stats["unmatched"] == 1
        assert stats["unmatched_codes"] == ["sh.600099"]
        assert conn.execute(
            "SELECT total_mv FROM stocks WHERE code='sh.600000'").fetchone()[0] == \
            pytest.approx(336388966830.0)
        assert conn.execute(
            "SELECT total_mv FROM stocks WHERE code='sz.000001'").fetchone()[0] == \
            pytest.approx(200.0)
        # 不存在的代码绝不插入
        assert conn.execute(
            "SELECT COUNT(*) FROM stocks WHERE code='sh.600099'").fetchone()[0] == 0

    def test_circulating_mv_is_not_persisted_because_schema_has_no_column(self, conn):
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(stocks)")}
        assert "circulating_mv" not in columns
        update_market_caps(conn, [{"code": "sh.600000", "name": "浦发",
                                   "total_mv": 10.0, "circulating_mv": 9.0}])
        assert conn.execute(
            "SELECT total_mv FROM stocks WHERE code='sh.600000'").fetchone()[0] == 10.0

    def test_none_market_values_never_overwrite_real_values(self, conn):
        conn.execute("UPDATE stocks SET total_mv=123.0 WHERE code='sh.600000'")
        conn.commit()
        stats = update_market_caps(conn, [
            {"code": "sh.600000", "name": "浦发", "total_mv": None,
             "circulating_mv": None}])
        assert stats["updated"] == 0
        assert conn.execute(
            "SELECT total_mv FROM stocks WHERE code='sh.600000'").fetchone()[0] == 123.0

    def test_empty_rows_is_a_noop(self, conn):
        stats = update_market_caps(conn, [])
        assert stats == {"total": 0, "matched": 0, "updated": 0,
                         "unmatched": 0, "unmatched_codes": [],
                         "skipped": 0}
