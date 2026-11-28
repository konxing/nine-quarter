# nine-quarter V3.0 Trust Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Upgrade nine-quarter to V3.0 with atomic fills, cross-process job exclusion, point-in-time decisions, immutable provenance, order-linked review accounting, safe database migration, and a two-step production-ready Windows launch flow.

**Architecture:** Keep FastAPI, SQLite WAL, Next.js, and the Tkinter EXE. Add focused modules for migrations, database job leases, provenance, and ledger replay; retain existing tables as current-state projections while new attempt tables preserve immutable history.

**Tech Stack:** Python 3.12, FastAPI, SQLite, APScheduler, pytest, Next.js 15, React 19, TypeScript, Tkinter, PyInstaller.

**Spec:** `docs/superpowers/specs/2026-11-29-v3-trust-foundation-design.md`

## Global Constraints

- No real securities account or live trading.
- Never use news, index bars, or stock bars later than the decision date.
- Never fabricate a fill, AI result, historical relation, or successful verification.
- Existing V2 databases must be backed up before migration; failed migration must not destroy the original.
- Existing API response fields remain compatible; new fields are additive.
- Windows startup remains exactly `build.bat` followed by `nine-quarter.exe`.
- Do not start or stop the user's long-running services during development.
- Batch files remain ASCII-only.
- Every task follows red-green-refactor and ends with a focused commit.

## File Structure

- `backend/migrations.py`: backup and `PRAGMA user_version` migrations.
- `backend/version.py`: read the root `VERSION` file.
- `backend/runtime/jobs.py`: acquire, heartbeat, finish, and inspect database job leases.
- `backend/runtime/provenance.py`: canonical JSON hashes and immutable attempt inserts.
- `backend/simulation/ledger.py`: as-of trade replay and pick-attributed FIFO lots.
- `backend/simulation/account.py`: transaction-only cash and position mutations.
- `backend/simulation/broker.py`: atomic per-order processing and execution-time risk checks.
- `backend/pipeline.py`: lease integration, attempt recording, and pick-linked orders.
- `backend/review/review_pipeline.py`: as-of quant summary and atomic review side effects.
- `backend/api.py`: health/status additions and correct history review dates.
- `frontend/components/StatusBar.tsx`: visible version/data/job freshness.
- `launcher/core.py`: production frontend, health checks, and readiness waiting.
- `build.bat`: one command for dependencies, tests, frontend build, and EXE packaging.

---

### Task 1: Versioned Database Migration and Release Version

**Files:**
- Create: `VERSION`, `backend/version.py`, `backend/migrations.py`, `tests/test_migrations.py`
- Modify: `backend/db.py`, `.gitignore`

**Interfaces:**
- Produces: `APP_VERSION: str`, `SCHEMA_VERSION = 3`, `migrate_database(db_path: Path) -> None`.
- Existing callers continue to use `init_db(db_path)`; it invokes migration before returning.

- [ ] **Step 1: Write failing migration tests**

Create a V2-shaped file database with `user_version=0`, old `job_runs`, `orders`, and `trades` tables. Assert that `init_db` creates one backup, adds `pick_id` and lease columns, creates `decision_attempts/review_attempts`, sets version 3, and is idempotent. Add a duplicate-`order_id` fixture and assert migration raises `sqlite3.IntegrityError` without deleting either row.

```python
def test_v2_database_is_backed_up_and_migrated(tmp_path):
    db = tmp_path / "nine-quarter.db"
    create_v2_fixture(db)
    init_db(db)
    conn = connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert "pick_id" in columns(conn, "orders")
    assert "lease_until" in columns(conn, "job_runs")
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1
    init_db(db)
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1
```

- [ ] **Step 2: Run the tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_migrations.py -q`
Expected: FAIL because `backend.migrations` and the new schema objects do not exist.

- [ ] **Step 3: Implement backup, additive migrations, and version source**

Write `3.0.0` to `VERSION`. Implement `app_version()` by reading `Path(__file__).resolve().parent.parent / "VERSION"`. In `migrations.py`, use `sqlite3.Connection.backup` before changing an existing V2 database. Use `_ensure_column` with `PRAGMA table_info`; create immutable attempt tables and the unique trade index; update `user_version` only after success. Keep fresh installs working by adding the same objects to `SCHEMA`. Ignore `data/backups/`.

```python
def _ensure_column(conn, table, column, ddl):
    names = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in names:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
```

- [ ] **Step 4: Run migration and existing database tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_migrations.py tests/test_ai_settings.py tests/test_api.py -q`
Expected: PASS; a real temporary V2 file has a backup and repeated migration adds no objects.

- [ ] **Step 5: Commit**

```bash
git add VERSION backend/version.py backend/migrations.py backend/db.py .gitignore tests/test_migrations.py
git commit -m "feat: 增加 V3 数据库迁移与版本源"
```

---

### Task 2: Atomic Fills, Concurrent Claiming, and Execution-Time Position Cap

**Files:**
- Modify: `backend/simulation/account.py`, `backend/simulation/broker.py`, `backend/pipeline.py`
- Create: `tests/test_atomic_broker.py`
- Modify: `tests/test_broker.py`

**Interfaces:**
- `record_buy` and `record_sell` no longer commit independently.
- `process_pending_orders(conn, trade_date, bars, expire_days=3, cost_kwargs=None, price_source="daily_open", max_position_weight=1.0) -> list[dict]`.
- Each order is claimed with `UPDATE orders SET status='processing' WHERE id=? AND status='pending'` inside `BEGIN IMMEDIATE`; non-filled outcomes return to `pending` or `expired` in the same transaction.

- [ ] **Step 1: Write crash-injection, two-connection, and gap-up tests**

```python
def test_record_trade_failure_rolls_back_cash_and_lot(conn, monkeypatch):
    oid = make_buy_order(conn)
    monkeypatch.setattr(broker, "_record_trade", fail_after_account_mutation)
    with pytest.raises(RuntimeError):
        broker.process_pending_orders(conn, "2026-11-10", {"sh.600000": bar()})
    assert get_account(conn)["cash"] == 100000
    assert conn.execute("SELECT COUNT(*) FROM position_lots").fetchone()[0] == 0
    assert order_status(conn, oid) == "pending"


def test_two_connections_fill_only_once(tmp_path):
    db = make_file_database_with_one_order(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: process_one_connection(db), range(2)))
    conn = connect(db)
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
    assert conn.execute("SELECT filled_shares FROM orders").fetchone()[0] == 1000
```

For the cap, hold 1,500 shares of a ¥100,000 account and submit a 1,000-share buy. At a ¥12 execution price, only 500 shares may fill under a 20% cap.

- [ ] **Step 2: Run the focused tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_atomic_broker.py -q`
Expected: crash injection leaves mutated cash, concurrent fill can duplicate, and the gap-up order exceeds the cap.

- [ ] **Step 3: Implement one transaction per order and cap-aware sizing**

Wrap each order in `with transaction(conn)`. Read the pending IDs first, then conditionally claim each ID; `rowcount == 0` means another worker owns it. Remove commits from `_wait_or_expire`, `record_buy`, `record_sell`, and the filled path. Calculate current equity from cash plus positions valued at the latest close on or before `trade_date`, overriding the buy code with its execution price. Cap planned shares by both cash and `max_weight * equity - held_shares * execution_price`, rounded down to legal lots.

```python
claimed = conn.execute(
    "UPDATE orders SET status='processing',updated_at=datetime('now') "
    "WHERE id=? AND status='pending'", (order_id,))
if claimed.rowcount != 1:
    conn.rollback()
    continue
```

- [ ] **Step 4: Run all trading tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_atomic_broker.py tests/test_broker.py tests/test_account.py tests/test_planning.py tests/test_rules.py -q`
Expected: PASS, including T+1, fees, lot rounding, expiration, no-future-price, and only one concurrent fill.

- [ ] **Step 5: Commit**

```bash
git add backend/simulation/account.py backend/simulation/broker.py backend/pipeline.py tests/test_atomic_broker.py tests/test_broker.py
git commit -m "fix: 原子化订单成交并防止并发重复"
```

---

### Task 3: Cross-Process Job Leases and Safe Current-Day Catch-Up

**Files:**
- Create: `backend/runtime/__init__.py`, `backend/runtime/jobs.py`, `tests/test_job_lease.py`
- Modify: `backend/pipeline.py`, `backend/api.py`, `backend/scheduler/jobs.py`, `backend/main.py`

**Interfaces:**
- `acquire_job(conn, job_name, biz_date, owner, lease_seconds=1800) -> bool`
- `heartbeat_job(db_path, job_name, biz_date, owner, lease_seconds=1800) -> bool`
- `finish_job(conn, job_name, biz_date, owner, status, message="") -> None`
- `active_job(conn, job_name, biz_date) -> bool`
- `JobHeartbeat(db_path, job_name, biz_date, owner)` is a context manager using its own SQLite connection.

- [ ] **Step 1: Write lease competition, expiry, and stale-owner tests**

```python
def test_only_one_valid_lease_and_stale_owner_cannot_finish(conn):
    assert acquire_job(conn, "daily", "2026-11-10", "owner-a")
    assert not acquire_job(conn, "daily", "2026-11-10", "owner-b")
    expire_lease(conn, "owner-a")
    assert acquire_job(conn, "daily", "2026-11-10", "owner-b")
    with pytest.raises(LeaseLostError):
        finish_job(conn, "daily", "2026-11-10", "owner-a", "failed")
```

Add pipeline tests proving a running lease returns `{"status": "skipped", "reason": "任务正在运行"}` and does not call market update.

- [ ] **Step 2: Run lease tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_job_lease.py -q`
Expected: FAIL because the lease module does not exist.

- [ ] **Step 3: Implement leases and integrate every entrypoint**

Use UTC ISO timestamps and `BEGIN IMMEDIATE`. A conflicting valid `running` lease rolls back and returns False; otherwise increment `attempt` and store owner, heartbeat, and lease expiry. Conditional `UPDATE job_runs SET status=? WHERE job_name=? AND biz_date=? AND owner=?` protects completion. Start a heartbeat only for file-backed databases. Replace `_job_start/_job_end` with lease operations in daily and morning paths. API returns 409 when `active_job` is true, while the pipeline still performs the authoritative acquisition.

Add startup catch-up only when the current Beijing date is a trading day, current time is at or after the first configured daily slot, and that date is not successful/running. Never invoke a past date automatically.

- [ ] **Step 4: Run scheduler, API, and pipeline tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_job_lease.py tests/test_pipeline.py tests/test_api.py -q`
Expected: PASS; scheduler, CLI, API, and launcher paths all converge on the same lease.

- [ ] **Step 5: Commit**

```bash
git add backend/runtime backend/pipeline.py backend/api.py backend/scheduler/jobs.py backend/main.py tests/test_job_lease.py tests/test_pipeline.py tests/test_api.py
git commit -m "feat: 统一跨进程任务租约与安全补跑"
```

---

### Task 4: Point-in-Time Inputs and Index Readiness

**Files:**
- Modify: `backend/screening/pipeline.py`, `backend/data_sources/news.py`, `backend/data_sources/news_collect.py`, `backend/data_sources/validate.py`, `backend/data_sources/update.py`, `backend/cli.py`
- Create: `tests/test_point_in_time.py`

**Interfaces:**
- `_load_recent_bars(conn, cutoff, expected_date)` includes both lower and upper bounds.
- `check_indices(conn, date, codes) -> tuple[bool, str]`.
- `unanalyzed_news(conn, scope=None, limit=200, before=None)` and the news summary query accept the same decision cutoff.

- [ ] **Step 1: Write future-data and missing-index tests**

Create bars/news/index rows on both sides of `2026-11-10`. Assert prescreen indicators use no later row, the AI news payload excludes later and undated rows, and `_update_market_data` raises `DataNotReadyError` if any configured benchmark lacks the target date. Add a CLI test that any `--date` other than current Beijing date exits with a clear message.

```python
def test_news_summary_excludes_future_and_undated(conn):
    rows, _ = collect_news(conn, "2026-11-10", ["sh.600000"], None)
    times = [n["publish_time"] for items in rows.values() for n in items]
    assert all(t and t <= "2026-11-10 23:59:59" for t in times)
```

- [ ] **Step 2: Run point-in-time tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_point_in_time.py -q`
Expected: future rows are visible and missing indices do not block the run.

- [ ] **Step 3: Implement upper bounds and readiness validation**

Change stock/index SQL to `date>=? AND date<=?`. Use cutoff `target_date + " 23:59:59"` for analysis and summary queries. Skip external collection for non-current dates; retain only stored point-in-time records. Require every configured index to have a target-date row before screening. Reject historical and future production CLI dates rather than silently replaying them.

- [ ] **Step 4: Run data and screening regression tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_point_in_time.py tests/test_screening.py tests/test_screening_pipeline.py tests/test_news.py tests/test_news_analysis.py tests/test_calendar_validate.py -q`
Expected: PASS and deterministic screening remains unchanged when future rows are added.

- [ ] **Step 5: Commit**

```bash
git add backend/screening/pipeline.py backend/data_sources backend/cli.py tests/test_point_in_time.py tests/test_news.py
git commit -m "fix: 截断决策输入并校验指数时点完整性"
```

---

### Task 5: Immutable Decision Attempts and Pick-Linked Orders

**Files:**
- Create: `backend/runtime/provenance.py`, `tests/test_provenance.py`
- Modify: `backend/ai_analysis/prompts.py`, `backend/pipeline.py`, `backend/simulation/broker.py`, `backend/api.py`

**Interfaces:**
- `sha256_json(value) -> str` uses UTF-8, sorted keys, compact separators, and `ensure_ascii=False`.
- `record_decision_attempt(conn, values: dict) -> int` validates required fields, inserts one immutable row, and returns its ID.
- `create_order(conn, decision_date, code, name, side, target_weight, planned_shares, ref_price, reason, pick_id=None, commit=True) -> int` remains compatible with existing positional callers.
- `PICK_PROMPT_VERSION = "pick-v3"` is stored with each attempt.

- [ ] **Step 1: Write append-only and pick-link tests**

```python
def test_retry_appends_attempt_and_preserves_first(conn):
    first = record_decision_attempt(conn, **attempt(status="failed", raw="{bad"))
    first_hash = attempt_hash(conn, first)
    second = record_decision_attempt(conn, **attempt(status="ok", raw='{"picks":[]}'))
    assert second != first
    assert attempt_hash(conn, first) == first_hash
    assert attempt_count(conn, "2026-11-10") == 2
```

Extend the two-day pipeline test to assert the generated buy order has `pick_id` equal to the selected pick's database ID and that failed AI attempts persist their error.

- [ ] **Step 2: Run provenance tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_provenance.py -q`
Expected: FAIL because attempt recording and `pick_id` propagation are absent.

- [ ] **Step 3: Implement canonical attempts and links**

Record screen output, AI payload, raw output, model, temperature, prompt/rule/schema versions, hashes, status, and error exactly once per run. After `_save_picks`, attach each database pick ID back to its result dictionary and pass it to `create_order`. Keep existing current-state projections for API compatibility. Expose the latest `attempt_no` on `/api/picks` without removing old fields.

- [ ] **Step 4: Run provenance and pipeline tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_provenance.py tests/test_pipeline.py tests/test_stock_pick.py -q`
Expected: PASS; retries append rather than overwrite and new buy orders are linked to their originating pick.

- [ ] **Step 5: Commit**

```bash
git add backend/runtime/provenance.py backend/ai_analysis/prompts.py backend/pipeline.py backend/simulation/broker.py backend/api.py tests/test_provenance.py tests/test_pipeline.py
git commit -m "feat: 保存不可变 AI 决策尝试并关联推荐订单"
```

---

### Task 6: As-of Ledger Replay and Atomic Review Side Effects

**Files:**
- Create: `backend/simulation/ledger.py`, `tests/test_ledger.py`, `tests/test_review_atomicity.py`
- Modify: `backend/review/review_pipeline.py`, `tests/test_review_pipeline.py`

**Interfaces:**
- `replay(conn, eval_date) -> dict` returns `cash`, `realized_pnl`, `lots`, `positions`, `pick_views`, and `exact`.
- Each `pick_view` contains buy cost, fees, remaining/sold shares, attributed net sell proceeds, and first fill date.
- `_account_view` uses only orders linked to the current pick; unlinked legacy data returns `{"bought": False, "attribution": "unlinked"}`.

- [ ] **Step 1: Write FIFO attribution and rollback tests**

Create two linked buy recommendations, a later sell, and prices at evaluation. Assert FIFO allocates sale proceeds to the first pick and account return includes both remaining market value and net proceeds. Inject a failure during sell-order creation and assert no successful review, suggestion, position decision, or sell order survives.

```python
def test_review_side_effect_failure_rolls_back_everything(conn, monkeypatch, tmp_path):
    monkeypatch.setattr(review_pipeline, "create_order", raise_after_decision_insert)
    with pytest.raises(RuntimeError):
        run_review(conn, Stub(REVIEW), "2026-11-09", "2026-11-06", tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM suggestions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM position_decisions").fetchone()[0] == 0
```

- [ ] **Step 2: Run ledger and atomicity tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_ledger.py tests/test_review_atomicity.py -q`
Expected: current-position lookback and separated review commits fail the new assertions.

- [ ] **Step 3: Implement ledger replay and one review transaction**

Replay trades ordered by `trade_date,id`; buys create FIFO lots with `orders.pick_id`, sells reduce lots and allocate fees pro-rata by shares. Compute each pick return as `(remaining_market_value + attributed_net_sell_proceeds) / total_buy_cost - 1`. Rebuild holdings and account values at `eval_date`; if legacy positions have no trades at all, return `exact=False` and label the fallback instead of claiming precision.

Normalize AI advice against exactly the as-of held codes: missing holdings or foreign codes make the AI review failed and produce no partial orders. Write review projection, review attempt, suggestions, position decisions, and orders in one transaction, passing `commit=False` to order creation. Write the Markdown file from committed database content afterward.

- [ ] **Step 4: Run all review and account tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_ledger.py tests/test_review_atomicity.py tests/test_review_pipeline.py tests/test_review_tracker.py tests/test_position_decisions.py tests/test_account.py -q`
Expected: PASS, including sold positions, selling fees, missing-advice rejection, retry completion, and no duplicate side effects.

- [ ] **Step 5: Commit**

```bash
git add backend/simulation/ledger.py backend/review/review_pipeline.py tests/test_ledger.py tests/test_review_atomicity.py tests/test_review_pipeline.py
git commit -m "fix: 按评估日重放账本并原子保存复盘"
```

---

### Task 7: Health API, Freshness Status, and Correct Review Navigation

**Files:**
- Modify: `backend/api.py`, `backend/main.py`, `tests/test_api.py`
- Create: `frontend/components/StatusBar.tsx`
- Modify: `frontend/app/layout.tsx`, `frontend/app/globals.css`, `frontend/lib/api.ts`, `frontend/app/history/page.tsx`, `frontend/next.config.mjs`, `frontend/package.json`, `frontend/package-lock.json`

**Interfaces:**
- `GET /api/health` returns `{name, version, schema_version, database, latest_bar_date, active_job, ready}`.
- `/api/status` additionally returns `version`, `schema_version`, and `missing_decision_dates`.
- `/api/history` items include `review_date: string | null`.
- Frontend reads `NEXT_PUBLIC_APP_VERSION` injected from root `VERSION`.

- [ ] **Step 1: Write API contract tests**

```python
def test_health_and_history_review_link(client):
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["name"] == "nine-quarter"
    assert health.json()["version"] == "3.0.0"
    assert health.json()["schema_version"] == 3
    item = client.get("/api/history").json()["history"][0]
    assert item["review_date"] == "2026-11-11"
```

- [ ] **Step 2: Run API tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_api.py -q`
Expected: `/api/health` is 404 and history lacks `review_date`.

- [ ] **Step 3: Implement API and minimal status UI**

Use `app_version()` and `PRAGMA user_version`; health performs a real `SELECT 1` and checks schema version. Derive active job from unexpired lease data. Return the review whose `target_date` equals each history decision date. Add a client status bar that polls every 15 seconds only while visible and shows version, latest bar date, and the newest meaningful job state. Render “待复盘” instead of a wrong link when `review_date` is null. Inject the frontend version in `next.config.mjs` using `fs.readFileSync(path.resolve(process.cwd(), "..", "VERSION"), "utf8").trim()`.

- [ ] **Step 4: Run backend API tests and frontend production build**

Run: `.venv/Scripts/python.exe -m pytest tests/test_api.py tests/test_ai_settings.py -q`
Run: `cd frontend && npm run build`
Expected: backend contracts pass; TypeScript and Next production build succeed with no missing fields.

- [ ] **Step 5: Commit**

```bash
git add backend/api.py backend/main.py tests/test_api.py frontend
git commit -m "feat: 增加健康状态与正确复盘导航"
```

---

### Task 8: Production Frontend and Health-Based EXE Startup

**Files:**
- Modify: `launcher/core.py`, `launcher/app.py`, `launcher/__main__.py`, `tests/test_launcher_core.py`, `tests/test_launcher_ui.py`, `build.bat`

**Interfaces:**
- `frontend_built(root) -> bool` checks `.next/BUILD_ID`.
- `http_json(url, timeout=2) -> dict` and `url_ok(url, timeout=2) -> bool` use stdlib HTTP.
- `wait_until_ready(root, backend_proc=None, frontend_proc=None, timeout=60) -> tuple[bool, str]`.
- `start_frontend` runs `npm run start`; missing production build is a setup step, not a runtime fallback to dev.

- [ ] **Step 1: Write production-mode and readiness tests**

Assert `start_frontend` contains `run start`, setup detection requires `.next/BUILD_ID`, and readiness polls `/api/health` plus the frontend. Simulate a foreign process on the backend port by returning a different app name and assert startup returns an error without killing anything. Simulate child exit and assert a readable failure.

```python
def test_wait_ready_rejects_foreign_backend(monkeypatch):
    monkeypatch.setattr(core, "http_json", lambda *a, **k: {"name": "other-service"})
    ok, message = core.wait_until_ready(Path("."), timeout=0.1)
    assert not ok
    assert "8000" in message and "nine-quarter" in message
```

- [ ] **Step 2: Run launcher tests and verify RED**

Run: `.venv/Scripts/python.exe -m pytest tests/test_launcher_core.py tests/test_launcher_ui.py -q`
Expected: frontend still uses dev mode and fixed-delay startup has no health contract.

- [ ] **Step 3: Implement build detection, health polling, and build gates**

Add frontend build to environment preparation. Poll health every second up to 60 seconds; validate `name == "nine-quarter"` and `ready` before opening the browser. If a launched child exits, report its log path. Reuse an already healthy service and never kill a process merely because its port is occupied. Replace the fixed 12-second browser timer in `app.py`. Update ASCII `build.bat` to run pytest, `npm ci`, `npm run build`, PyInstaller, and packaging in one script.

- [ ] **Step 4: Run launcher and packaging tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_launcher_core.py tests/test_launcher_ui.py tests/test_launcher_packaging.py -q`
Expected: PASS; no test starts a real user service.

- [ ] **Step 5: Commit**

```bash
git add launcher/core.py launcher/app.py launcher/__main__.py tests/test_launcher_core.py tests/test_launcher_ui.py build.bat
git commit -m "feat: 使用生产前端与健康就绪启动"
```

---

### Task 9: Full Verification, Documentation, GitHub Push, and V3 Tag

**Files:**
- Modify: `README.md`, `docs/superpowers/specs/2026-11-29-v3-trust-foundation-design.md`
- Verify: all tracked source and tests

**Interfaces:**
- Final backend, launcher, and frontend all report `3.0.0`.
- GitHub `main` and annotated tag `v3.0.0` identify the same verified commit.

- [ ] **Step 1: Run the complete backend suite**

Run: `.venv/Scripts/python.exe -m pytest tests/ -q`
Expected: all tests pass. Record the exact count; any failure returns to the owning task and is fixed before release.

- [ ] **Step 2: Verify a V2 database copy without touching the live database**

Copy a temporary V2 fixture, run `init_db`, compare pre/post row counts for orders, trades, account, and positions, and verify the backup opens read-only. Run the concurrent-fill and review-crash tests against file databases.

- [ ] **Step 3: Run the one-command build end to end**

Run: `cmd //c "build.bat < nul"`
Expected: exit code 0; backend tests and frontend production build run inside the script; root `nine-quarter.exe` is regenerated.

Run: `./nine-quarter.exe --selfcheck`
Expected: JSON reports Python/frontend dependencies, production frontend build, database schema 3, and version 3.0.0. Launch the GUI briefly without starting services and confirm it creates successfully.

- [ ] **Step 4: Update factual documentation and review the release diff**

Update README to V3.0, describe atomic fills, job leases, point-in-time inputs, immutable attempts, exact/legacy review attribution, automatic database backup, and unchanged two-step startup. Do not claim real-market profitability or unrun checks. Review `git diff --check`, `git status --short`, and the complete diff for secrets/artifacts.

- [ ] **Step 5: Commit, push, tag, and verify remote**

```bash
git add README.md docs/superpowers/specs/2026-11-29-v3-trust-foundation-design.md
git commit -m "docs: 发布 nine-quarter V3.0 可信度底座"
git push origin main
git tag -a v3.0.0 -m "nine-quarter V3.0 可信度底座"
git push origin v3.0.0
git ls-remote origin refs/heads/main refs/tags/v3.0.0^{}
```

Expected: remote main and dereferenced tag equal the local verified HEAD. Report the commit, tag, test count, build result, and any verification that could not be performed.
