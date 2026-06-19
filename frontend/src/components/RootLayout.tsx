import { ErrorBoundary, For, JSX } from "solid-js";
import { Outlet, Link, useMatchRoute } from "@tanstack/solid-router";
import { ErrorState } from "./ErrorState";

const NAV_LINKS: { label: string; to: string }[] = [
  { label: "Portfolio", to: "/" },
  { label: "Performance", to: "/performance" },
  { label: "Trades", to: "/trades" },
  { label: "Backtest", to: "/backtest" },
  { label: "Analyze", to: "/analyze" },
];

export function RootLayout(): JSX.Element {
  const matchRoute = useMatchRoute();

  return (
    <div class="min-h-screen flex flex-col">
      {/* ── Top bar ──────────────────────────────────────────────── */}
      <header class="border-b border-base-300 bg-base-200/80 backdrop-blur sticky top-0 z-50">
        <div class="max-w-7xl mx-auto px-4 py-3 flex items-center gap-8">
          {/* Logo */}
          <div class="flex items-center gap-2 select-none">
            <span class="text-success font-display font-bold text-lg tracking-wider">
              TA
            </span>
            <span class="text-base-content/40 font-mono text-xs">
              /dashboard
            </span>
          </div>

          {/* Nav */}
          <nav class="flex items-center gap-1">
            <For each={NAV_LINKS}>
              {(link) => {
                const isActive = () =>
                  link.to === "/"
                    ? !!matchRoute({ to: "/", fuzzy: false })
                    : !!matchRoute({ to: link.to });

                return (
                  <Link
                    to={link.to}
                    class={`nav-link px-3 py-1.5 text-sm font-mono transition-colors rounded-md ${
                      isActive()
                        ? "active text-success bg-success/10"
                        : "text-base-content/60 hover:text-base-content hover:bg-base-300"
                    }`}
                  >
                    {link.label}
                  </Link>
                );
              }}
            </For>
          </nav>

          {/* Right — paper label */}
          <div class="ml-auto">
            <span class="badge badge-warning badge-sm font-mono gap-1">
              <span class="w-1.5 h-1.5 rounded-full bg-warning-content inline-block" />
              PAPER
            </span>
          </div>
        </div>
      </header>

      {/* ── Page content ─────────────────────────────────────────── */}
      <main class="flex-1 max-w-7xl mx-auto w-full px-4 py-6">
        {/* Contain any view error here so the header/nav/footer always survive —
            a failed API call must never blank the whole app (or strand the user
            on the bare router error overlay with no way to navigate). */}
        <ErrorBoundary
          fallback={(err, reset) => (
            <ErrorState
              title="Something went wrong"
              error={err}
              onRetry={() => {
                reset();
                // The resource that threw is cached in error state; a reload
                // re-runs the fetch cleanly (e.g. after the backend is back up).
                if (typeof window !== "undefined") window.location.reload();
              }}
            />
          )}
        >
          <Outlet />
        </ErrorBoundary>
      </main>

      {/* ── Footer ───────────────────────────────────────────────── */}
      <footer class="border-t border-base-300 py-3 px-4 text-center text-base-content/30 text-xs font-mono">
        TradingAgents · paper mode · no real orders executed
      </footer>
    </div>
  );
}
