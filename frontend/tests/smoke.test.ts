/**
 * Playwright smoke test — AC10
 *
 * Mocks all fetch calls so no real API server is needed.
 * Verifies:
 *  - "Paper portfolio — no real orders" label
 *  - Holdings table renders seeded ticker data
 *  - Performance view shows value chart
 *  - Analyze button issues POST /analyze
 */

import { test, expect, Page } from "@playwright/test";

// ── Seeded fixture data ────────────────────────────────────────────────────

const PORTFOLIO_FIXTURE = {
  paper: true,
  holdings: [
    {
      ticker: "AAPL",
      qty: 10,
      cost_basis: 150.0,
      price: 175.5,
      value: 1755.0,
      weight: 0.35,
      target_weight: 0.4,
      unrealized_pnl: 255.0,
    },
    {
      ticker: "MSFT",
      qty: 5,
      cost_basis: 280.0,
      price: 310.0,
      value: 1550.0,
      weight: 0.31,
      target_weight: 0.3,
      unrealized_pnl: 150.0,
    },
  ],
  cash: 1695.0,
  cash_weight: 0.34,
  total_value: 5000.0,
};

const PERFORMANCE_FIXTURE = {
  value_series: [
    { date: "2026-05-20", position_value: 3200.0, cash: 1800.0, total: 5000.0 },
    { date: "2026-05-21", position_value: 3300.0, cash: 1800.0, total: 5100.0 },
    { date: "2026-05-22", position_value: 3250.0, cash: 1800.0, total: 5050.0 },
    { date: "2026-05-23", position_value: 3400.0, cash: 1695.0, total: 5095.0 },
  ],
  portfolio_returns: [0.02, -0.0098, 0.0089],
  benchmark_returns: [0.015, -0.005, 0.007],
  alpha: 0.0031,
  benchmark_ticker: "SPY",
};

const QUEUE_FIXTURE = {
  queue: { inbox: 2, processing: 1, done: 0, failed: 0 },
};

const ANALYZE_FIXTURE = {
  status: "queued",
  batch_id: "2026-05-23_batch_abc123",
  n_universe: 3,
};

const TRADES_FIXTURE = {
  trades: [
    {
      id: 1,
      ts: "2026-05-23T10:00:00Z",
      ticker: "AAPL",
      side: "BUY",
      qty: 10,
      price: 175.5,
      cost: 1755.0,
    },
  ],
};

const UNIVERSE_FIXTURE = {
  themes: ["tech"],
  exchanges: ["US"],
  cap: 10,
  available_themes: ["tech", "emerging", "environmental"],
  available_exchanges: [
    { code: "US", display: "United States" },
    { code: "DE", display: "Germany" },
  ],
};

const STRATEGIES_FIXTURE = {
  strategies: ["momentum", "mean_reversion"],
  default: "momentum",
};

// ── Helper: install fetch mock ─────────────────────────────────────────────

async function mockFetch(page: Page): Promise<void> {
  await page.addInitScript(
    ({ portfolio, performance, queue, analyze, trades, universe, strategies }: {
      portfolio: typeof PORTFOLIO_FIXTURE;
      performance: typeof PERFORMANCE_FIXTURE;
      queue: typeof QUEUE_FIXTURE;
      analyze: typeof ANALYZE_FIXTURE;
      trades: typeof TRADES_FIXTURE;
      universe: typeof UNIVERSE_FIXTURE;
      strategies: typeof STRATEGIES_FIXTURE;
    }) => {
      const responses: Record<string, unknown> = {
        "/portfolio": portfolio,
        "/trades": trades,
        "/performance": performance,
        "/queue": queue,
        "/analyze": analyze,
        "/universe": universe,
        "/strategies": strategies,
      };

      // Track calls for assertions
      (window as Record<string, unknown>).__fetchCalls = [] as {
        url: string;
        method: string;
      }[];

      const originalFetch = window.fetch.bind(window);
      window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const method = init?.method?.toUpperCase() ?? "GET";
        const calls = (window as Record<string, unknown>).__fetchCalls as {
          url: string;
          method: string;
        }[];
        calls.push({ url, method });

        // Match by path suffix
        for (const [path, data] of Object.entries(responses)) {
          if (url.includes(path)) {
            return new Response(JSON.stringify(data), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            });
          }
        }

        // Fallback: real fetch (should not happen in tests)
        return originalFetch(input, init);
      };
    },
    { portfolio: PORTFOLIO_FIXTURE, performance: PERFORMANCE_FIXTURE, queue: QUEUE_FIXTURE, analyze: ANALYZE_FIXTURE, trades: TRADES_FIXTURE, universe: UNIVERSE_FIXTURE, strategies: STRATEGIES_FIXTURE },
  );
}

// ── Tests ──────────────────────────────────────────────────────────────────

test.describe("Portfolio view", () => {
  test.beforeEach(async ({ page }) => {
    await mockFetch(page);
    await page.goto("/");
  });

  test('shows "Paper portfolio — no real orders" banner', async ({ page }) => {
    await expect(
      page.getByTestId("paper-banner"),
    ).toBeVisible();
    await expect(page.getByTestId("paper-banner")).toContainText(
      "Paper portfolio — no real orders",
    );
  });

  test("renders seeded ticker data in holdings table", async ({ page }) => {
    const table = page.getByTestId("holdings-table");
    await expect(table).toBeVisible();
    await expect(table).toContainText("AAPL");
    await expect(table).toContainText("MSFT");
    // Check that P&L and values appear
    await expect(table).toContainText("1,755.00");
    await expect(table).toContainText("35.0%"); // weight
  });
});

test.describe("Performance view", () => {
  test.beforeEach(async ({ page }) => {
    await mockFetch(page);
    await page.goto("/performance");
  });

  test("renders value chart with seeded data", async ({ page }) => {
    const chart = page.getByTestId("value-chart");
    await expect(chart).toBeVisible();
  });

  test("shows alpha stat", async ({ page }) => {
    // Alpha from fixture is 0.0031 → +0.31%
    await expect(page.locator("text=Alpha")).toBeVisible();
  });
});

test.describe("Analyze view", () => {
  test.beforeEach(async ({ page }) => {
    await mockFetch(page);
    await page.goto("/analyze");
  });

  test("shows paper portfolio label", async ({ page }) => {
    await expect(page.getByTestId("paper-label")).toBeVisible();
    await expect(page.getByTestId("paper-label")).toContainText(
      "Paper portfolio — no real orders",
    );
  });

  test("Analyze button issues POST /analyze and shows batch_id", async ({
    page,
  }) => {
    const btn = page.getByTestId("analyze-button");
    await expect(btn).toBeVisible();
    await expect(btn).toBeEnabled();

    await btn.click();

    // Batch id should appear
    await expect(page.getByTestId("batch-id")).toBeVisible({ timeout: 5000 });
    await expect(page.getByTestId("batch-id")).toContainText("2026-05-23_batch");

    // Verify POST /analyze was called
    const calls = await page.evaluate(
      () =>
        (window as Record<string, unknown>).__fetchCalls as { url: string; method: string }[],
    );
    const postAnalyze = calls.find(
      (c) => c.method === "POST" && c.url.includes("/analyze"),
    );
    expect(postAnalyze).toBeTruthy();
  });

  test("shows queue status after analyze", async ({ page }) => {
    await page.getByTestId("analyze-button").click();
    // Queue status panel appears (polled immediately)
    await expect(page.getByTestId("queue-status")).toBeVisible({ timeout: 8000 });
  });
});

// ── API error handling (regression: a failed fetch must not blank the app) ───

async function mockFetchFailure(page: Page): Promise<void> {
  await page.addInitScript(() => {
    window.fetch = async () => {
      throw new TypeError("Failed to fetch");
    };
  });
}

test.describe("API error handling", () => {
  test("API unreachable → nav survives + friendly error card (not a blank app)", async ({ page }) => {
    await mockFetchFailure(page);
    await page.goto("/");
    // The layout/nav must remain — the whole app must not be replaced by a
    // bare error overlay (the original bug: clicking around with no backend
    // blanked everything).
    await expect(page.getByRole("link", { name: "Analyze" })).toBeVisible();
    await expect(page.getByRole("link", { name: "Backtest" })).toBeVisible();
    // A contained, friendly error is shown with a retry.
    await expect(page.getByTestId("error-state")).toBeVisible();
    await expect(page.getByTestId("error-state")).toContainText("Couldn't reach the API");
    await expect(page.getByTestId("error-retry")).toBeVisible();
  });
});

test.describe("API error handling — all routes survive backend down", () => {
  for (const route of ["/", "/performance", "/trades", "/backtest", "/analyze"]) {
    test(`nav survives on ${route} when the API is unreachable`, async ({ page }) => {
      await mockFetchFailure(page);
      await page.goto(route);
      // The app must never blank out: the nav is always reachable so the user
      // can move on. (Each view degrades gracefully — global error card or an
      // inline message — but never replaces the whole app.)
      await expect(page.getByRole("link", { name: "Analyze" })).toBeVisible();
      await expect(page.getByRole("link", { name: "Portfolio" })).toBeVisible();
    });
  }
});
