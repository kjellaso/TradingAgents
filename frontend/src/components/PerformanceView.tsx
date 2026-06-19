import { createResource, createMemo, For, Show, JSX } from "solid-js";
import { apiGetPerformance, type ValuePoint } from "../lib/api";

function fmt(n: number, decimals = 2): string {
  return n.toLocaleString("en-US", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

function fmtPct(n: number | null): string {
  if (n === null) return "—";
  const pct = (n * 100).toFixed(2);
  return n >= 0 ? `+${pct}%` : `${pct}%`;
}

/** Minimal SVG sparkline chart for the value series */
function ValueChart(props: { series: ValuePoint[] }): JSX.Element {
  const W = 800;
  const H = 220;
  const PAD = { top: 16, right: 24, bottom: 40, left: 72 };

  const totals = () => props.series.map((p) => p.total);

  const minV = () => Math.min(...totals());
  const maxV = () => Math.max(...totals());
  const range = () => Math.max(maxV() - minV(), 1);

  const xScale = (i: number) =>
    PAD.left + (i / Math.max(props.series.length - 1, 1)) * (W - PAD.left - PAD.right);
  const yScale = (v: number) =>
    PAD.top + (1 - (v - minV()) / range()) * (H - PAD.top - PAD.bottom);

  const points = () =>
    props.series.map((p, i) => `${xScale(i)},${yScale(p.total)}`).join(" ");

  const areaPoints = () => {
    const n = props.series.length;
    const bottom = H - PAD.bottom;
    return (
      `${xScale(0)},${bottom} ` +
      points() +
      ` ${xScale(n - 1)},${bottom}`
    );
  };

  // Show ~6 x-axis labels
  const xLabels = () => {
    const n = props.series.length;
    if (n === 0) return [];
    const step = Math.max(1, Math.floor(n / 6));
    const out: { i: number; label: string }[] = [];
    for (let i = 0; i < n; i += step) {
      out.push({ i, label: props.series[i].date.slice(5) }); // MM-DD
    }
    // Always include last
    if (out[out.length - 1]?.i !== n - 1) {
      out.push({ i: n - 1, label: props.series[n - 1].date.slice(5) });
    }
    return out;
  };

  // 4 y-axis gridlines
  const yLabels = () => {
    const mn = minV();
    const mx = maxV();
    return [0, 1, 2, 3].map((i) => {
      const v = mn + (i / 3) * (mx - mn);
      return { y: yScale(v), label: `$${fmt(v, 0)}` };
    });
  };

  return (
    <svg
      viewBox={`0 0 ${W} ${H}`}
      class="w-full"
      aria-label="Portfolio value over time"
      data-testid="value-chart"
    >
      <defs>
        <linearGradient id="chartGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#00ff88" stop-opacity="0.3" />
          <stop offset="100%" stop-color="#00ff88" stop-opacity="0" />
        </linearGradient>
      </defs>

      {/* Gridlines */}
      <For each={yLabels()}>
        {(gl) => (
          <>
            <line
              x1={PAD.left}
              y1={gl.y}
              x2={W - PAD.right}
              y2={gl.y}
              stroke="rgba(255,255,255,0.06)"
              stroke-width="1"
            />
            <text
              x={PAD.left - 6}
              y={gl.y + 4}
              text-anchor="end"
              fill="rgba(255,255,255,0.3)"
              font-size="10"
              font-family="JetBrains Mono, monospace"
            >
              {gl.label}
            </text>
          </>
        )}
      </For>

      {/* Area fill */}
      <Show when={props.series.length > 1}>
        <polygon points={areaPoints()} class="chart-area" />
        {/* Line */}
        <polyline points={points()} class="chart-line" />
        {/* Last point dot */}
        <circle
          cx={xScale(props.series.length - 1)}
          cy={yScale(totals()[totals().length - 1])}
          r="4"
          fill="#00ff88"
          style={{ filter: "drop-shadow(0 0 6px #00ff88)" }}
        />
      </Show>

      {/* X-axis labels */}
      <For each={xLabels()}>
        {(xl) => (
          <text
            x={xScale(xl.i)}
            y={H - PAD.bottom + 16}
            text-anchor="middle"
            fill="rgba(255,255,255,0.3)"
            font-size="10"
            font-family="JetBrains Mono, monospace"
          >
            {xl.label}
          </text>
        )}
      </For>
    </svg>
  );
}

export function PerformanceView(): JSX.Element {
  const [data] = createResource(() => apiGetPerformance(30));

  const totalReturn = createMemo(() => {
    const returns = data()?.portfolio_returns ?? [];
    if (returns.length === 0) return null;
    return returns.reduce((acc, r) => acc * (1 + r), 1) - 1;
  });

  const benchReturn = createMemo(() => {
    const returns = (data()?.benchmark_returns ?? []).filter(
      (r): r is number => r !== null,
    );
    if (returns.length === 0) return null;
    return returns.reduce((acc, r) => acc * (1 + r), 1) - 1;
  });

  return (
    <div class="page-enter space-y-6">
      <div class="flex items-center gap-3">
        <h1 class="font-display font-bold text-lg tracking-widest text-base-content/80 uppercase">
          Performance
        </h1>
        <span class="text-base-content/30 font-mono text-sm">30d</span>
      </div>

      {/* Stats row */}
      <Show when={data()}>
        {(d) => (
          <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
            <StatPill
              label="Portfolio Return"
              value={fmtPct(totalReturn())}
              positive={totalReturn() !== null && totalReturn()! >= 0}
            />
            <StatPill
              label={`${d().benchmark_ticker} Return`}
              value={fmtPct(benchReturn())}
              positive={benchReturn() !== null && benchReturn()! >= 0}
            />
            <StatPill
              label="Alpha"
              value={d().alpha !== null ? fmtPct(d().alpha) : "—"}
              positive={d().alpha !== null && d().alpha! >= 0}
            />
            <StatPill
              label="Benchmark"
              value={d().benchmark_ticker}
              neutral
            />
          </div>
        )}
      </Show>

      {/* Chart card */}
      <div class="card bg-base-200 border border-base-300 shadow-xl stat-grid-bg">
        <div class="card-body">
          <h2 class="font-display font-bold text-sm tracking-widest text-base-content/50 uppercase mb-4">
            Portfolio Value
          </h2>
          <Show
            when={!data.loading}
            fallback={
              <div class="flex justify-center items-center py-16">
                <span class="loading loading-bars loading-md text-success" />
              </div>
            }
          >
            <Show
              when={data() && (data()?.value_series?.length ?? 0) > 0}
              fallback={
                <div class="text-center py-12 text-base-content/40 font-mono text-sm">
                  No performance data yet. Run an analysis first.
                </div>
              }
            >
              <ValueChart series={data()!.value_series} />
            </Show>
          </Show>
        </div>
      </div>
    </div>
  );
}

function StatPill(props: {
  label: string;
  value: string;
  positive?: boolean;
  neutral?: boolean;
}): JSX.Element {
  const color = () =>
    props.neutral
      ? "text-base-content/70"
      : props.positive
        ? "value-up"
        : "value-down";

  return (
    <div class="bg-base-200 border border-base-300 rounded-xl p-4 stat-grid-bg">
      <div class="text-xs font-mono text-base-content/40 tracking-wider mb-1">
        {props.label}
      </div>
      <div class={`font-display font-bold text-xl num ${color()}`}>
        {props.value}
      </div>
    </div>
  );
}
