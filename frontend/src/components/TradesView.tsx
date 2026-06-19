import { createResource, For, Show, JSX } from "solid-js";
import { apiGetTrades, type Trade } from "../lib/api";

function fmt(n: number, decimals = 2): string {
  return n.toLocaleString("en-US", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

function formatDate(ts: string): string {
  try {
    return new Date(ts).toLocaleString("en-US", {
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  } catch {
    return ts;
  }
}

export function TradesView(): JSX.Element {
  const [data, { refetch }] = createResource(() => apiGetTrades());

  return (
    <div class="page-enter space-y-6">
      <div class="flex items-center gap-3">
        <h1 class="font-display font-bold text-lg tracking-widest text-base-content/80 uppercase">
          Recent Trades
        </h1>
        <button
          class="btn btn-xs btn-ghost font-mono opacity-50 hover:opacity-100 ml-auto"
          onClick={refetch}
        >
          ↻ refresh
        </button>
      </div>

      <div class="card bg-base-200 border border-base-300 shadow-xl stat-grid-bg">
        <div class="card-body p-0">
          <Show
            when={!data.loading}
            fallback={
              <div class="flex justify-center items-center py-16">
                <span class="loading loading-bars loading-md text-success" />
              </div>
            }
          >
            <Show
              when={!data.error}
              fallback={
                <div class="p-8 text-center text-error font-mono text-sm">
                  Failed to load trades.
                </div>
              }
            >
              <Show
                when={(data()?.trades?.length ?? 0) > 0}
                fallback={
                  <div class="p-12 text-center text-base-content/30 font-mono text-sm">
                    No trades yet. Run an analysis to generate rebalance orders.
                  </div>
                }
              >
                <div class="overflow-x-auto">
                  <table
                    class="table table-sm data-table w-full font-mono"
                    data-testid="trades-table"
                  >
                    <thead>
                      <tr class="text-base-content/40 text-xs uppercase tracking-wider">
                        <th>Date</th>
                        <th>Ticker</th>
                        <th class="text-center">Side</th>
                        <th class="text-right">Qty</th>
                        <th class="text-right">Price</th>
                        <th class="text-right">Cost</th>
                      </tr>
                    </thead>
                    <tbody>
                      <For each={data()?.trades ?? []}>
                        {(t: Trade) => (
                          <tr class="hover:bg-base-300/50">
                            <td class="text-base-content/50 text-xs">
                              {formatDate(t.ts)}
                            </td>
                            <td class="font-bold text-success">{t.ticker}</td>
                            <td class="text-center">
                              <span
                                class={`badge badge-sm font-mono ${
                                  t.side === "BUY"
                                    ? "badge-success text-success-content"
                                    : "badge-error text-error-content"
                                }`}
                              >
                                {t.side}
                              </span>
                            </td>
                            <td class="text-right num text-base-content/80">
                              {fmt(t.qty, 0)}
                            </td>
                            <td class="text-right num text-base-content/70">
                              ${fmt(t.price)}
                            </td>
                            <td class="text-right num font-semibold">
                              ${fmt(t.cost)}
                            </td>
                          </tr>
                        )}
                      </For>
                    </tbody>
                  </table>
                </div>
              </Show>
            </Show>
          </Show>
        </div>
      </div>
    </div>
  );
}
