import { createResource, For, Show, JSX } from "solid-js";
import { apiGetPortfolio, type Holding } from "../lib/api";

function fmt(n: number, decimals = 2): string {
  return n.toLocaleString("en-US", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

function fmtPct(n: number | null): string {
  if (n === null) return "—";
  return `${(n * 100).toFixed(1)}%`;
}

function PnlCell(props: { value: number }): JSX.Element {
  const positive = () => props.value >= 0;
  return (
    <span class={`num ${positive() ? "value-up" : "value-down"}`}>
      {positive() ? "+" : ""}
      {fmt(props.value)}
    </span>
  );
}

export function PortfolioView(): JSX.Element {
  const [data, { refetch }] = createResource(apiGetPortfolio);

  return (
    <div class="page-enter space-y-6">
      {/* ── Paper warning banner ──────────────────────────────────── */}
      <div
        class="alert alert-warning shadow-lg border border-warning/40"
        role="alert"
        data-testid="paper-banner"
      >
        <svg
          xmlns="http://www.w3.org/2000/svg"
          class="w-5 h-5 shrink-0"
          fill="none"
          viewBox="0 0 24 24"
          stroke="currentColor"
        >
          <path
            stroke-linecap="round"
            stroke-linejoin="round"
            stroke-width="2"
            d="M12 9v2m0 4h.01M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z"
          />
        </svg>
        <div>
          <span class="font-bold font-display tracking-wide">
            Paper portfolio — no real orders
          </span>
          <div class="text-xs opacity-75 font-mono mt-0.5">
            All positions are simulated. No trades are sent to any broker.
          </div>
        </div>
      </div>

      {/* ── Stats row ─────────────────────────────────────────────── */}
      <Show when={data()}>
        {(d) => (
          <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
            <StatCard label="Total Value" value={`$${fmt(d().total_value)}`} />
            <StatCard
              label="Cash"
              value={`$${fmt(d().cash)}`}
              sub={fmtPct(d().cash_weight)}
            />
            <StatCard
              label="Positions"
              value={String(d().holdings.length)}
              sub="holdings"
            />
            <StatCard
              label="Paper"
              value="Active"
              sub="simulated"
              accent="warning"
            />
          </div>
        )}
      </Show>

      {/* ── Holdings table ────────────────────────────────────────── */}
      <div class="card bg-base-200 border border-base-300 shadow-xl stat-grid-bg">
        <div class="card-body p-0">
          <div class="flex items-center justify-between px-5 pt-4 pb-3 border-b border-base-300">
            <h2 class="font-display font-bold text-sm tracking-widest text-base-content/70 uppercase">
              Holdings
            </h2>
            <button
              class="btn btn-xs btn-ghost font-mono opacity-50 hover:opacity-100"
              onClick={refetch}
            >
              ↻ refresh
            </button>
          </div>

          <Show
            when={!data.loading}
            fallback={
              <div class="flex justify-center items-center py-16">
                <span class="loading loading-bars loading-md text-success" />
              </div>
            }
          >
            <Show
              when={data.error}
              fallback={
                <div class="overflow-x-auto">
                  <table
                    class="table table-sm data-table w-full font-mono"
                    data-testid="holdings-table"
                  >
                    <thead>
                      <tr class="text-base-content/40 text-xs uppercase tracking-wider">
                        <th>Ticker</th>
                        <th class="text-right">Qty</th>
                        <th class="text-right">Price</th>
                        <th class="text-right">Value</th>
                        <th class="text-right">Weight</th>
                        <th class="text-right">Target</th>
                        <th class="text-right">Unrealised P&L</th>
                      </tr>
                    </thead>
                    <tbody>
                      <For each={data()?.holdings ?? []}>
                        {(h: Holding) => (
                          <tr class="hover:bg-base-300/50">
                            <td>
                              <span class="font-bold text-success">
                                {h.ticker}
                              </span>
                            </td>
                            <td class="text-right num text-base-content/80">
                              {fmt(h.qty, 0)}
                            </td>
                            <td class="text-right num text-base-content/70">
                              ${fmt(h.price)}
                            </td>
                            <td class="text-right num font-semibold">
                              ${fmt(h.value)}
                            </td>
                            <td class="text-right num text-base-content/60">
                              {fmtPct(h.weight)}
                            </td>
                            <td class="text-right num text-base-content/60">
                              {fmtPct(h.target_weight)}
                            </td>
                            <td class="text-right">
                              <PnlCell value={h.unrealized_pnl} />
                            </td>
                          </tr>
                        )}
                      </For>
                      {/* Cash row */}
                      <Show when={data()}>
                        {(d) => (
                          <tr class="border-t border-base-300/50 hover:bg-base-300/50">
                            <td>
                              <span class="text-warning font-bold">CASH</span>
                            </td>
                            <td class="text-right num text-base-content/40">
                              —
                            </td>
                            <td class="text-right num text-base-content/40">
                              —
                            </td>
                            <td class="text-right num font-semibold">
                              ${fmt(d().cash)}
                            </td>
                            <td class="text-right num text-base-content/60">
                              {fmtPct(d().cash_weight)}
                            </td>
                            <td class="text-right num text-base-content/40">
                              —
                            </td>
                            <td class="text-right num text-base-content/40">
                              —
                            </td>
                          </tr>
                        )}
                      </Show>
                    </tbody>
                    {/* Total footer */}
                    <Show when={data()}>
                      {(d) => (
                        <tfoot>
                          <tr class="border-t border-base-300 font-bold">
                            <td
                              colspan="3"
                              class="text-base-content/50 text-xs"
                            >
                              TOTAL
                            </td>
                            <td class="text-right num text-success">
                              ${fmt(d().total_value)}
                            </td>
                            <td colspan="3" />
                          </tr>
                        </tfoot>
                      )}
                    </Show>
                  </table>
                </div>
              }
            >
              <div class="p-8 text-center text-error font-mono text-sm">
                Failed to load portfolio data.
              </div>
            </Show>
          </Show>
        </div>
      </div>
    </div>
  );
}

function StatCard(props: {
  label: string;
  value: string;
  sub?: string;
  accent?: "success" | "warning" | "error";
}): JSX.Element {
  const accentClass = () =>
    props.accent === "warning"
      ? "text-warning"
      : props.accent === "error"
        ? "text-error"
        : "text-success";

  return (
    <div class="stat bg-base-200 border border-base-300 rounded-xl stat-grid-bg">
      <div class="stat-title font-mono text-xs tracking-wider">
        {props.label}
      </div>
      <div class={`stat-value text-xl font-display num ${accentClass()}`}>
        {props.value}
      </div>
      <Show when={props.sub}>
        <div class="stat-desc font-mono text-xs">{props.sub}</div>
      </Show>
    </div>
  );
}
