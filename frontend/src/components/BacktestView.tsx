import { createResource, createMemo, For, Show, JSX } from "solid-js";
import {
  apiGetBacktests,
  apiGetBacktestEquity,
  type BacktestEquityPoint,
} from "../lib/api";

function fmt(n: number, decimals = 2): string {
  return n.toLocaleString("en-US", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

function fmtPct(n: number): string {
  const pct = (n * 100).toFixed(2);
  return n >= 0 ? `+${pct}%` : `${pct}%`;
}

/** SVG equity curve for a backtest run (total portfolio value over time). */
function EquityChart(props: { series: BacktestEquityPoint[] }): JSX.Element {
  const W = 800;
  const H = 240;
  const PAD = { top: 16, right: 24, bottom: 40, left: 80 };

  const totals = () => props.series.map((p) => p.total_value);
  const minV = () => Math.min(...totals());
  const maxV = () => Math.max(...totals());
  const range = () => Math.max(maxV() - minV(), 1);

  const xScale = (i: number) =>
    PAD.left + (i / Math.max(props.series.length - 1, 1)) * (W - PAD.left - PAD.right);
  const yScale = (v: number) =>
    PAD.top + (1 - (v - minV()) / range()) * (H - PAD.top - PAD.bottom);

  const points = () =>
    props.series.map((p, i) => `${xScale(i)},${yScale(p.total_value)}`).join(" ");

  const xLabels = () => {
    const n = props.series.length;
    if (n === 0) return [];
    const step = Math.max(1, Math.floor(n / 6));
    const out: { i: number; label: string }[] = [];
    for (let i = 0; i < n; i += step) out.push({ i, label: props.series[i].date.slice(2) });
    if (out[out.length - 1]?.i !== n - 1) out.push({ i: n - 1, label: props.series[n - 1].date.slice(2) });
    return out;
  };

  const yLabels = () =>
    [0, 1, 2, 3].map((i) => {
      const v = minV() + (i / 3) * (maxV() - minV());
      return { y: yScale(v), label: `$${fmt(v, 0)}` };
    });

  return (
    <svg viewBox={`0 0 ${W} ${H}`} class="w-full" data-testid="equity-chart" aria-label="Backtest equity curve">
      <For each={yLabels()}>
        {(gl) => (
          <>
            <line x1={PAD.left} y1={gl.y} x2={W - PAD.right} y2={gl.y} stroke="rgba(255,255,255,0.06)" stroke-width="1" />
            <text x={PAD.left - 6} y={gl.y + 4} text-anchor="end" fill="rgba(255,255,255,0.3)" font-size="10" font-family="JetBrains Mono, monospace">
              {gl.label}
            </text>
          </>
        )}
      </For>
      <Show when={props.series.length > 1}>
        <polyline points={points()} class="chart-line" />
        <circle
          cx={xScale(props.series.length - 1)}
          cy={yScale(totals()[totals().length - 1])}
          r="4"
          fill="#00ff88"
          style={{ filter: "drop-shadow(0 0 6px #00ff88)" }}
        />
      </Show>
      <For each={xLabels()}>
        {(xl) => (
          <text x={xScale(xl.i)} y={H - PAD.bottom + 16} text-anchor="middle" fill="rgba(255,255,255,0.3)" font-size="10" font-family="JetBrains Mono, monospace">
            {xl.label}
          </text>
        )}
      </For>
    </svg>
  );
}

export function BacktestView(): JSX.Element {
  const [runs] = createResource(() => apiGetBacktests());
  const latest = createMemo(() => runs()?.runs?.[0] ?? null);
  const [equity] = createResource(latest, (run) => apiGetBacktestEquity(run.run_id));

  return (
    <div class="page-enter space-y-6">
      <div class="flex items-center gap-3">
        <h1 class="font-display font-bold text-lg tracking-widest text-base-content/80 uppercase">
          Backtest
        </h1>
        <span class="text-base-content/30 font-mono text-sm">walk-forward · no-lookahead</span>
      </div>

      <Show
        when={!runs.loading}
        fallback={<div class="flex justify-center py-16"><span class="loading loading-bars loading-md text-success" /></div>}
      >
        <Show
          when={latest()}
          fallback={
            <div class="card bg-base-200 border border-base-300">
              <div class="card-body text-center text-base-content/40 font-mono text-sm py-12">
                No backtests saved yet. Run <code>python -m app.backtest_cli</code> to record one.
              </div>
            </div>
          }
        >
          {(run) => (
            <>
              <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
                <Stat label="Strategy" value={run().strategy} neutral />
                <Stat label="Window" value={`${run().start_date} → ${run().end_date}`} neutral />
                <Stat label="Total Return" value={fmtPct(run().total_return)} positive={run().total_return >= 0} />
                <Stat label="End Value" value={`$${fmt(run().end_value)}`} neutral />
              </div>

              <div class="card bg-base-200 border border-base-300 shadow-xl stat-grid-bg">
                <div class="card-body">
                  <h2 class="font-display font-bold text-sm tracking-widest text-base-content/50 uppercase mb-4">
                    Equity Curve — {run().universe.join(", ")}
                  </h2>
                  <Show
                    when={(equity()?.equity?.length ?? 0) > 1}
                    fallback={<div class="text-center py-12 text-base-content/40 font-mono text-sm">No equity points.</div>}
                  >
                    <EquityChart series={equity()!.equity} />
                  </Show>
                </div>
              </div>
            </>
          )}
        </Show>
      </Show>
    </div>
  );
}

function Stat(props: { label: string; value: string; positive?: boolean; neutral?: boolean }): JSX.Element {
  const color = () => (props.neutral ? "text-base-content/70" : props.positive ? "value-up" : "value-down");
  return (
    <div class="bg-base-200 border border-base-300 rounded-xl p-4 stat-grid-bg">
      <div class="text-xs font-mono text-base-content/40 tracking-wider mb-1">{props.label}</div>
      <div class={`font-display font-bold text-lg num ${color()}`}>{props.value}</div>
    </div>
  );
}
