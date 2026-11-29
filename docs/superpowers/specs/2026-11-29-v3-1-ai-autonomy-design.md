# nine-quarter V3.1 增量构建、账户曲线与 AI 自调度设计

日期：2026-11-29
状态：用户已选择“真实时点自调度”，允许唤醒后新增买入
目标版本：3.1.0

## 1. 目标

在不破坏 V3 可信度底座的前提下完成三件事：

1. `build.bat` 不再重复下载、测试、构建和打包未变化的内容。
2. 账户页直接展示资金与收益曲线、每只持仓的盈亏和最近一次 AI 买入理由。
3. AI 在复盘后决定下次唤醒时间；唤醒时可买入、减仓、卖出或继续持有，所有动作使用真实可得行情并遵守现有风控。

## 2. 非目标

- 不接真实证券账户，不做实盘交易。
- 不绕过仓位上限、T+1、涨跌停、停牌、整手和费用规则。
- 不用 AI 编造价格；没有真实行情就不成交。
- 不自动采纳未验证的算法改进建议。
- 不引入分布式服务或公网控制接口。

## 3. 总体架构

保持 FastAPI + SQLite WAL + Next.js + Tkinter EXE。

- `scripts/incremental_build.py`：基于输入哈希和构建状态决定执行哪些步骤。
- `backend/simulation/account.py` 与 `backend/api.py`：提供账户分析字段。
- `backend/ai_analysis/wakeup.py`：构造唤醒输入、校验 AI 输出、安排下次唤醒。
- `backend/scheduler/jobs.py`：每分钟检查到期唤醒并通过数据库租约执行。
- `backend/simulation/broker.py`：支持带时间戳的盘中真实行情成交。
- `frontend/app/portfolio/page.tsx`：多曲线、持仓收益与买入理由、唤醒状态。

数据库 schema 升级到 V5，旧库自动备份迁移。

## 4. 增量构建

`build.bat` 仍是唯一用户入口，流程为：

1. PowerShell 检查并按需安装 Python/Node.js。
2. 确保 `.venv` 存在。
3. 调用 `scripts/incremental_build.py`。

构建器维护 git-ignored `.build-state.json`，记录各输入集合的 SHA-256 和成功时间：

- Python 依赖：`requirements.txt` 与虚拟环境模块探测。
- PyInstaller：模块存在性与打包输入变化。
- 后端测试：`backend/`、`launcher/`、`tests/`、`requirements.txt`、`VERSION`。
- 前端依赖：`package.json`、`package-lock.json`、`node_modules` 状态。
- 前端构建：`frontend/app`、`frontend/components`、`frontend/lib`、`next.config.mjs`、`package-lock.json`、`VERSION`。
- EXE 打包：`launcher/`、`launcher_entry.py`、`build_exe.py`、`VERSION`。

规则：

- 输入未变化且产物存在：跳过并输出原因。
- 输入变化或产物缺失：只重跑对应步骤。
- 步骤失败：不写成功状态，下次必须重试。
- 支持 `--force` 全量重建，但普通双击不需要。
- 构建状态损坏时按全量构建处理，不假装成功。

## 5. 账户分析与曲线

扩展 `/api/account`，保持现有字段兼容，新增：

- 每只持仓：`cost_amount`、`unrealized_pct`、`last_buy_date`、`last_buy_price`、`last_buy_reason`、`last_buy_order_id`。
- 账户：`next_ai_wakeup`、`latest_ai_review`。
- 快照继续使用现有 `account_daily`，前端按日期升序绘图。

账户页提供曲线切换：

- 总资产
- 可用资金
- 持仓市值
- 已实现盈亏
- 浮动盈亏
- 最大回撤

每只持仓显示成本价、最新价、浮动盈亏、收益率和最近一次买入理由。买入理由来自真实模拟订单记录；旧数据缺失时显示“未记录”，不补造。

## 6. AI 唤醒数据模型

新增：

- `orders.decision_at TEXT`：决策时间；旧订单允许空。
- `trades.trade_at TEXT`：成交行情时间；旧成交允许空。
- `ai_wakeups`：`id/scheduled_at/status/source/reason/last_error/created_at/completed_at`。
- `ai_review_runs`：`id/wakeup_id/run_at/trigger/input_json/input_sha256/raw_output/output_sha256/status/error/next_review_at/created_at`。

索引：

- `ai_wakeups(status,scheduled_at)` 用于到期查询。
- `ai_review_runs(wakeup_id,run_at)` 用于追踪。
- `orders(decision_at)`、`trades(trade_at)` 用于时点校验。

## 7. 唤醒流程

盘后 AI 复盘成功后，从输出读取下次唤醒时间并创建 pending 计划。调度器每分钟执行：

1. 查询最早到期的 pending 唤醒。
2. 获取 `ai-wakeup:<id>` 数据库租约，防止重复执行。
3. 检查交易日；非交易日顺延到下一交易日 09:35。
4. 构造输入：账户现金、持仓、最近买卖记录、最近可得日线候选、候选股和持仓的真实行情。
5. 调用 AI，输出必须包含动作列表和下次唤醒时间。
6. 记录 `decision_at`，然后重新获取成交行情；只有行情时间晚于决策时间才允许盘中成交。
7. 生成并执行模拟订单；失败订单保留到下一可得时点。
8. 保存不可变 `ai_review_runs`，创建下一次唤醒，完成本次计划。

动作约束：

- `buy`：只能来自候选池，权重受单票上限约束。
- `hold`：只记录，不生成订单。
- `reduce/sell`：只能针对当前持仓，受 T+1 与可卖数量约束。
- 同一代码同一方向在一次唤醒中只生成一张订单。
- AI 返回未知代码、非法动作或超过仓位上限时拒绝该动作并记录原因。

时间约束：

- `after_minutes` 或 `next_review_at` 二选一。
- 合法范围：当前时间后 15 分钟至 7 天。
- 非法或缺失：60 分钟后重试，并记录使用了兜底时间。
- AI 调用失败：不生成订单，30 分钟后重试。

## 8. 每日开盘自动化

默认北京时间 09:35 自动执行晨间流程：

1. 处理前一交易日订单，使用真实实时可得价格。
2. 刷新全市场总市值/流通市值；行业信息缺失时补充行业。
3. 写入 `job_runs`，前端和启动器可看到成功、失败或跳过。
4. 行情刷新失败不阻塞订单处理；订单处理失败不伪报成功。

完整 AI 选股仍在盘后执行，因为当日 K 线尚未完成。行业与市值更新优先使用 AKShare 批量行情快照，避免逐股请求数千次；批量接口不可用时，降级为当前持仓和候选股的单股更新，并明确记录降级。

### 8.1 AI 行情拉取优先级

盘后日线更新按优先级排队，而不是所有股票同速拉取：

1. 最近一次成功的 AI 唤醒可在 `data_priority.codes` 中指定优先代码及理由，只能从当时候选与持仓白名单选择，避免编造代码。
2. 无论 AI 是否指定，当前持仓、逻辑上待成交订单和最近候选/关注股始终加入优先集；AI 指定的顺序在前。
3. 优先集先逐股更新并立即提交，使其可用于持仓估值、次日成交与复盘；其余股票在其后继续增量更新。
4. 缺失行情或优先代码不存在时跳过并记录，不伪造数据；优先更新不等于跳过完整性与覆盖率校验，完整盘后选股仍需全部行情就绪。

## 9. 盘中成交正确性

`process_pending_orders` 增加对带时间戳订单的支持：

- 普通日线订单仍要求成交日严格晚于决策日。
- 若订单有 `decision_at`，且撮合 bar 有 `trade_at`，允许同一交易日成交，但必须 `trade_at > decision_at`。
- 没有可靠时间戳时不允许盘中成交。
- `trades.trade_at` 保存实际行情时间；旧数据为空不影响历史复盘。

实时行情来自 AKShare。系统保存抓取完成时间作为行情时间，并明确记录价格来源为 `realtime_snapshot`。无法取得实时行情的代码不成交。

## 10. 错误处理

- 增量构建失败：保留旧产物，清晰报告失败步骤；下次重试。
- AI 唤醒失败：记录失败输入输出哈希和错误，不产生订单。
- 实时行情失败：跳过该代码，不伪造成交。
- 非交易日唤醒：顺延，不重复消耗计划。
- 数据库迁移失败：回滚并保留备份，不启动调度器。
- 前端接口失败：显示错误和上次数据时间，不展示假曲线。

## 11. 测试与验收

新增测试：

1. 增量构建在输入未变时跳过，在依赖、源码、前端和打包输入变化时只执行对应步骤。
2. V4 数据库迁移到 V5 后字段、表和索引完整，重复迁移幂等。
3. 唤醒时间支持 50 分钟、指定工作日 14:00、非法时间和非交易日顺延。
4. 两个执行者同时消费同一唤醒只运行一次。
5. AI 输出允许候选股买入、持仓减仓/卖出/持有，拒绝未知代码和非法动作。
6. 盘中成交要求 `trade_at > decision_at`；缺时间戳不允许同日成交。
7. 账户 API 正确返回持仓成本收益率、最近买入理由和下次唤醒。
8. 前端生产构建成功，曲线切换和空数据状态可编译。
9. 全量现有测试无回归。
10. 开盘任务自动调用订单处理与行业市值刷新，批量行情字段映射正确，单项失败不阻塞其他步骤。

最终验证：

```bash
.venv/Scripts/python.exe -m pytest tests/ -q
cd frontend && npm ci && npm run build
cmd //c "build.bat < nul"
./nine-quarter.exe --selfcheck
```

不调用真实 AI 做自动验收；AI 编排使用受控假响应。完成后更新 README，提交并推送 `main`，保持仓库只有主分支。

## 12. 完成标准

- `build.bat` 第二次在无变化时明显跳过重复步骤。
- 账户页可切换至少六条资金/收益曲线，并看到每只持仓的买入理由和盈亏。
- AI 能自主安排下次唤醒，唤醒后能生成买入、减仓、卖出或持有记录。
- 每日开盘自动处理订单并刷新行业市值，完整选股仍在盘后执行。
- 所有盘中成交都有真实行情时间且不早于决策时间。
- schema V5 迁移、全量测试、前端构建、EXE 自检通过。
- GitHub `main` 包含最终提交，仓库只保留一个分支。
