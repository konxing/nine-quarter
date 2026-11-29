# nine-quarter V3.1 Incremental Build, Account Curves, and AI Wake-up Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make repeated builds incremental, expose account/position performance and buy reasons, and let AI schedule real-time wake-ups that can buy, reduce, sell, or hold under existing risk controls.

**Architecture:** Keep FastAPI, SQLite WAL, Next.js, and the Tkinter EXE. Add a hash-based build coordinator, an account analytics projection, and an append-only AI wake-up/review runtime with timestamped orders and trades.

**Tech Stack:** Python 3.12, FastAPI, SQLite, APScheduler, pytest, Next.js 15, React 19, TypeScript, Tkinter, PyInstaller.

**Spec:** `docs/superpowers/specs/2026-11-29-v3-1-ai-autonomy-design.md`

## Global Constraints

- No real securities account or live trading.
- Never use prices or news later than the decision time.
- Never fabricate a fill, AI action, price, buy reason, or successful verification.
- Existing V4 databases are backed up before migration to schema V5.
- Existing API fields remain compatible; new fields are additive.
- AI wake-ups may buy only from the current candidate pool and may sell/reduce only current holdings.
- Same-day fills require a reliable `trade_at > decision_at`; otherwise the order remains pending.
- Existing position, cash, lot, T+1, limit, suspension, and fee rules remain enforced.
- Windows startup remains `build.bat` followed by `nine-quarter.exe`.
- The 09:35 morning job processes pending orders and refreshes market caps/industries; full stock selection remains after close.
- Batch files remain ASCII-only.
- Every task follows red-green-refactor and ends with a focused commit.

## File Structure

- `backend/migrations.py`: V5 columns, tables, indexes, and backup migration.
- `scripts/incremental_build.py`: input fingerprints, skip/run decisions, command execution.
- `backend/api.py`: account cost/return/buy-reason and AI wake-up projections.
- `frontend/app/portfolio/page.tsx`: chart selector, position return/reason, wake-up card.
- `backend/simulation/broker.py`: timestamped order creation and same-day execution guard.
- `backend/ai_analysis/wakeup.py`: schedule parsing, action validation, wake-up execution.
- `backend/scheduler/jobs.py`: minute polling, due wake-up dispatch, and market-open morning automation.
- `backend/data_sources/akshare_source.py`: batch market snapshot normalization.
- `backend/data_sources/info.py`: market-cap and missing-industry refresh.
- `backend/review/review_pipeline.py`: create the next AI wake-up after a successful review.
- `tests/test_incremental_build.py`, `tests/test_account_analytics.py`, `tests/test_broker_timestamps.py`, `tests/test_wakeup.py`, `tests/test_market_open.py`, `tests/test_market_snapshot.py`: focused regression coverage.

---

### Task 1: Schema V5 and Release Version 3.1.0

**Files:**
- Modify: `VERSION`, `backend/migrations.py`, `backend/db.py`, `frontend/package.json`, `frontend/package-lock.json`
- Modify: `tests/test_migrations.py`, `tests/test_api.py`, `tests/test_launcher_packaging.py`
- Create: `tests/test_v5_migration.py`

**Interfaces:**
- Produces: `SCHEMA_VERSION = 5`, `orders.decision_at`, `trades.trade_at`, `ai_wakeups`, `ai_review_runs`.
- Consumed by every later task.

- [ ] **Step 1: Write failing V5 migration and version tests**

```python
def test_v4_database_upgrades_to_v5(tmp_path):
    db = tmp_path / "nine-quarter.db"
    create_v4_fixture(db)
    init_db(db)
    conn = connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
    assert "decision_at" in columns(conn, "orders")
    assert "trade_at" in columns(conn, "trades")
    assert {"ai_wakeups", "ai_review_runs"} <= tables(conn)
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1
```

Assert `APP_VERSION == "3.1.0"` and health/selfcheck schema version 5.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_v5_migration.py tests/test_migrations.py -q`
Expected: FAIL because schema is still V4 and V5 tables/columns are absent.

- [ ] **Step 3: Implement additive V5 migration**

Add `V5_DDL` with `ai_wakeups` and `ai_review_runs`, set `SCHEMA_VERSION = 5`, append `V5_SCHEMA` in `backend/db.py`, and add `_ensure_column` calls for `orders.decision_at` and `trades.trade_at`. Add indexes on `ai_wakeups(status,scheduled_at)`, `ai_review_runs(wakeup_id,run_at)`, `orders(decision_at)`, and `trades(trade_at)`. Update `VERSION` and frontend package metadata to `3.1.0`.

- [ ] **Step 4: Run migration/API/packaging tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_v5_migration.py tests/test_migrations.py tests/test_api.py tests/test_launcher_packaging.py -q`
Expected: PASS; V4 fixture is preserved in backup and repeated migration is idempotent.

- [ ] **Step 5: Commit**

```bash
git add VERSION backend/migrations.py backend/db.py frontend/package.json frontend/package-lock.json tests/test_v5_migration.py tests/test_migrations.py tests/test_api.py tests/test_launcher_packaging.py
git commit -m "feat: 增加 schema V5 与 AI 唤醒数据模型"
```

---

### Task 2: Incremental Build Coordinator

**Files:**
- Create: `scripts/incremental_build.py`, `tests/test_incremental_build.py`
- Modify: `build.bat`, `.gitignore`

**Interfaces:**
- `fingerprint(paths: list[Path]) -> str`
- `plan_steps(state: dict, hashes: dict, artifacts: dict[str, bool], force: bool = False) -> list[str]`
- `run_build(root: Path, force: bool = False) -> int`
- State file: `.build-state.json`, git-ignored.

- [ ] **Step 1: Write failing skip/invalidation tests**

```python
def test_unchanged_inputs_skip_all_steps(tmp_path):
    state = {"python_deps": "a", "tests": "b", "frontend_deps": "c",
             "frontend_build": "d", "package": "e"}
    hashes = dict(state)
    artifacts = {"venv": True, "next": True, "build_id": True, "exe": True}
    assert plan_steps(state, hashes, artifacts) == []


def test_changed_frontend_source_only_rebuilds_frontend_and_exe(tmp_path):
    state = {"python_deps": "a", "tests": "b", "frontend_deps": "c",
             "frontend_build": "old", "package": "e"}
    hashes = dict(state, frontend_build="new", package="new")
    artifacts = {"venv": True, "next": True, "build_id": True, "exe": True}
    assert plan_steps(state, hashes, artifacts) == ["frontend_build", "package"]
```

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_incremental_build.py -q`
Expected: FAIL because the coordinator does not exist.

- [ ] **Step 3: Implement fingerprinting and step planning**

Hash sorted file contents with SHA-256. Define input groups exactly as the spec. A step runs when its hash differs, its artifact is missing, dependencies are unavailable, or `force=True`. Successful steps update state atomically; failed steps do not. Commands stream output and propagate nonzero exit codes. Use `npm.cmd` on Windows and `sys.executable` for Python steps.

- [ ] **Step 4: Replace repeated build logic in build.bat**

After the existing PowerShell bootstrap, `build.bat` calls:

```bat
".venv\Scripts\python.exe" scripts\incremental_build.py
if errorlevel 1 goto :fail
```

The coordinator creates the venv if missing, installs Python/PyInstaller only when needed, runs tests only when relevant inputs changed, runs `npm ci` only when lock/dependency state changed, runs `npm run build` only when frontend inputs changed, and repackages only when launcher/package inputs changed.

- [ ] **Step 5: Run tests and two consecutive dry builds**

Run: `.venv/Scripts/python.exe -m pytest tests/test_incremental_build.py -q`
Run the coordinator once, then again with unchanged inputs.
Expected: first run performs required work; second run prints skip reasons and does not rerun commands.

- [ ] **Step 6: Commit**

```bash
git add scripts/incremental_build.py tests/test_incremental_build.py build.bat .gitignore
git commit -m "feat: 构建脚本按输入哈希增量执行"
```

---

### Task 3: Account Analytics API

**Files:**
- Modify: `backend/api.py`, `tests/test_api.py`
- Create: `tests/test_account_analytics.py`

**Interfaces:**
- `GET /api/account` keeps existing fields and adds position `cost_amount`, `unrealized_pct`, `last_buy_date`, `last_buy_price`, `last_buy_reason`, `last_buy_order_id`.
- Adds account `next_ai_wakeup` and `latest_ai_review`.
- `unrealized_pct` is a fraction (`0.05` = 5%).

- [ ] **Step 1: Write failing analytics tests**

```python
def test_account_position_includes_cost_return_and_buy_reason(client):
    seed_filled_buy_order(client, code="sh.600000", reason="AI：放量突破", price=10.0)
    seed_current_price(client, code="sh.600000", price=11.0)
    position = client.get("/api/account").json()["positions"][0]
    assert position["cost_amount"] == 10000
    assert position["unrealized_pct"] == pytest.approx(0.1)
    assert position["last_buy_reason"] == "AI：放量突破"
    assert position["last_buy_order_id"] == 1
```

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_account_analytics.py -q`
Expected: new fields are missing.

- [ ] **Step 3: Implement additive account projection**

For each lot, query the latest filled buy order for that code and expose its date, price, reason, and ID. Compute `unrealized_pct = unrealized_pnl / cost_amount` when cost is nonzero. Query the earliest pending future `ai_wakeups` row and latest `ai_review_runs` row; return `None` when absent. Do not fabricate a reason for legacy positions.

- [ ] **Step 4: Run API regression tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_account_analytics.py tests/test_api.py -q`
Expected: PASS and old account fields remain unchanged.

- [ ] **Step 5: Commit**

```bash
git add backend/api.py tests/test_account_analytics.py tests/test_api.py
git commit -m "feat: 账户接口增加持仓收益与买入理由"
```

---

### Task 4: Multi-Curve Portfolio and AI Wake-up Card

**Files:**
- Modify: `frontend/lib/api.ts`, `frontend/app/portfolio/page.tsx`, `frontend/app/globals.css`
- Modify: `frontend/package.json`, `frontend/package-lock.json` only if version metadata changed in Task 1.

**Interfaces:**
- Consumes Task 3 `Position` and `AccountResponse` additions.
- Produces chart keys: `total_assets`, `cash`, `market_value`, `realized_pnl`, `unrealized_pnl`, `max_drawdown`.

- [ ] **Step 1: Add frontend type contract and compile-failing usage**

Extend `Position` and `AccountResponse` with the Task 3 fields. Replace the fixed sparkline with a selector that references all six keys. Add position columns for `cost_amount`, `unrealized_pct`, and `last_buy_reason`. Add an `AIWakeupCard` that consumes `next_ai_wakeup` and `latest_ai_review`.

- [ ] **Step 2: Run frontend build and verify RED**

Run: `cd frontend && npm run build`
Expected: TypeScript fails because the new API fields/types are not yet rendered consistently.

- [ ] **Step 3: Implement selector, reason display, and wake-up card**

Use a responsive SVG line/area chart with a baseline for initial capital where relevant. Keep A-share red-up/green-down colors. Display percentage returns with `fmtPctFraction`. Show `未记录` for absent buy reasons and `暂无唤醒计划` for absent schedules. Do not add controls that have no data source.

- [ ] **Step 4: Run frontend production build**

Run: `cd frontend && npm run build`
Expected: all routes compile and type-check.

- [ ] **Step 5: Commit**

```bash
git add frontend/lib/api.ts frontend/app/portfolio/page.tsx frontend/app/globals.css
git commit -m "feat: 账户页增加多曲线与 AI 买入理由"
```

---

### Task 5: Timestamped Orders and Same-Day Real-Time Fills

**Files:**
- Modify: `backend/simulation/broker.py`, `tests/test_broker.py`
- Create: `tests/test_broker_timestamps.py`

**Interfaces:**
- `create_order(conn, decision_date, code, name, side, target_weight, planned_shares, ref_price, reason, pick_id=None, commit=True, decision_at=None) -> int`
- `_record_trade(conn, order_id, code, side, trade_date, price, shares, costs, price_source="daily_open", trade_at=None) -> None`
- `process_pending_orders` accepts `bar["trade_at"]` for same-day timestamped fills.

- [ ] **Step 1: Write failing timestamp tests**

```python
def test_same_day_fill_requires_quote_after_decision(conn):
    oid = create_order(conn, "2026-11-10", "sh.600000", "测试股", "buy",
                       0.1, 1000, 10.0, "盘中决策", decision_at="2026-11-10T10:00:00+08:00")
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": dict(bar(), trade_at="2026-11-10T10:01:00+08:00")})
    assert status(conn, oid) == "filled"
    assert conn.execute("SELECT trade_at FROM trades").fetchone()[0] == "2026-11-10T10:01:00+08:00"


def test_same_day_quote_before_decision_is_rejected(conn):
    oid = create_order(conn, "2026-11-10", "sh.600000", "测试股", "buy",
                       0.1, 1000, 10.0, "盘中决策", decision_at="2026-11-10T10:00:00+08:00")
    process_pending_orders(conn, "2026-11-10", {
        "sh.600000": dict(bar(), trade_at="2026-11-10T09:59:00+08:00")})
    assert status(conn, oid) == "pending"
```

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_broker_timestamps.py -q`
Expected: `decision_at` is unsupported and same-day fills are always rejected.

- [ ] **Step 3: Implement timestamp columns and guard**

Persist `decision_at` on order creation and `trade_at` on trade insertion. The no-future guard becomes:

```python
same_day = trade_date == order["decision_date"]
timestamp_ok = bool(order["decision_at"] and bar.get("trade_at")
                    and bar["trade_at"] > order["decision_at"])
if trade_date < order["decision_date"] or (same_day and not timestamp_ok):
    reset_to_pending()
    continue
```

Next-day daily bars remain valid without timestamps. All existing atomic transaction and risk checks stay in place.

- [ ] **Step 4: Run broker and atomicity tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_broker_timestamps.py tests/test_broker.py tests/test_atomic_broker.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/simulation/broker.py tests/test_broker_timestamps.py tests/test_broker.py
git commit -m "feat: 支持带时间戳的盘中模拟成交"
```

---

### Task 6: AI Wake-up Engine and Scheduler Integration

**Files:**
- Create: `backend/ai_analysis/wakeup.py`, `tests/test_wakeup.py`
- Modify: `backend/ai_analysis/prompts.py`, `backend/scheduler/jobs.py`, `backend/review/review_pipeline.py`, `backend/pipeline.py`, `backend/config.py`

**Interfaces:**
- `parse_next_review(raw: dict, now: datetime) -> tuple[datetime, bool]`
- `schedule_wakeup(conn, scheduled_at, source, reason) -> int`
- `due_wakeups(conn, now, limit=10) -> list[sqlite3.Row]`
- `run_wakeup(conn, cfg, wakeup_id, client) -> dict`
- `normalize_actions(raw, candidate_codes, held_codes) -> list[dict]`
- Scheduler calls `run_due_wakeups(cfg)` every minute.

- [ ] **Step 1: Write failing schedule, action, and duplicate-execution tests**

```python
def test_ai_can_schedule_fifty_minutes():
    now = datetime(2026, 11, 29, 14, 0, tzinfo=SHANGHAI)
    scheduled, fallback = parse_next_review({"next_review": {"after_minutes": 50}}, now)
    assert scheduled == now + timedelta(minutes=50)
    assert fallback is False


def test_invalid_schedule_uses_sixty_minute_fallback():
    now = datetime(2026, 11, 29, 14, 0, tzinfo=SHANGHAI)
    scheduled, fallback = parse_next_review({"next_review": {"after_minutes": 1}}, now)
    assert scheduled == now + timedelta(minutes=60)
    assert fallback is True


def test_actions_allow_candidate_buy_and_reject_unknown_code():
    actions = normalize_actions(
        {"actions": [{"code": "sh.600000", "action": "buy", "weight": 0.1},
                     {"code": "sz.999999", "action": "buy", "weight": 0.1}]},
        {"sh.600000"}, set())
    assert [a["code"] for a in actions] == ["sh.600000"]
```

Add a two-connection test proving one wake-up ID produces one `ai_review_runs` row and one order per code/side.

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_wakeup.py -q`
Expected: module and schema integration are absent.

- [ ] **Step 3: Implement scheduling and action validation**

Add `WAKEUP_SYSTEM` requiring `actions` and `next_review`. Parse `after_minutes` or `next_review_at`, clamp/fallback to 60 minutes, and reject dates outside 15 minutes–7 days. Normalize actions against candidate and holding whitelists. `schedule_wakeup` inserts pending rows. `due_wakeups` returns pending rows plus stale running rows whose job lease expired.

- [ ] **Step 4: Implement execution with real quotes and timestamp guard**

For each due wake-up:

1. Acquire `ai-wakeup:<id>` lease.
2. Load current account, positions, latest daily candidates, and real-time quotes.
3. Call AI outside the transaction.
4. Record `decision_at` after the AI response.
5. Fetch a fresh execution quote for each action code.
6. Create orders with `decision_at`; buy uses `plan_buy`, sell/reduce uses `plan_sell`.
7. Call `process_pending_orders` with `trade_at` from the fresh quote.
8. In one transaction, write `ai_review_runs`, update position projections, mark the wake-up done, and schedule the next wake-up.
9. On AI/quote failure, write a failed run and reschedule the same plan 30 minutes later without orders.

Daily `run_review` inserts the next wake-up from successful AI output. If the field is missing, use the documented 60-minute fallback and mark it in the run record. No AI configuration means no wake-up plan.

- [ ] **Step 5: Run wake-up, scheduler, review, and broker tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_wakeup.py tests/test_job_lease.py tests/test_review_pipeline.py tests/test_broker_timestamps.py tests/test_pipeline.py -q`
Expected: PASS; no real AI or market network calls are made.

- [ ] **Step 6: Commit**

```bash
git add backend/ai_analysis/wakeup.py backend/ai_analysis/prompts.py backend/scheduler/jobs.py backend/review/review_pipeline.py backend/pipeline.py backend/config.py tests/test_wakeup.py
git commit -m "feat: AI 自主安排唤醒并执行真实时点模拟操作"
```

---

### Task 7: Market-Open Automation and Industry/Market-Cap Refresh

**Files:**
- Modify: `backend/data_sources/akshare_source.py`, `backend/data_sources/info.py`, `backend/pipeline.py`, `backend/scheduler/jobs.py`
- Create: `tests/test_market_open.py`, `tests/test_market_snapshot.py`

**Interfaces:**
- `fetch_market_snapshot() -> list[dict]` returns normalized `code/name/total_mv/circulating_mv`.
- `update_market_caps(conn, rows) -> dict` updates existing stock rows and reports matched/updated/unmatched.
- `run_morning` processes pending orders, then attempts market-cap refresh and missing-industry refresh without masking order failure.

- [ ] **Step 1: Write failing batch mapping and morning orchestration tests**

```python
def test_market_snapshot_maps_eastmoney_columns():
    df = fake_spot_dataframe({
        "代码": ["600000"], "名称": ["浦发银行"],
        "总市值": [1000000000], "流通市值": [900000000]})
    rows = rows_from_market_snapshot(df)
    assert rows == [{"code": "sh.600000", "name": "浦发银行",
                     "total_mv": 1000000000.0, "circulating_mv": 900000000.0}]


def test_morning_refreshes_market_caps_after_orders(conn, cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline, "process_pending_orders", lambda *a, **k: calls.append("orders") or [])
    monkeypatch.setattr(pipeline, "refresh_market_info", lambda *a, **k: calls.append("info") or {})
    run_morning(conn, cfg, today="2026-11-10")
    assert calls == ["orders", "info"]
```

- [ ] **Step 2: Run tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_market_open.py tests/test_market_snapshot.py -q`
Expected: batch parser and morning refresh are absent.

- [ ] **Step 3: Verify the real AKShare batch interface and implement it**

Make a read-only call to `ak.stock_zh_a_spot_em()` and inspect actual columns before writing the parser. Normalize six-digit codes to `sh.` for 6/9 prefixes and `sz.` for 0/3 prefixes; skip unsupported prefixes. Implement `update_market_caps` with one transaction and no fabricated values. Industry remains a separate missing-only per-stock refresh.

- [ ] **Step 4: Integrate the 09:35 morning job**

Keep the existing scheduler morning time, but have `_morning_safe` call the enhanced `run_morning`. If batch market data fails, log the degradation and update only current holdings/candidates; if order processing fails, mark the job failed and do not claim market-info success. Full `run_daily` remains in the after-close slots.

- [ ] **Step 5: Run morning, scheduler, and data-source tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_market_open.py tests/test_market_snapshot.py tests/test_pipeline.py tests/test_job_lease.py tests/test_akshare_parse.py -q`
Expected: PASS; no test performs a live market request.

- [ ] **Step 6: Commit**

```bash
git add backend/data_sources/akshare_source.py backend/data_sources/info.py backend/pipeline.py backend/scheduler/jobs.py tests/test_market_open.py tests/test_market_snapshot.py
git commit -m "feat: 开盘自动处理订单并刷新行业市值"
```

---

### Task 8: Full Verification, Documentation, and GitHub Release

**Files:**
- Modify: `README.md`, `docs/superpowers/specs/2026-11-29-v3-1-ai-autonomy-design.md`
- Verify: all source, tests, build scripts, EXE

- [ ] **Step 1: Run the complete backend suite**

Run: `.venv/Scripts/python.exe -m pytest tests/ -q`
Expected: all tests pass; record the exact count.

- [ ] **Step 2: Verify incremental build behavior end to end**

Run `cmd //c "build.bat < nul"` twice.
Expected: first run completes required work; second run clearly skips unchanged dependencies, tests, frontend build, and packaging.

- [ ] **Step 3: Verify frontend, EXE, and V5 migration**

Run: `cd frontend && npm ci && npm run build`
Run: `./nine-quarter.exe --selfcheck`
Expected: frontend builds; selfcheck reports version 3.1.0, schema 5, and production frontend build state. Migrate a V4 database copy and verify backup plus row-count preservation.

- [ ] **Step 4: Update documentation and review the complete diff**

Document incremental build behavior, six account curves, position buy reasons, AI wake-up scheduling, same-day timestamp rule, market-open automation, fallback behavior, and unchanged two-step startup. Run `git diff --check`, inspect `git status --short`, and scan for secrets/artifacts.

- [ ] **Step 5: Commit, push main, and verify a single branch**

```bash
git add README.md docs/superpowers/specs/2026-11-29-v3-1-ai-autonomy-design.md
git commit -m "docs: 发布 V3.1 增量构建与 AI 自调度"
git push origin main
git branch -a
git ls-remote --heads origin
```

Expected: remote contains only `main`, local worktree is clean, and final commit includes every objective requirement.
