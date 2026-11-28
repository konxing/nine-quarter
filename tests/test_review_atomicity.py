"""复盘副作用原子性与精确推荐归因测试。"""
import sqlite3

import pytest

from backend.db import SCHEMA
from backend.review import review_pipeline
from backend.review.review_pipeline import run_review
from backend.simulation.account import ensure_account
from backend.simulation.broker import create_order


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    ensure_account(c, 100000)
    c.execute(
        "INSERT INTO stocks(code,code_num,name,industry,type,status,updated_at) "
        "VALUES ('sh.600000','600000','浦发','银行','1','1','now')")
    c.execute(
        "INSERT INTO daily_decisions(run_date,ai_status,created_at) "
        "VALUES ('2026-11-06','ok','now')")
    c.execute(
        "INSERT INTO picks(id,run_date,code,name,action,ref_price,created_at) "
        "VALUES (1,'2026-11-06','sh.600000','浦发','buy_candidate',10.0,'now')")
    buy = create_order(c, "2026-11-06", "sh.600000", "浦发", "buy", 0.1,
                       1000, 10.0, "推荐", pick_id=1)
    c.execute(
        "INSERT INTO trades(order_id,code,side,trade_date,price,shares,amount,"
        "commission,stamp_tax,transfer_fee,created_at) "
        "VALUES (?,'sh.600000','buy','2026-11-06',10.0,1000,10000,5,0,0.1,'now')",
        (buy,))
    c.execute(
        "INSERT INTO position_lots(code,buy_date,shares,cost_amount) "
        "VALUES ('sh.600000','2026-11-06',1000,10005.1)")
    c.execute(
        "INSERT INTO daily_bars(code,date,close,trade_status) "
        "VALUES ('sh.600000','2026-11-09',11.0,1)")
    c.execute("INSERT INTO index_bars(code,date,close) VALUES ('sh.000300','2026-11-09',4000)")
    c.commit()
    yield c
    c.close()


class Stub:
    def __init__(self, output):
        self.output = output

    def chat_json(self, system, user, retries=1):
        return self.output


REVIEW = {
    "summary": "推荐后上涨",
    "correct_judgments": ["方向正确"],
    "mistakes": [],
    "uncertain": [],
    "improvements": [{"category": "仓位", "content": "保持保守"}],
    "position_advice": [
        {"code": "sh.600000", "action": "sell", "reason": "止盈"}],
}


def test_review_side_effect_failure_rolls_back_everything(conn, monkeypatch, tmp_path):
    def fail_after_decision_insert(*args, **kwargs):
        raise RuntimeError("卖单创建故障")

    monkeypatch.setattr(review_pipeline, "create_order", fail_after_decision_insert)

    with pytest.raises(RuntimeError, match="卖单创建故障"):
        run_review(conn, Stub(REVIEW), "2026-11-09", "2026-11-06", tmp_path)

    assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM review_attempts").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM position_decisions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM orders WHERE side='sell'").fetchone()[0] == 0


def test_successful_review_saves_attempt_and_exact_account_view(conn, tmp_path):
    result = run_review(conn, Stub(REVIEW), "2026-11-09", "2026-11-06", tmp_path)

    assert result["ai_status"] == "ok"
    attempt = conn.execute("SELECT * FROM review_attempts").fetchone()
    assert attempt["status"] == "ok"
    assert attempt["side_effects_status"] == "done"
    assert len(attempt["input_sha256"]) == 64
    review = conn.execute("SELECT * FROM reviews").fetchone()
    assert review["ai_status"] == "ok"
    assert conn.execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM position_decisions").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM orders WHERE side='sell'").fetchone()[0] == 1
    assert "账户口径" in result["report_md"]


def test_missing_holding_advice_marks_ai_failed_without_partial_orders(conn, tmp_path):
    incomplete = dict(REVIEW, position_advice=[])

    result = run_review(conn, Stub(incomplete), "2026-11-09", "2026-11-06", tmp_path)

    assert result["ai_status"] == "failed"
    assert conn.execute("SELECT ai_status FROM reviews").fetchone()[0] == "failed"
    assert conn.execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM position_decisions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM orders WHERE side='sell'").fetchone()[0] == 0


def test_inexact_legacy_holdings_block_ai_trading_advice(conn, tmp_path):
    conn.execute("DELETE FROM trades")
    conn.commit()

    result = run_review(conn, Stub(REVIEW), "2026-11-09", "2026-11-06", tmp_path)

    assert result["ai_status"] == "failed"
    assert "旧数据" in result["report_md"]
    assert conn.execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM orders WHERE side='sell'").fetchone()[0] == 0


def test_foreign_holding_advice_marks_ai_failed(conn, tmp_path):
    foreign = dict(REVIEW, position_advice=[
        {"code": "sz.999999", "action": "sell", "reason": "非持仓"}])

    result = run_review(conn, Stub(foreign), "2026-11-09", "2026-11-06", tmp_path)

    assert result["ai_status"] == "failed"
    assert conn.execute("SELECT COUNT(*) FROM orders WHERE side='sell'").fetchone()[0] == 0
