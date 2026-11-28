"""不可变决策尝试、规范哈希和推荐订单关联测试。"""
import hashlib
import sqlite3

import pytest

from backend.db import SCHEMA
from backend.pipeline import _save_picks
from backend.runtime.provenance import record_decision_attempt, sha256_json
from backend.simulation.broker import create_order


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    yield c
    c.close()


def attempt_values(**overrides):
    values = {
        "run_date": "2026-11-10",
        "rule_version": "v1",
        "model": "test-model",
        "prompt_version": "pick-v3",
        "schema_version": "3",
        "ai_temperature": 0.3,
        "screen": {"run_date": "2026-11-10", "candidates": []},
        "input": {"candidates": [], "news": []},
        "raw_output": {"picks": []},
        "status": "ok",
        "error": "",
    }
    values.update(overrides)
    return values


def test_retry_appends_attempt_and_preserves_first(conn):
    first = record_decision_attempt(
        conn, attempt_values(status="failed", raw_output="{bad", error="AI 断开"))
    first_row = dict(conn.execute(
        "SELECT * FROM decision_attempts WHERE id=?", (first,)).fetchone())
    second = record_decision_attempt(
        conn, attempt_values(status="ok", raw_output={"picks": []}))

    assert second != first
    assert conn.execute("SELECT COUNT(*) FROM decision_attempts").fetchone()[0] == 2
    assert conn.execute(
        "SELECT attempt_no FROM decision_attempts WHERE id=?", (first,)).fetchone()[0] == 1
    assert conn.execute(
        "SELECT attempt_no FROM decision_attempts WHERE id=?", (second,)).fetchone()[0] == 2
    assert dict(conn.execute(
        "SELECT * FROM decision_attempts WHERE id=?", (first,)).fetchone()) == first_row
    assert first_row["raw_output"] == "{bad"
    assert first_row["error"] == "AI 断开"


def test_sha256_json_is_canonical_utf8():
    value = {"b": "中文", "a": 1}
    expected = hashlib.sha256(
        '{"a":1,"b":"中文"}'.encode("utf-8")).hexdigest()
    assert sha256_json(value) == expected
    assert sha256_json({"a": 1, "b": "中文"}) == expected


def test_record_attempt_requires_core_fields(conn):
    with pytest.raises(ValueError, match="run_date"):
        record_decision_attempt(conn, {"status": "failed"})


def test_save_picks_refreshes_all_projection_fields(conn):
    base = {
        "code": "sh.600000", "name": "浦发", "action": "watch",
        "ref_price": 10.0, "ref_price_time": "2026-11-10",
        "reason": "旧理由", "bull_logic": "旧逻辑", "bear_risks": "旧风险",
        "horizon": "1-5日", "buy_trigger": "旧触发", "invalid_condition": "旧失效",
        "edge_vs_peers": "旧优势", "potential_level": "medium",
        "suggested_weight": 0.0,
    }
    _save_picks(conn, "2026-11-10", {"picks": [base]}, "m", "ok")
    changed = dict(base, action="buy_candidate", reason="新理由", suggested_weight=0.1)
    _save_picks(conn, "2026-11-10", {"picks": [changed]}, "m", "ok")

    row = conn.execute("SELECT * FROM picks").fetchone()
    assert row["action"] == "buy_candidate"
    assert row["reason"] == "新理由"
    assert row["suggested_weight"] == 0.1


def test_create_order_can_link_pick_without_committing(conn):
    conn.execute(
        "INSERT INTO picks(id,run_date,code,name,action,created_at) "
        "VALUES (7,'2026-11-10','sh.600000','浦发','buy_candidate','now')")
    conn.commit()

    order_id = create_order(
        conn, "2026-11-10", "sh.600000", "浦发", "buy", 0.1, 1000, 10.0,
        "推荐", pick_id=7, commit=False)
    assert conn.execute(
        "SELECT pick_id FROM orders WHERE id=?", (order_id,)).fetchone()[0] == 7

    conn.rollback()
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
