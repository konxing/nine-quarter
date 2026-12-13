"use client";

import { useEffect, useId, useRef, useState } from "react";
import {
  ApiError,
  getAccount,
  getOrders,
  getTrades,
  getWakeups,
  type AccountResponse,
  type AccountSnapshot,
  type AIReviewRun,
  type AIWakeup,
  type AIWakeupSchedule,
  type Order,
  type Position,
  type Trade,
} from "@/lib/api";
import { useApi } from "@/lib/useApi";
import { Empty, ErrorBox, Loading } from "@/components/States";
import {
  DASH,
  fmtInt,
  fmtMoney,
  fmtNum,
  fmtPctFraction,
  fmtSignedMoney,
  fmtWeight,
  pnlClass,
  trPositionAction,
  trSide,
} from "@/lib/format";

interface PortfolioData {
  account: AccountResponse | null; // 账户未初始化时为 null（后端 404）
  orders: Order[];
  trades: Trade[];
  wakeups: AIWakeupSchedule[];
}

export default function PortfolioPage() {
  const [refreshSeq, setRefreshSeq] = useState(0);
  const { data, loading, error } = useApi<PortfolioData>(async () => {
    const [account, ordersRes, tradesRes, wakeupsRes] = await Promise.all([
      getAccount().catch((e: unknown) => {
        if (e instanceof ApiError && e.status === 404) return null;
        throw e;
      }),
      getOrders("pending", 100),
      getTrades(100),
      getWakeups(50),
    ]);
    return { account, orders: ordersRes.orders, trades: tradesRes.trades,
             wakeups: wakeupsRes.wakeups };
  }, [refreshSeq], 30000);

  const snapshots = sortSnapshots(data?.account?.snapshots ?? []);
  const latest: AccountSnapshot | null =
    snapshots.length > 0 ? snapshots[snapshots.length - 1] : null;
  const holdings = data?.account?.positions ?? [];
  const missingPrices = holdings.filter((p) => p.market_value === null).length;
  const delayedPrices = holdings.filter((p) => p.price_stale).length;
  const totalAssets =
    missingPrices > 0
      ? null
      : finiteNumber(latest?.total_assets) ??
        (holdings.length === 0 ? finiteNumber(data?.account?.account.cash) : null);
  const initialCapital = finiteNumber(data?.account?.account.initial_capital);

  return (
    <div>
      <div className="portfolio-heading">
        <div>
          <h1 className="page-title">模拟投资</h1>
          <p className="page-desc">
            真实模拟账本 · 自动计算资金、持仓与收益。盘中优先使用有时间戳的行情，
            缺失时回退历史收盘，价格与来源可核查。
          </p>
        </div>
        <button
          className="portfolio-refresh-btn"
          type="button"
          onClick={() => setRefreshSeq((v) => v + 1)}
          disabled={loading}
        >
          {loading ? "正在读取…" : "刷新资产"}
        </button>
      </div>
      {data?.account ? (
        <p className="portfolio-valuation-note" role="status">
          {missingPrices > 0
            ? `有 ${missingPrices} 只持仓缺少有效价格，当前总资产与收益暂不展示，避免引用旧快照。`
            : `总资产 = 可用资金 + 持仓市值，均按同一次账户查询计算。`}
          {delayedPrices > 0
            ? ` ${delayedPrices} 只持仓使用历史行情，请注意报价日期。`
            : holdings.length > 0
              ? " 当前持仓价格均有对应日期。"
              : " 当前无持仓。"}
        </p>
      ) : null}

      {loading ? <Loading /> : null}
      {error ? <ErrorBox message={error} /> : null}

      {!loading && data ? (
        <>
          {data.account === null ? (
            <Empty text="模拟账户未初始化，暂无账户数据" />
          ) : (
            <>
              <div className="stat-grid">
                <Stat
                  label="总资产"
                  value={fmtMoney(totalAssets)}
                  note={
                    missingPrices > 0
                      ? "部分持仓缺价，暂无法计算"
                      : latest
                        ? `${latest.is_live ? "持仓同步估值" : "历史快照"} · 行情截至 ${latest.valuation_price_date || latest.date}`
                        : "当前可用资金"
                  }
                />
                <Stat
                  label="可用资金"
                  value={fmtMoney(finiteNumber(data.account.account.cash))}
                  note={`初始资金 ${fmtMoney(finiteNumber(data.account.account.initial_capital))}`}
                />
                <Stat
                  label="持仓市值"
                  value={fmtMoney(missingPrices > 0 ? null : finiteNumber(latest?.market_value))}
                  note={holdings.length > 0 ? `${holdings.length} 只股票` : "当前空仓"}
                />
                <Stat
                  label="累计盈亏"
                  value={fmtSignedMoney(
                    totalAssets !== null && initialCapital !== null
                      ? totalAssets - initialCapital : null
                  )}
                  valueClass={pnlClass(
                    totalAssets !== null && initialCapital !== null
                      ? totalAssets - initialCapital : null
                  )}
                  note="含买卖交易费用"
                />
                <Stat
                  label="累计收益率"
                  value={fmtPctFraction(missingPrices > 0 ? null : finiteNumber(latest?.cum_return))}
                  valueClass={pnlClass(missingPrices > 0 ? null : finiteNumber(latest?.cum_return))}
                />
                <Stat
                  label="最大回撤"
                  value={
                    latest ? fmtPctFraction(finiteNumber(latest.max_drawdown), false) : DASH
                  }
                  note="回撤幅度（相对资产峰值）"
                />
                <Stat
                  label="已实现盈亏"
                  value={fmtSignedMoney(finiteNumber(data.account.account.realized_pnl))}
                  valueClass={pnlClass(finiteNumber(data.account.account.realized_pnl))}
                />
                {latest ? (
                  <Stat
                    label="浮动盈亏"
                    value={fmtSignedMoney(missingPrices > 0 ? null : finiteNumber(latest.unrealized_pnl))}
                    valueClass={pnlClass(missingPrices > 0 ? null : finiteNumber(latest.unrealized_pnl))}
                  />
                ) : null}
              </div>

              <div className="card">
                <h2>资产与收益走势</h2>
                <PortfolioChart
                  snapshots={data.account.snapshots}
                  initialCapital={data.account.account.initial_capital}
                />
              </div>

              <AIWakeupCard
                wakeup={data.account.next_ai_wakeup}
                review={data.account.latest_ai_review}
                heldCodes={data.account.positions.map((p) => p.code)}
              />

              <WakeupScheduleCard wakeups={data.wakeups} />

              <div className="card">
                <h2>当前持仓</h2>
                {data.account.positions.length === 0 ? (
                  <p className="hint">当前无持仓</p>
                ) : (
                  <div
                    className="table-wrap"
                    tabIndex={0}
                    role="region"
                    aria-label="当前持仓表格，可横向滚动"
                  >
                    <table>
                      <thead>
                        <tr>
                          <th>代码 / 名称</th>
                          <th>行业</th>
                          <th className="num">股数</th>
                          <th className="num">成本价</th>
                          <th className="num">成本金额</th>
                          <th className="num">最新价（时间）</th>
                          <th className="num">市值</th>
                          <th className="num">浮动盈亏</th>
                          <th className="num">浮动收益率</th>
                          <th className="num">仓位占比</th>
                          <th>最近买入（日期 / 价格 / 订单 ID）</th>
                          <th>最近买入理由</th>
                        </tr>
                      </thead>
                      <tbody>
                        {data.account.positions.map((pos) => (
                          <tr key={pos.code}>
                            <td>
                              {pos.code} {pos.name}
                            </td>
                            <td>{pos.industry || DASH}</td>
                            <td className="num">{fmtInt(finiteNumber(pos.shares))}</td>
                            <td className="num">
                              {fmtNum(finiteNumber(pos.avg_cost), 3)}
                            </td>
                            <td className="num">
                              {fmtMoney(finiteNumber(pos.cost_amount))}
                            </td>
                            <td className="num">
                              {fmtNum(finiteNumber(pos.latest_price))}
                              {pos.price_source === "realtime_snapshot" && pos.price_time
                                ? `（${pos.price_date ? `${pos.price_date} ` : ""}${pos.price_time.slice(11, 16)} ${pos.price_stale ? "历史快照" : "盘中"}）`
                                : pos.price_date
                                  ? `（${pos.price_date} 收盘）`
                                  : ""}
                              {pos.quote_provider ? (
                                <span className="portfolio-quote-provider">
                                  {` · ${pos.quote_provider === "sina_realtime"
                                      ? "新浪"
                                      : pos.quote_provider === "tencent_realtime"
                                        ? "腾讯"
                                        : pos.quote_provider.startsWith("akshare")
                                          ? "东方财富"
                                          : "其他来源"}`}
                                </span>
                              ) : null}
                            </td>
                            <td className="num">
                              {fmtMoney(finiteNumber(pos.market_value))}
                            </td>
                            <td className={`num ${pnlClass(finiteNumber(pos.unrealized_pnl))}`}>
                              {fmtSignedMoney(finiteNumber(pos.unrealized_pnl))}
                            </td>
                            <td className={`num ${pnlClass(finiteNumber(pos.unrealized_pct))}`}>
                              {fmtPctFraction(finiteNumber(pos.unrealized_pct))}
                            </td>
                            <td className="num">
                              {fmtWeight(finiteNumber(pos.weight))}
                            </td>
                            <td>
                              {pos.last_buy_date || DASH} /{" "}
                              {fmtNum(finiteNumber(pos.last_buy_price))} /{" "}
                              {pos.last_buy_order_id ?? DASH}
                            </td>
                            <td className="cell-reason">
                              {pos.last_buy_reason?.trim() || "未记录"}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              <AdviceCard positions={data.account.positions} />
            </>
          )}

          <div className="card">
            <h2>待成交订单（{data.orders.length} 条）</h2>
            {data.orders.length === 0 ? (
              <p className="hint">暂无待成交订单</p>
            ) : (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>ID</th>
                      <th>决策日期</th>
                      <th>代码 / 名称</th>
                      <th>方向</th>
                      <th className="num">目标仓位</th>
                      <th className="num">计划股数</th>
                      <th className="num">参考价</th>
                      <th className="num">限价</th>
                      <th className="num">等待天数</th>
                      <th>原因</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.orders.map((o) => (
                      <tr key={o.id}>
                        <td>{o.id}</td>
                        <td>{o.decision_date}</td>
                        <td>
                          {o.code} {o.name}
                        </td>
                        <td className={o.side === "buy" ? "up" : "down"}>
                          {trSide(o.side)}
                        </td>
                        <td className="num">{fmtWeight(o.target_weight)}</td>
                        <td className="num">{fmtInt(o.planned_shares)}</td>
                        <td className="num">{fmtNum(o.ref_price)}</td>
                        <td className="num">{fmtNum(o.limit_price)}</td>
                        <td className="num">{o.wait_days}</td>
                        <td className="cell-comment" title={o.reason}>
                          {o.reason || DASH}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="card">
            <h2>成交记录（最近 {data.trades.length} 条）</h2>
            {data.trades.length === 0 ? (
              <p className="hint">暂无成交记录</p>
            ) : (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>ID</th>
                      <th>成交日期</th>
                      <th>代码</th>
                      <th>方向</th>
                      <th className="num">成交价</th>
                      <th className="num">股数</th>
                      <th className="num">金额</th>
                      <th className="num">佣金</th>
                      <th className="num">印花税</th>
                      <th className="num">过户费</th>
                      <th>价格来源</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.trades.map((t) => (
                      <tr key={t.id}>
                        <td>{t.id}</td>
                        <td>{t.trade_date}</td>
                        <td>{t.code}</td>
                        <td className={t.side === "buy" ? "up" : "down"}>
                          {trSide(t.side)}
                        </td>
                        <td className="num">{fmtNum(t.price)}</td>
                        <td className="num">{fmtInt(t.shares)}</td>
                        <td className="num">{fmtMoney(t.amount)}</td>
                        <td className="num">{fmtMoney(t.commission)}</td>
                        <td className="num">{fmtMoney(t.stamp_tax)}</td>
                        <td className="num">{fmtMoney(t.transfer_fee)}</td>
                        <td>{t.price_source}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </>
      ) : null}
    </div>
  );
}

function Stat({
  label,
  value,
  valueClass = "",
  note,
}: {
  label: string;
  value: string;
  valueClass?: string;
  note?: string;
}) {
  return (
    <div className="stat-card">
      <div className="stat-label">{label}</div>
      <div className={`stat-value ${valueClass}`}>{value}</div>
      {note ? <div className="stat-note">{note}</div> : null}
    </div>
  );
}

/** 当前持仓的最近一次 AI 判断（持有/减仓/卖出），来自每日复盘的真实记录。 */
function AdviceCard({ positions }: { positions: Position[] }) {
  if (positions.length === 0) return null;
  const advised = positions.filter((p) => p.ai_advice !== null);
  return (
    <div className="card">
      <h2>AI 持仓建议</h2>
      <p className="hint">
        每只持仓最近一次 AI 判断及判断日期；决定是否执行由你判断，系统不会自动改算法。
      </p>
      {advised.length === 0 ? (
        <p className="hint">暂无 AI 持仓判断记录（需完成带 AI 的复盘）</p>
      ) : (
        advised.map((p) => {
          const a = p.ai_advice!;
          const badge =
            a.action === "sell"
              ? "badge badge-cancelled"
              : a.action === "reduce"
                ? "badge badge-buy"
                : "badge badge-hold";
          return (
            <div key={p.code} className="suggestion-item">
              <div className="suggestion-head">
                <span className="pick-code">{p.code}</span>
                <span className="pick-name">{p.name || DASH}</span>
                <span className={badge}>{trPositionAction(a.action)}</span>
                <span className="hint">
                  判断日期 {a.decision_date}
                  {a.ref_price !== null ? `，判断时价格 ${fmtNum(a.ref_price)}` : ""}
                </span>
              </div>
              <div className="suggestion-content">{a.reason || DASH}</div>
            </div>
          );
        })
      )}
    </div>
  );
}

type ChartKey =
  | "total_assets"
  | "cash"
  | "market_value"
  | "realized_pnl"
  | "unrealized_pnl"
  | "max_drawdown";

type ChartKind = "asset" | "pnl" | "drawdown";

interface ChartConfig {
  label: string;
  field: ChartKey;
  kind: ChartKind;
  baseline: "initial" | "zero" | "none";
}

const CHART_SERIES: Record<ChartKey, ChartConfig> = {
  total_assets: {
    label: "总资产",
    field: "total_assets",
    kind: "asset",
    baseline: "initial",
  },
  cash: {
    label: "可用资金",
    field: "cash",
    kind: "asset",
    baseline: "initial",
  },
  market_value: {
    label: "持仓市值",
    field: "market_value",
    kind: "asset",
    baseline: "none",
  },
  realized_pnl: {
    label: "已实现盈亏",
    field: "realized_pnl",
    kind: "pnl",
    baseline: "zero",
  },
  unrealized_pnl: {
    label: "浮动盈亏",
    field: "unrealized_pnl",
    kind: "pnl",
    baseline: "zero",
  },
  max_drawdown: {
    label: "最大回撤",
    field: "max_drawdown",
    kind: "drawdown",
    baseline: "zero",
  },
};

const CHART_OPTIONS = (Object.keys(CHART_SERIES) as ChartKey[]).map((key) => ({
  key,
  label: CHART_SERIES[key].label,
}));

interface ChartPoint {
  snapshot: AccountSnapshot;
  value: number;
}

function PortfolioChart({
  snapshots,
  initialCapital,
}: {
  snapshots: AccountSnapshot[];
  initialCapital: number;
}) {
  const [selected, setSelected] = useState<ChartKey>("total_assets");
  const canvasRef = useRef<HTMLDivElement>(null);
  const gradientId = `chart-fill-${useId().replace(/:/g, "")}`;
  const [size, setSize] = useState({ width: 720, height: 260 });
  const config = CHART_SERIES[selected];
  const ordered = sortSnapshots(snapshots);
  const points: ChartPoint[] = ordered.flatMap((snapshot) => {
    const value = finiteNumber(snapshot[config.field]);
    return value === null ? [] : [{ snapshot, value }];
  });
  const hasPoints = points.length > 0;

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const updateSize = () => {
      const rect = canvas.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      setSize((current) =>
        Math.abs(current.width - rect.width) < 1 &&
        Math.abs(current.height - rect.height) < 1
          ? current
          : { width: rect.width, height: rect.height }
      );
    };
    updateSize();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(updateSize);
    observer.observe(canvas);
    return () => observer.disconnect();
  }, [hasPoints]);

  const first = points[0] ?? null;
  const last = points[points.length - 1] ?? null;
  const values = points.map((point) => point.value);
  const min = values.length > 0 ? Math.min(...values) : null;
  const max = values.length > 0 ? Math.max(...values) : null;
  const omitted = ordered.length - points.length;
  const baselineValue =
    config.baseline === "initial"
      ? finiteNumber(initialCapital)
      : config.baseline === "zero"
        ? 0
        : null;
  const change = first && last ? last.value - first.value : 0;
  const trendClass =
    config.kind === "drawdown"
      ? "down"
      : config.kind === "pnl"
        ? pnlClass(last?.value)
        : pnlClass(change);
  const chartLabel = `${config.label}走势，${points.length} 个有效快照${
    first && last
      ? `，${first.snapshot.date} 至 ${last.snapshot.date}，开始 ${formatChartValue(first.value, config)}，最新 ${formatChartValue(last.value, config)}`
      : ""
  }`;

  const margin = {
    top: 18,
    right: 16,
    bottom: 36,
    left: size.width < 440 ? 82 : 102,
  };
  const plotWidth = Math.max(1, size.width - margin.left - margin.right);
  const plotHeight = Math.max(1, size.height - margin.top - margin.bottom);
  const domainValues = [...values, ...(baselineValue === null ? [] : [baselineValue])];
  let domainMin = domainValues.length > 0 ? Math.min(...domainValues) : 0;
  let domainMax = domainValues.length > 0 ? Math.max(...domainValues) : 1;
  if (config.kind === "drawdown") domainMin = Math.max(0, domainMin);
  let span = domainMax - domainMin;
  if (span === 0) {
    const padding = config.kind === "drawdown" ? 0.01 : Math.max(Math.abs(domainMin) * 0.05, 1);
    domainMin -= padding;
    domainMax += padding;
    if (config.kind === "drawdown") domainMin = 0;
    span = domainMax - domainMin;
  } else {
    const padding = span * 0.08;
    domainMin -= padding;
    domainMax += padding;
    if (config.kind === "drawdown") domainMin = 0;
    span = domainMax - domainMin;
  }
  const xFor = (index: number) =>
    points.length === 1
      ? margin.left + plotWidth / 2
      : margin.left + (index / (points.length - 1)) * plotWidth;
  const yFor = (value: number) =>
    margin.top + ((domainMax - value) / span) * plotHeight;
  const coordinates = points.map((point, index) => ({
    x: xFor(index),
    y: yFor(point.value),
  }));
  const linePath = coordinates
    .map((point, index) => `${index === 0 ? "M" : "L"}${point.x.toFixed(2)},${point.y.toFixed(2)}`)
    .join(" ");
  const areaPath =
    coordinates.length > 1
      ? `M${coordinates[0].x.toFixed(2)},${(margin.top + plotHeight).toFixed(2)} L${coordinates
          .map((point) => `${point.x.toFixed(2)},${point.y.toFixed(2)}`)
          .join(" L")} L${coordinates[coordinates.length - 1].x.toFixed(2)},${(margin.top + plotHeight).toFixed(2)} Z`
      : "";
  const xLabelIndexes =
    points.length === 1
      ? [0]
      : points.length === 2
        ? [0, 1]
        : [0, Math.floor((points.length - 1) / 2), points.length - 1];

  return (
    <div className="portfolio-chart">
      <div className="chart-selector" role="group" aria-label="选择账户曲线">
        {CHART_OPTIONS.map((option) => (
          <button
            key={option.key}
            type="button"
            aria-pressed={selected === option.key}
            onClick={() => setSelected(option.key)}
          >
            {option.label}
          </button>
        ))}
      </div>

      <div className="chart-caption">
        <span>
          {config.label} · 按日期升序 · {points.length}/{ordered.length} 个有效快照
        </span>
        {config.kind === "drawdown" ? <span>正数表示相对资产峰值的回撤幅度</span> : null}
      </div>

      {hasPoints ? (
        <>
          <dl className="chart-metrics" aria-label={`${config.label}区间摘要`}>
            <div>
              <dt>开始{first ? ` · ${first.snapshot.date}` : ""}</dt>
              <dd>{first ? formatChartValue(first.value, config) : DASH}</dd>
            </div>
            <div>
              <dt>结束{last ? ` · ${last.snapshot.date}` : ""}</dt>
              <dd>{last ? formatChartValue(last.value, config) : DASH}</dd>
            </div>
            <div>
              <dt>最小</dt>
              <dd>{min === null ? DASH : formatChartValue(min, config)}</dd>
            </div>
            <div>
              <dt>最大</dt>
              <dd>{max === null ? DASH : formatChartValue(max, config)}</dd>
            </div>
            <div>
              <dt>最新{last ? ` · ${last.snapshot.date}` : ""}</dt>
              <dd className={trendClass}>
                {last ? formatChartValue(last.value, config) : DASH}
              </dd>
            </div>
          </dl>

          <div className="chart-legend">
            <span className="chart-legend-line" aria-hidden="true" />
            <span>{config.label}</span>
            {baselineValue !== null ? (
              <>
                <span className="chart-legend-baseline" aria-hidden="true" />
                <span>
                  {config.baseline === "initial" ? "初始资金" : "零基准"}{" "}
                  {formatChartValue(baselineValue, config)}
                </span>
              </>
            ) : null}
            {omitted > 0 ? <span>{omitted} 条无效快照未绘制</span> : null}
          </div>

          <div className="chart-canvas" ref={canvasRef}>
            <svg
              className={`portfolio-chart-svg ${trendClass}`}
              viewBox={`0 0 ${size.width} ${size.height}`}
              width="100%"
              height="100%"
              role="img"
              aria-label={chartLabel}
            >
              <title>{chartLabel}</title>
              <desc>
                最小 {min === null ? DASH : formatChartValue(min, config)}，最大{" "}
                {max === null ? DASH : formatChartValue(max, config)}。
              </desc>
              <defs>
                <linearGradient id={gradientId} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor="currentColor" stopOpacity="0.2" />
                  <stop offset="100%" stopColor="currentColor" stopOpacity="0.02" />
                </linearGradient>
              </defs>

              {[0, 1, 2, 3].map((step) => {
                const value = domainMax - (span * step) / 3;
                const y = yFor(value);
                return (
                  <g key={step} className="chart-gridline">
                    <line x1={margin.left} x2={size.width - margin.right} y1={y} y2={y} />
                    <text x={margin.left - 10} y={y} textAnchor="end" dominantBaseline="middle">
                      {formatChartAxis(value, config)}
                    </text>
                  </g>
                );
              })}

              {baselineValue !== null ? (
                <line
                  className="chart-baseline"
                  x1={margin.left}
                  x2={size.width - margin.right}
                  y1={yFor(baselineValue)}
                  y2={yFor(baselineValue)}
                />
              ) : null}

              {areaPath ? <path d={areaPath} fill={`url(#${gradientId})`} /> : null}
              {coordinates.length > 1 ? (
                <path className="chart-line" d={linePath} fill="none" vectorEffect="non-scaling-stroke" />
              ) : null}
              {coordinates.map((point, index) =>
                index === 0 || index === coordinates.length - 1 ? (
                  <circle
                    key={`${points[index].snapshot.date}-${index}`}
                    cx={point.x}
                    cy={point.y}
                    r="4"
                    className="chart-point"
                    vectorEffect="non-scaling-stroke"
                  />
                ) : null
              )}
              {xLabelIndexes.map((index) => (
                <text
                  key={`x-${index}`}
                  x={coordinates[index].x}
                  y={size.height - 10}
                  textAnchor={index === 0 ? "start" : index === points.length - 1 ? "end" : "middle"}
                  className="chart-x-label"
                >
                  {shortSnapshotDate(points[index].snapshot.date)}
                </text>
              ))}
            </svg>
          </div>
        </>
      ) : (
        <p className="hint chart-empty">
          {ordered.length === 0
            ? "暂无账户快照，暂无可绘制曲线"
            : "该曲线暂无有效数值，缺失或非有限值已跳过"}
        </p>
      )}
    </div>
  );
}

interface WakeupActionView {
  code: string;
  action: string;
  weight: number | null;
  limitPrice: number | null;
  side: string;
  reason: string;
}

interface WakeupRunView {
  actions: WakeupActionView[];
  cancelled: number;
  rejected: string[];
  heldCodes: string[];
  heldCodesKnown: boolean;
  quotesAvailable: number | null;
  quotesTotal: number | null;
}

function _record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function parseWakeupRun(review: AIReviewRun | null): WakeupRunView | null {
  if (!review?.raw_output) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(review.raw_output);
  } catch {
    return null;
  }
  const root = _record(parsed);
  if (!root) return null;
  const output = _record(root.output) ?? root;
  const audit = _record(root.audit) ?? {};
  const actions = (Array.isArray(output.actions) ? output.actions : [])
    .map((item) => {
      const a = _record(item);
      if (!a || typeof a.code !== "string" || typeof a.action !== "string") {
        return null;
      }
      return {
        code: a.code,
        action: a.action,
        weight:
          typeof a.weight === "number" && Number.isFinite(a.weight)
            ? a.weight
            : null,
        limitPrice:
          typeof a.limit_price === "number" && Number.isFinite(a.limit_price)
            ? a.limit_price
            : null,
        side: typeof a.side === "string" ? a.side : "",
        reason: typeof a.reason === "string" ? a.reason : "",
      };
    })
    .filter((a): a is WakeupActionView => a !== null);
  const cancelled = Array.isArray(audit.cancelled_order_ids)
    ? audit.cancelled_order_ids.length
    : 0;
  const rejected = (Array.isArray(audit.rejected_actions)
    ? audit.rejected_actions
    : []
  ).map((item) => String(item));
  const rawHeldCodes = audit.held_codes;
  const heldCodesKnown = Array.isArray(rawHeldCodes);
  const heldCodes = (Array.isArray(rawHeldCodes) ? rawHeldCodes : [])
    .filter((item): item is string => typeof item === "string");
  const quotesAvailable =
    typeof audit.quotes_available === "number" &&
    Number.isFinite(audit.quotes_available)
      ? audit.quotes_available
      : null;
  const quotesTotal =
    typeof audit.quotes_total === "number" &&
    Number.isFinite(audit.quotes_total)
      ? audit.quotes_total
      : null;
  return {
    actions,
    cancelled,
    rejected,
    heldCodes,
    heldCodesKnown,
    quotesAvailable,
    quotesTotal,
  };
}

function trWakeupAction(action: string, held?: boolean): string {
  switch (action) {
    case "buy":
      return "买入";
    case "sell":
      return "卖出";
    case "reduce":
      return "减仓";
    case "hold":
      if (held === true) return "继续持有";
      if (held === false) return "继续观察";
      return "持有/观察";
    case "cancel":
      return "撤单";
    default:
      return action;
  }
}

function AIWakeupCard({
  wakeup,
  review,
  heldCodes,
}: {
  wakeup: AIWakeup | null;
  review: AIReviewRun | null;
  heldCodes: string[];
}) {
  const runView = parseWakeupRun(review);
  const runHeld = new Set(
    runView && runView.heldCodesKnown ? runView.heldCodes : heldCodes
  );
  return (
    <div className="card ai-wakeup-card">
      <div className="card-heading-row">
        <h2>AI 唤醒状态</h2>
        <span className="hint">展示下次计划、本轮 AI 决策与被拒原因，不展示原始 AI JSON</span>
      </div>
      <div className="wakeup-grid">
        <section aria-label="下次 AI 唤醒">
          <h3>下次唤醒</h3>
          {wakeup === null ? (
            <p className="hint wakeup-empty">暂无唤醒计划</p>
          ) : (
            <div className="wakeup-details">
              <div className="wakeup-primary">
                <span className={`badge ${wakeupBadgeClass(wakeup.status)}`}>
                  {trRunStatus(wakeup.status)}
                </span>
                <strong>{formatBeijingTime(wakeup.scheduled_at)}</strong>
                <span className="hint">北京时间</span>
              </div>
              <dl className="detail-list">
                <div>
                  <dt>来源</dt>
                  <dd>{trWakeupSource(wakeup.source)}</dd>
                </div>
                {wakeup.reason?.trim() ? (
                  <div>
                    <dt>计划原因</dt>
                    <dd className="detail-text">{wakeup.reason}</dd>
                  </div>
                ) : null}
                {wakeup.last_error?.trim() ? (
                  <div>
                    <dt>最近错误</dt>
                    <dd className="detail-error">{wakeup.last_error}</dd>
                  </div>
                ) : null}
                {wakeup.completed_at?.trim() ? (
                  <div>
                    <dt>完成时间</dt>
                    <dd>{formatBeijingTime(wakeup.completed_at)}</dd>
                  </div>
                ) : null}
              </dl>
            </div>
          )}
        </section>

        <section aria-label="最近一次 AI 唤醒">
          <h3>最近一次唤醒</h3>
          {review === null ? (
            <p className="hint wakeup-empty">暂无 AI 唤醒记录</p>
          ) : (
            <div className="wakeup-details">
              <div className="wakeup-primary">
                <span className={`badge ${wakeupBadgeClass(review.status)}`}>
                  {trRunStatus(review.status)}
                </span>
                <strong>{formatBeijingTime(review.run_at)}</strong>
                <span className="hint">北京时间</span>
              </div>
              <dl className="detail-list">
                <div>
                  <dt>触发方式</dt>
                  <dd>{trWakeupSource(review.trigger)}</dd>
                </div>
                <div>
                  <dt>本轮 AI 提议</dt>
                  <dd>
                    {runView === null ? (
                      <span className="hint">无法解析本次决策摘要</span>
                    ) : runView.actions.length === 0 ? (
                      <span className="hint">
                        {review.status === "failed"
                          ? "本次唤醒失败，未产生交易动作"
                          : "AI 本轮未提出交易动作"}
                      </span>
                    ) : (
                      <ul className="wakeup-action-list">
                        {runView.actions.map((a, index) => (
                          <li key={`${a.code}-${a.action}-${index}`}>
                            <strong>
                              {trWakeupAction(a.action, runHeld.has(a.code))}
                            </strong>{" "}
                            {a.code}
                            {a.weight !== null
                              ? ` · 仓位 ${fmtWeight(a.weight)}`
                              : ""}
                            {a.limitPrice !== null
                              ? ` · 限价 ${fmtNum(a.limitPrice)}`
                              : ""}
                            {a.side ? ` · ${trSide(a.side)}方向` : ""}
                            {a.reason ? ` · ${a.reason}` : ""}
                          </li>
                        ))}
                      </ul>
                    )}
                  </dd>
                </div>
                {runView !== null &&
                runView.quotesTotal !== null &&
                runView.quotesTotal > 0 &&
                runView.quotesAvailable !== null ? (
                  <div>
                    <dt>实时行情</dt>
                    <dd
                      className={
                        runView.quotesAvailable === 0 ? "detail-error" : ""
                      }
                    >
                      {runView.quotesAvailable}/{runView.quotesTotal} 可用
                      {runView.quotesAvailable === 0
                        ? " · AI 不会在无行情时盲挂限价单"
                        : ""}
                    </dd>
                  </div>
                ) : null}
                {runView !== null && runView.cancelled > 0 ? (
                  <div>
                    <dt>撤销委托</dt>
                    <dd>已撤销 {runView.cancelled} 笔</dd>
                  </div>
                ) : null}
                {runView !== null && runView.rejected.length > 0 ? (
                  <div>
                    <dt>被拒动作</dt>
                    <dd className="detail-error">
                      {runView.rejected.slice(0, 3).join("；")}
                      {runView.rejected.length > 3
                        ? `；另有 ${runView.rejected.length - 3} 项`
                        : ""}
                    </dd>
                  </div>
                ) : null}
                {review.next_review_at?.trim() ? (
                  <div>
                    <dt>本次新增唤醒</dt>
                    <dd>
                      {formatBeijingTime(review.next_review_at)}
                      <span className="hint">（实际待执行以排表为准）</span>
                    </dd>
                  </div>
                ) : null}
                {review.error?.trim() ? (
                  <div>
                    <dt>唤醒错误</dt>
                    <dd className="detail-error">{review.error}</dd>
                  </div>
                ) : null}
              </dl>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}

/** AI 自调度唤醒排表：展示 AI 自己安排的所有唤醒时间与执行结果。 */
function WakeupScheduleCard({ wakeups }: { wakeups: AIWakeupSchedule[] }) {
  const active = wakeups.filter(
    (w) => w.status === "pending" || w.status === "running"
  );
  return (
    <div className="card ai-wakeup-card">
      <div className="card-heading-row">
        <h2>AI 唤醒排表</h2>
        <span className="hint">只显示等待执行与执行中的计划；已完成记录不再列出</span>
      </div>
      {active.length === 0 ? (
        <p className="hint wakeup-empty">暂无待执行唤醒</p>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>ID</th>
                <th>计划时间（北京时间）</th>
                <th>状态</th>
                <th>来源</th>
                <th>计划原因</th>
                <th>最近错误</th>
              </tr>
            </thead>
            <tbody>
              {active.map((w, index) => (
                <tr key={w.id}>
                  <td>{index + 1}</td>
                  <td>{formatBeijingTime(w.scheduled_at)}</td>
                  <td>
                    <span className={`badge ${wakeupBadgeClass(w.status)}`}>
                      {trRunStatus(w.status)}
                    </span>
                  </td>
                  <td>{trWakeupSource(w.source)}</td>
                  <td className="cell-comment" title={w.reason ?? undefined}>
                    {w.reason || DASH}
                  </td>
                  <td className="cell-comment" title={w.last_error ?? undefined}>
                    {w.last_error || DASH}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function finiteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function sortSnapshots(snapshots: AccountSnapshot[]): AccountSnapshot[] {
  return snapshots
    .filter(
      (snapshot) =>
        typeof snapshot.date === "string" &&
        /^\d{4}-\d{2}-\d{2}/.test(snapshot.date) &&
        Number.isFinite(Date.parse(snapshot.date))
    )
    .sort((a, b) => a.date.localeCompare(b.date));
}

function shortSnapshotDate(date: string): string {
  return `${date.slice(5, 7)}/${date.slice(8, 10)}`;
}

function formatChartValue(value: number | null, config: ChartConfig): string {
  const finite = finiteNumber(value);
  if (config.kind === "drawdown") return fmtPctFraction(finite, false);
  if (config.kind === "pnl") return fmtSignedMoney(finite);
  return fmtMoney(finite);
}

function formatChartAxis(value: number, config: ChartConfig): string {
  if (config.kind === "drawdown") return fmtPctFraction(value, false);
  const absolute = Math.abs(value);
  if (absolute >= 100_000_000) {
    const sign = value < 0 ? "-" : config.kind === "pnl" && value > 0 ? "+" : "";
    return `${sign}¥${fmtNum(absolute / 100_000_000, 2)}亿`;
  }
  if (absolute >= 10_000) {
    const sign = value < 0 ? "-" : config.kind === "pnl" && value > 0 ? "+" : "";
    return `${sign}¥${fmtNum(absolute / 10_000, 1)}万`;
  }
  return formatChartValue(value, config);
}

function formatBeijingTime(value: string | null | undefined): string {
  if (!value?.trim()) return DASH;
  let normalized = value.trim();
  if (/^\d{4}-\d{2}-\d{2}$/.test(normalized)) {
    normalized = `${normalized}T00:00:00+08:00`;
  } else if (!/(?:Z|[+-]\d{2}:\d{2})$/i.test(normalized)) {
    // SQLite 的无时区时间按 UTC 存储；显式转换为北京时间。
    normalized = `${normalized}Z`;
  }
  const date = new Date(normalized);
  if (!Number.isFinite(date.getTime())) return DASH;
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function trRunStatus(status: string): string {
  switch (status) {
    case "pending":
      return "等待执行";
    case "running":
      return "执行中";
    case "done":
    case "completed":
    case "ok":
      return "已完成";
    case "failed":
      return "失败";
    case "cancelled":
      return "已取消";
    default:
      return status || DASH;
  }
}

function trWakeupSource(source: string): string {
  switch (source) {
    case "daily_review":
      return "盘后复盘";
    case "ai_wakeup":
    case "wakeup":
      return "AI 唤醒";
    case "retry":
    case "fallback":
      return "重试 / 兜底计划";
    case "morning":
      return "晨间流程";
    case "manual":
      return "手动触发";
    default:
      return source || DASH;
  }
}

function wakeupBadgeClass(status: string): string {
  if (status === "failed") return "badge-failed";
  if (status === "running") return "badge-pending";
  if (["done", "completed", "ok"].includes(status)) return "badge-ok";
  return "badge-neutral";
}
