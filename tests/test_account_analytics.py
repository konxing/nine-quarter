"""账户分析 API：成本收益、真实买入记录与 AI 唤醒状态。"""
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import api
from backend.config import settings
from backend.db import connect, init_db


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "account-analytics.db"
    monkeypatch.setenv("DB_PATH", str(path))
    init_db(path)
    conn = connect(path)
    conn.executescript("""
        INSERT INTO account(id,initial_capital,cash,realized_pnl,updated_at)
            VALUES (1,100000,90000,0,'2026-11-29 12:00:00');
        INSERT INTO stocks(code,code_num,name,industry,type,status,updated_at)
            VALUES ('sh.600000','600000','浦发银行','银行','1','1','now');
        INSERT INTO position_lots(code,buy_date,shares,cost_amount)
            VALUES ('sh.600000','2026-11-06',1000,10000);
    """)
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def client(db_path):
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def frozen_now(monkeypatch):
    fixed = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return fixed.replace(tzinfo=None)
            return fixed.astimezone(tz)

    monkeypatch.setattr(api, "datetime", FrozenDateTime)
    return fixed


def seed_filled_buy_order(
    client,
    *,
    code="sh.600000",
    reason="AI：放量突破",
    price=10.0,
    order_id=None,
    decision_date="2026-11-05",
    filled_date="2026-11-06",
    status="filled",
    side="buy",
    shares=1000,
):
    conn = connect(settings.db_path)
    try:
        values = (
            decision_date, code, "浦发银行", side, status, shares,
            price if status == "filled" else 0,
            filled_date if status == "filled" else "",
            price if status == "filled" else 0,
            shares if status == "filled" else 0,
            reason, "2026-11-29 12:00:00", "2026-11-29 12:00:00",
        )
        if order_id is None:
            cur = conn.execute(
                "INSERT INTO orders(decision_date,code,name,side,status,planned_shares,"
                "ref_price,filled_date,filled_price,filled_shares,reason,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
            order_id = cur.lastrowid
        else:
            conn.execute(
                "INSERT INTO orders(id,decision_date,code,name,side,status,planned_shares,"
                "ref_price,filled_date,filled_price,filled_shares,reason,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (order_id, *values))
        if status == "filled":
            conn.execute(
                "INSERT INTO trades(order_id,code,side,trade_date,price,shares,amount,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (order_id, code, side, filled_date or decision_date,
                 price, shares, price * shares, "2026-11-29 12:00:00"))
        conn.commit()
        return order_id
    finally:
        conn.close()


def seed_current_price(client, *, code="sh.600000", price=11.0, date="2026-11-29"):
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_bars(code,date,close,trade_status) VALUES (?,?,?,1) "
            "ON CONFLICT(code,date) DO UPDATE SET close=excluded.close",
            (code, date, price))
        conn.commit()
    finally:
        conn.close()


def seed_wakeup(client, *, scheduled_at, status="pending", order_id=None, source="review"):
    conn = connect(settings.db_path)
    try:
        values = (scheduled_at, status, source, "复盘后唤醒", "",
                  "2026-11-29 12:00:00", "2026-11-29 12:00:00" if status == "completed" else "")
        if order_id is None:
            cur = conn.execute(
                "INSERT INTO ai_wakeups(scheduled_at,status,source,reason,last_error,"
                "created_at,completed_at) VALUES (?,?,?,?,?,?,?)", values)
            order_id = cur.lastrowid
        else:
            conn.execute(
                "INSERT INTO ai_wakeups(id,scheduled_at,status,source,reason,last_error,"
                "created_at,completed_at) VALUES (?,?,?,?,?,?,?,?)", (order_id, *values))
        conn.commit()
        return order_id
    finally:
        conn.close()


def seed_review(client, *, run_at, status="ok", order_id=None, wakeup_id=1):
    conn = connect(settings.db_path)
    try:
        values = (wakeup_id, run_at, "scheduled", '{"account":{}}', "input-hash",
                  '{"actions":[]}', "output-hash", status, "", "",
                  "2026-11-29 12:00:00")
        if order_id is None:
            cur = conn.execute(
                "INSERT INTO ai_review_runs(wakeup_id,run_at,trigger,input_json,input_sha256,"
                "raw_output,output_sha256,status,error,next_review_at,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)", values)
            order_id = cur.lastrowid
        else:
            conn.execute(
                "INSERT INTO ai_review_runs(id,wakeup_id,run_at,trigger,input_json,input_sha256,"
                "raw_output,output_sha256,status,error,next_review_at,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (order_id, *values))
        conn.commit()
        return order_id
    finally:
        conn.close()


def test_account_position_includes_cost_return_and_buy_reason(client):
    order_id = seed_filled_buy_order(client, reason="AI：放量突破", price=10.0)
    seed_current_price(client, price=11.0)

    position = client.get("/api/account").json()["positions"][0]

    assert position["cost_amount"] == 10000
    assert position["unrealized_pct"] == pytest.approx(0.1)
    assert position["last_buy_date"] == "2026-11-06"
    assert position["last_buy_price"] == 10.0
    assert position["last_buy_reason"] == "AI：放量突破"
    assert position["last_buy_order_id"] == order_id == 1


def test_account_position_selects_latest_filled_buy_by_fill_date_then_id(client):
    seed_filled_buy_order(client, order_id=1, decision_date="2026-11-20",
                          filled_date="2026-11-06", reason="较早成交", price=9.0)
    seed_filled_buy_order(client, order_id=2, decision_date="2026-11-01",
                          filled_date="2026-11-09", reason="较晚成交", price=10.0)
    seed_filled_buy_order(client, order_id=3, decision_date="2026-11-02",
                          filled_date="2026-11-09", reason="同日后插入", price=11.0)
    seed_filled_buy_order(client, order_id=4, decision_date="2026-11-10",
                          filled_date="2026-11-10", reason="未成交", status="pending")
    seed_filled_buy_order(client, order_id=5, decision_date="2026-11-11",
                          filled_date="2026-11-11", reason="卖出", side="sell")

    position = client.get("/api/account").json()["positions"][0]

    assert position["last_buy_order_id"] == 3
    assert position["last_buy_date"] == "2026-11-09"
    assert position["last_buy_price"] == 11.0
    assert position["last_buy_reason"] == "同日后插入"


def test_account_position_uses_decision_date_for_legacy_empty_fill_date(client):
    seed_filled_buy_order(client, order_id=1, decision_date="2026-11-08",
                          filled_date="", reason="旧批次")
    seed_filled_buy_order(client, order_id=2, decision_date="2026-11-09",
                          filled_date="", reason="较新旧批次", price=12.0)

    position = client.get("/api/account").json()["positions"][0]

    assert position["last_buy_order_id"] == 2
    assert position["last_buy_date"] == "2026-11-09"
    assert position["last_buy_price"] == 12.0
    assert position["last_buy_reason"] == "较新旧批次"


@pytest.mark.parametrize("reason", ["", None], ids=["empty", "null"])
def test_account_position_does_not_invent_missing_legacy_reason(client, reason):
    seed_filled_buy_order(client, reason=reason)

    position = client.get("/api/account").json()["positions"][0]

    assert position["last_buy_order_id"] == 1
    assert position["last_buy_reason"] is None


def test_account_old_position_has_null_buy_analytics_without_fabricating_reason(client):
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO picks(run_date,code,name,action,ref_price,reason,created_at) "
            "VALUES ('2026-11-09','sh.600000','浦发银行','buy_candidate',10,'候选理由','now')")
        conn.execute(
            "INSERT INTO position_decisions(decision_date,code,name,action,reason,created_at) "
            "VALUES ('2026-11-09','sh.600000','浦发银行','hold','持仓判断','now')")
        conn.commit()
    finally:
        conn.close()

    position = client.get("/api/account").json()["positions"][0]

    assert position["cost_amount"] == 10000
    assert position["unrealized_pct"] is None
    assert position["latest_price"] is None
    assert position["valuation_available"] is False
    assert position["market_value"] is None
    assert position["unrealized_pnl"] is None
    assert position["weight"] is None
    assert position["last_buy_date"] is None
    assert position["last_buy_price"] is None
    assert position["last_buy_reason"] is None
    assert position["last_buy_order_id"] is None
    assert position["ai_advice"]["reason"] == "持仓判断"


@pytest.mark.parametrize("missing", [False, True], ids=["zero", "missing"])
def test_account_position_return_is_null_for_zero_or_missing_cost(client, missing):
    conn = connect(settings.db_path)
    try:
        if missing:
            # 表重建放在事务中，避免测试中途留下半迁移状态。
            conn.execute("BEGIN")
            conn.execute("ALTER TABLE position_lots RENAME TO position_lots_legacy")
            conn.execute(
                "CREATE TABLE position_lots(id INTEGER PRIMARY KEY AUTOINCREMENT,code TEXT NOT NULL,"
                "buy_date TEXT NOT NULL,shares INTEGER NOT NULL,cost_amount REAL)")
            conn.execute(
                "INSERT INTO position_lots(id,code,buy_date,shares,cost_amount) "
                "SELECT id,code,buy_date,shares,cost_amount FROM position_lots_legacy")
            conn.execute("DROP TABLE position_lots_legacy")
        conn.execute("UPDATE position_lots SET cost_amount=?", (None if missing else 0,))
        conn.commit()
    finally:
        conn.close()
    seed_current_price(client, price=11.0)

    position = client.get("/api/account").json()["positions"][0]

    assert position["cost_amount"] == 0
    assert position["avg_cost"] == 0
    assert position["unrealized_pnl"] == 11000
    assert position["unrealized_pct"] is None


def test_account_position_prefers_newer_intraday_quote(client):
    seed_current_price(client, price=11.0, date="2026-11-29")
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO quote_marks(code,trade_date,price,captured_at,source) "
            "VALUES ('sh.600000','2026-11-30',12.0,'2026-11-30T09:35:00+08:00',"
            "'akshare_realtime')")
        conn.commit()
    finally:
        conn.close()

    position = client.get("/api/account").json()["positions"][0]

    assert position["latest_price"] == 12.0
    assert position["price_date"] == "2026-11-30"
    assert position["price_source"] == "realtime_snapshot"
    assert position["price_time"] == "2026-11-30T09:35:00+08:00"
    assert position["market_value"] == 12000


def test_account_position_uses_official_close_when_quote_is_same_day(client):
    seed_current_price(client, price=11.0, date="2026-11-29")
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO quote_marks(code,trade_date,price,captured_at,source) "
            "VALUES ('sh.600000','2026-11-29',12.0,'2026-11-29T09:35:00+08:00',"
            "'akshare_realtime')")
        conn.commit()
    finally:
        conn.close()

    position = client.get("/api/account").json()["positions"][0]

    assert position["latest_price"] == 11.0
    assert position["price_source"] == "daily_close"
    assert position["price_time"] is None


def test_account_next_wake_is_earliest_pending_strictly_future_valid_time(client, frozen_now):
    seed_wakeup(client, order_id=1, scheduled_at="2026-11-29T11:00:00+00:00")
    seed_wakeup(client, order_id=2, scheduled_at="2026-11-29T12:00:00+00:00")
    seed_wakeup(client, order_id=3, scheduled_at="2026-11-29T12:01:00+00:00", status="completed")
    seed_wakeup(client, order_id=4, scheduled_at="not-a-timestamp")
    seed_wakeup(client, order_id=5, scheduled_at="2026-11-29T20:30:00+08:00", source="ai_review")
    seed_wakeup(client, order_id=6, scheduled_at="2026-11-29T12:45:00+00:00")

    wakeup = client.get("/api/account").json()["next_ai_wakeup"]

    assert wakeup == {
        "id": 5,
        "scheduled_at": "2026-11-29T20:30:00+08:00",
        "status": "pending",
        "source": "ai_review",
        "reason": "复盘后唤醒",
        "last_error": "",
        "created_at": "2026-11-29 12:00:00",
        "completed_at": "",
    }


def test_account_latest_review_is_newest_valid_run_time_then_id(client):
    seed_review(client, order_id=1, run_at="2026-11-29T20:30:00+08:00", status="ok")
    seed_review(client, order_id=2, run_at="2026-11-29T12:00:00Z", status="failed")
    seed_review(client, order_id=3, run_at="2026-11-29T12:30:00Z", status="ok")
    seed_review(client, order_id=4, run_at="malformed", status="ok")
    seed_review(client, order_id=5, run_at="2026-11-29T19:00:00+08:00", status="failed")

    review = client.get("/api/account").json()["latest_ai_review"]

    assert review == {
        "id": 3,
        "wakeup_id": 1,
        "run_at": "2026-11-29T12:30:00Z",
        "trigger": "scheduled",
        "raw_output": '{"actions":[]}',
        "status": "ok",
        "error": "",
        "next_review_at": "",
        "created_at": "2026-11-29 12:00:00",
    }


def test_account_ai_analytics_are_null_when_no_rows_exist(client):
    data = client.get("/api/account").json()

    assert data["next_ai_wakeup"] is None
    assert data["latest_ai_review"] is None


def test_account_ignores_malformed_ai_timestamps_without_crashing(client, frozen_now):
    seed_wakeup(client, order_id=1, scheduled_at="not-a-timestamp")
    seed_wakeup(client, order_id=2, scheduled_at="2026-11-29T13:00:00+00:00", status="completed")
    seed_review(client, order_id=1, run_at="not-a-timestamp")

    response = client.get("/api/account")

    assert response.status_code == 200
    assert response.json()["next_ai_wakeup"] is None
    assert response.json()["latest_ai_review"] is None


def test_account_live_valuation_replaces_same_day_stale_snapshot(client):
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO account_daily(date,cash,market_value,total_assets,unrealized_pnl,"
            "realized_pnl,cum_return,peak_assets,max_drawdown) "
            "VALUES ('2026-11-10',90000,10000,100000,0,0,0,100000,0)")
        conn.commit()
    finally:
        conn.close()
    seed_current_price(client, price=11.0, date="2026-11-10")

    data = client.get("/api/account").json()

    assert len(data["snapshots"]) == 1
    live = data["snapshots"][0]
    assert (live["date"], live["is_live"]) == ("2026-11-10", True)
    assert live["market_value"] == 11000
    assert live["total_assets"] == 101000
    assert live["unrealized_pnl"] == 1000
    assert live["cum_return"] == pytest.approx(0.01)
    assert live["peak_assets"] == 101000
    assert data["positions"][0]["weight"] == pytest.approx(11000 / 101000, abs=1e-4)


def test_account_summary_tracks_latest_price_changes(client):
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO account_daily(date,cash,market_value,total_assets,unrealized_pnl,"
            "realized_pnl,cum_return,peak_assets,max_drawdown) "
            "VALUES ('2026-11-10',90000,10000,100000,0,0,0,100000,0)")
        conn.commit()
    finally:
        conn.close()
    seed_current_price(client, price=11.0, date="2026-11-10")
    first = client.get("/api/account").json()["snapshots"][0]
    assert first["total_assets"] == 101000

    seed_current_price(client, price=12.0, date="2026-11-10")
    second = client.get("/api/account").json()["snapshots"][0]

    assert second["total_assets"] == 102000
    assert second["unrealized_pnl"] == 2000
    assert second["cum_return"] == pytest.approx(0.02)


def test_account_preserves_existing_response_and_descending_snapshots(client):
    conn = connect(settings.db_path)
    try:
        conn.executemany(
            "INSERT INTO account_daily(date,cash,market_value,total_assets,unrealized_pnl,"
            "realized_pnl,cum_return,peak_assets,max_drawdown) VALUES (?,?,?,?,?,?,?,?,?)",
            [
                ("2026-11-09", 90000, 11000, 101000, 1000, 0, 0.01, 101000, 0),
                ("2026-11-10", 89000, 12000, 101000, 2000, 0, 0.01, 101000, 0),
            ])
        conn.commit()
    finally:
        conn.close()
    seed_current_price(client, price=11.0)
    seed_filled_buy_order(client, reason="真实买入", price=10.0)

    data = client.get("/api/account").json()

    assert set(data) == {"account", "snapshots", "positions", "next_ai_wakeup", "latest_ai_review"}
    assert data["account"] == {
        "id": 1,
        "initial_capital": 100000,
        "cash": 90000,
        "realized_pnl": 0,
        "updated_at": "2026-11-29 12:00:00",
    }
    assert [snapshot["date"] for snapshot in data["snapshots"]] == [
        "2026-11-29", "2026-11-10", "2026-11-09"]
    live = data["snapshots"][0]
    assert live["is_live"] is True
    assert live["total_assets"] == 101000
    assert live["unrealized_pnl"] == 1000
    assert live["cum_return"] == pytest.approx(0.01)
    position = data["positions"][0]
    assert {
        "code", "name", "industry", "shares", "avg_cost", "latest_price", "price_date",
        "market_value", "unrealized_pnl", "weight", "ai_advice",
    } <= set(position)
    assert position["code"] == "sh.600000"
    assert position["name"] == "浦发银行"
    assert position["industry"] == "银行"
    assert position["shares"] == 1000
    assert position["avg_cost"] == 10.0
    assert position["latest_price"] == 11.0
    assert position["price_date"] == "2026-11-29"
    assert position["market_value"] == 11000
    assert position["unrealized_pnl"] == 1000
    assert position["weight"] == pytest.approx(11000 / 101000, abs=0.0001)
    assert position["ai_advice"] is None


def test_asset_summary_uses_current_holdings_when_latest_saved_date_is_newer(client):
    """回归：持仓价早于账户快照日期时，旧版错误地完全跳过当前估值。"""
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO account_daily(date,cash,market_value,total_assets,unrealized_pnl,"
            "realized_pnl,cum_return,peak_assets,max_drawdown) "
            "VALUES ('2026-12-05',90000,30000,120000,20000,0,0.2,120000,0)")
        conn.commit()
    finally:
        conn.close()
    seed_current_price(client, date="2026-11-29", price=11.0)

    data = client.get("/api/account").json()
    live = data["snapshots"][0]
    assert live["is_live"] is True
    assert live["date"] == "2026-12-05"
    assert live["total_assets"] == 101000
    assert live["cash"] + live["market_value"] == live["total_assets"]
    assert live["unrealized_pnl"] == 1000
    assert live["valuation_price_date"] == "2026-11-29"
    assert data["positions"][0]["market_value"] == 11000
    assert data["positions"][0]["weight"] == pytest.approx(11000 / 101000, abs=1e-4)


def test_fully_sold_account_does_not_keep_old_market_value(client):
    """回归：空仓时现金一致不代表旧快照的市值已经清零。"""
    conn = connect(settings.db_path)
    try:
        conn.execute("DELETE FROM position_lots")
        conn.execute("UPDATE account SET cash=110000,realized_pnl=10000 WHERE id=1")
        conn.execute(
            "INSERT INTO account_daily(date,cash,market_value,total_assets,unrealized_pnl,"
            "realized_pnl,cum_return,peak_assets,max_drawdown) "
            "VALUES ('2026-12-05',110000,5000,115000,5000,10000,0.15,115000,0)")
        conn.commit()
    finally:
        conn.close()
    data = client.get("/api/account").json()
    assert data["positions"] == []
    assert data["snapshots"][0]["is_live"] is True
    assert data["snapshots"][0]["market_value"] == 0
    assert data["snapshots"][0]["total_assets"] == 110000
    assert data["snapshots"][0]["unrealized_pnl"] == 0
