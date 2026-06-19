/**
 * Playwright tests — AC14 (Phase 5 frontend)
 *
 * Covers:
 *  - GET /universe → UniversePanel renders theme toggles, exchange toggles, cap input
 *    with correct available options and reflects the current saved selection
 *  - Toggle theme + exchange + cap → PUT /universe called with correct body; saved indicator
 *  - PUT /universe 422 → error message shown
 *  - Analyze with themes → POST /analyze returns mode:'screen' + batch_id → component
 *    polls GET /screen; screen-status renders: screening / analyzing (with universe list) /
 *    complete / failed / stalled states
 *  - Legacy: no themes selected + Analyze → queue flow (no screen-status panel)
 *  - Regression: existing smoke tests not broken (nav survives, routes survive backend down)
 *
 * Mocking strategy matches smoke.test.ts: window.fetch is replaced via page.addInitScript
 * so no live server is required.  The dev server started by playwright.config.ts serves
 * the built app; all API calls are intercepted before they reach the network.
 */

import { test, expect, Page } from "@playwright/test";

// ── Shared fixtures ────────────────────────────────────────────────────────

const UNIVERSE_FIXTURE = {
  themes: ["tech"],
  exchanges: ["US"],
  cap: 10,
  available_themes: ["tech", "emerging", "environmental"],
  available_exchanges: [
    { code: "US", display: "United States" },
    { code: "DE", display: "Germany" },
    { code: "JP", display: "Japan" },
  ],
};

const QUEUE_FIXTURE_INITIAL = {
  queue: { inbox: 1, processing: 0, done: 0, failed: 0 },
};

const QUEUE_FIXTURE_DONE = {
  queue: { inbox: 0, processing: 0, done: 3, failed: 0 },
};

const ANALYZE_SCREEN_FIXTURE = {
  status: "queued",
  batch_id: "2026-06-18_batch_screen",
  mode: "screen",
  strategy: "momentum",
  themes: ["tech"],
  exchanges: ["US"],
  cap: 10,
};

const ANALYZE_QUEUE_FIXTURE = {
  status: "queued",
  batch_id: "2026-06-18_batch_queue",
  n_universe: 3,
  strategy: "momentum",
};

const STRATEGIES_FIXTURE = {
  strategies: ["momentum", "mean_reversion"],
  default: "momentum",
};

const PORTFOLIO_FIXTURE = {
  paper: true,
  holdings: [],
  cash: 5000.0,
  cash_weight: 1.0,
  total_value: 5000.0,
};

const TRADES_FIXTURE = { trades: [] };

const PERFORMANCE_FIXTURE = {
  value_series: [],
  portfolio_returns: [],
  benchmark_returns: [],
  alpha: null,
  benchmark_ticker: "SPY",
};

// ── Screen response fixtures for different statuses ────────────────────────

const SCREEN_SCREENING = {
  batch_id: "2026-06-18_batch_screen",
  status: "screening",
  universe: [],
  results: [],
};

const SCREEN_ANALYZING = {
  batch_id: "2026-06-18_batch_screen",
  status: "analyzing",
  universe: ["AAPL", "MSFT", "NVDA"],
  results: [
    { ticker: "AAPL", theme: "tech", exchange: "US", rationale: "Strong tech play" },
    { ticker: "MSFT", theme: "tech", exchange: "US", rationale: "Cloud growth" },
    { ticker: "NVDA", theme: "tech", exchange: "US", rationale: "AI leadership" },
  ],
};

const SCREEN_COMPLETE = {
  batch_id: "2026-06-18_batch_screen",
  status: "complete",
  universe: ["AAPL", "MSFT", "NVDA"],
  results: [
    { ticker: "AAPL", theme: "tech", exchange: "US", rationale: "Strong tech play" },
    { ticker: "MSFT", theme: "tech", exchange: "US", rationale: "Cloud growth" },
    { ticker: "NVDA", theme: "tech", exchange: "US", rationale: "AI leadership" },
  ],
};

const SCREEN_FAILED = {
  batch_id: "2026-06-18_batch_screen",
  status: "failed",
  universe: [],
  results: [],
};

const SCREEN_STALLED = {
  batch_id: "2026-06-18_batch_screen",
  status: "stalled",
  universe: [],
  results: [],
};

// ── Mock factory helpers ───────────────────────────────────────────────────

/**
 * Install a fetch mock via addInitScript.  `routes` is a map of URL substring
 * → { status, body }.  Order matters: first match wins.
 *
 * To support sequential responses (e.g. first /screen call returns screening,
 * next returns analyzing), pass an array as the value; each call pops one entry.
 */
async function installFetchMock(
  page: Page,
  routes: Record<string, { status: number; body: unknown } | Array<{ status: number; body: unknown }>>,
): Promise<void> {
  await page.addInitScript((routeMap: Record<string, unknown>) => {
    // Build a mutable per-path queue.
    const queues: Record<string, Array<{ status: number; body: unknown }>> = {};
    for (const [key, val] of Object.entries(routeMap)) {
      if (Array.isArray(val)) {
        queues[key] = [...(val as Array<{ status: number; body: unknown }>)];
      } else {
        queues[key] = [val as { status: number; body: unknown }];
      }
    }

    (window as Record<string, unknown>).__fetchCalls = [] as Array<{
      url: string;
      method: string;
      body: unknown;
    }>;

    const originalFetch = window.fetch.bind(window);
    window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = (init?.method ?? "GET").toUpperCase();
      let parsedBody: unknown = undefined;
      if (init?.body && typeof init.body === "string") {
        try { parsedBody = JSON.parse(init.body); } catch { parsedBody = init.body; }
      }
      const calls = (window as Record<string, unknown>).__fetchCalls as Array<{
        url: string; method: string; body: unknown;
      }>;
      calls.push({ url, method, body: parsedBody });

      for (const path of Object.keys(queues)) {
        if (url.includes(path)) {
          const q = queues[path];
          // If there are multiple entries consume one; leave the last one in place.
          const entry = q.length > 1 ? q.shift()! : q[0];
          return new Response(JSON.stringify(entry.body), {
            status: entry.status,
            headers: { "Content-Type": "application/json" },
          });
        }
      }

      return originalFetch(input, init);
    };
  }, routes as Record<string, unknown>);
}

/** Retrieve the recorded fetch calls from the page. */
async function fetchCalls(page: Page) {
  return page.evaluate(
    () =>
      (window as Record<string, unknown>).__fetchCalls as Array<{
        url: string;
        method: string;
        body: unknown;
      }>,
  );
}

/**
 * Base routes used in most AC14 tests.
 * Individual tests can override specific paths by spreading extra entries.
 */
function baseRoutes(overrides: Record<string, unknown> = {}) {
  return {
    "/universe": { status: 200, body: UNIVERSE_FIXTURE },
    "/strategies": { status: 200, body: STRATEGIES_FIXTURE },
    "/portfolio": { status: 200, body: PORTFOLIO_FIXTURE },
    "/performance": { status: 200, body: PERFORMANCE_FIXTURE },
    "/trades": { status: 200, body: TRADES_FIXTURE },
    ...overrides,
  };
}

// ── AC14-1: GET /universe → panel renders available options + reflects current selection ─

test.describe("AC14-1: UniversePanel renders from GET /universe", () => {
  test.beforeEach(async ({ page }) => {
    await installFetchMock(page, baseRoutes());
    await page.goto("/analyze");
  });

  test("renders all available theme toggles from the API response", async ({ page }) => {
    for (const theme of UNIVERSE_FIXTURE.available_themes) {
      // data-testid and data-theme are on the same element
      const btn = page.locator(`[data-testid="theme-toggle"][data-theme="${theme}"]`);
      await expect(btn).toBeVisible();
    }
  });

  test("renders all available exchange toggles from the API response", async ({ page }) => {
    for (const ex of UNIVERSE_FIXTURE.available_exchanges) {
      // data-testid and data-exchange are on the same element
      const btn = page.locator(`[data-testid="exchange-select"][data-exchange="${ex.code}"]`);
      await expect(btn).toBeVisible();
    }
  });

  test("renders cap input with the saved cap value", async ({ page }) => {
    const capInput = page.getByTestId("cap-input");
    await expect(capInput).toBeVisible();
    await expect(capInput).toHaveValue(String(UNIVERSE_FIXTURE.cap));
  });

  test("currently saved theme is reflected as active (aria-pressed=true)", async ({ page }) => {
    // UNIVERSE_FIXTURE has themes: ["tech"] saved
    const techBtn = page.locator('[data-testid="theme-toggle"][data-theme="tech"]');
    await expect(techBtn).toHaveAttribute("aria-pressed", "true");
  });

  test("unsaved themes are not active (aria-pressed=false)", async ({ page }) => {
    const emergingBtn = page.locator('[data-testid="theme-toggle"][data-theme="emerging"]');
    await expect(emergingBtn).toHaveAttribute("aria-pressed", "false");

    const envBtn = page.locator('[data-testid="theme-toggle"][data-theme="environmental"]');
    await expect(envBtn).toHaveAttribute("aria-pressed", "false");
  });

  test("currently saved exchange is reflected as active (aria-pressed=true)", async ({ page }) => {
    // UNIVERSE_FIXTURE has exchanges: ["US"] saved
    const usBtn = page.locator('[data-testid="exchange-select"][data-exchange="US"]');
    await expect(usBtn).toHaveAttribute("aria-pressed", "true");
  });

  test("unsaved exchanges are not active (aria-pressed=false)", async ({ page }) => {
    const deBtn = page.locator('[data-testid="exchange-select"][data-exchange="DE"]');
    await expect(deBtn).toHaveAttribute("aria-pressed", "false");
  });

  test("save button is visible", async ({ page }) => {
    await expect(page.getByTestId("universe-save")).toBeVisible();
  });
});

// ── AC14-2: Toggle + save → PUT /universe with correct body ───────────────

test.describe("AC14-2: toggling and saving universe selection", () => {
  test("clicking a theme toggle and saving sends PUT /universe with updated themes", async ({ page }) => {
    await installFetchMock(page, baseRoutes({
      "/universe": { status: 200, body: UNIVERSE_FIXTURE },
      // PUT to /universe succeeds
    }));
    // Add PUT mock — it shares the /universe path suffix so we add it as a separate route
    // key that is more specific. Because path matching uses `includes`, use distinct keys.
    // Instead, we make the mock handle PUT vs GET by always returning 200 with the merged body.
    // The mock does not differentiate by method — it matches URL suffix only, which is fine
    // because we verify the call via __fetchCalls rather than response differences.
    await page.goto("/analyze");

    // Toggle "emerging" (currently off)
    const emergingBtn = page.locator('[data-testid="theme-toggle"][data-theme="emerging"]');
    await expect(emergingBtn).toHaveAttribute("aria-pressed", "false");
    await emergingBtn.click();
    await expect(emergingBtn).toHaveAttribute("aria-pressed", "true");

    // Toggle "DE" exchange (currently off)
    const deBtn = page.locator('[data-testid="exchange-select"][data-exchange="DE"]');
    await deBtn.click();
    await expect(deBtn).toHaveAttribute("aria-pressed", "true");

    // Change cap
    const capInput = page.getByTestId("cap-input");
    await capInput.fill("15");

    // Click Save
    await page.getByTestId("universe-save").click();

    // Wait for "Saved" indicator
    await expect(page.locator("text=Saved")).toBeVisible({ timeout: 5000 });

    // Verify PUT /universe was called with the expected body
    const calls = await fetchCalls(page);
    const putCall = calls.find((c) => c.method === "PUT" && c.url.includes("/universe"));
    expect(putCall).toBeTruthy();
    const body = putCall!.body as { themes: string[]; exchanges: string[]; cap: number };
    expect(body.themes).toContain("tech");     // was already selected
    expect(body.themes).toContain("emerging"); // just toggled on
    expect(body.exchanges).toContain("US");    // was already selected
    expect(body.exchanges).toContain("DE");    // just toggled on
    expect(body.cap).toBe(15);
  });

  test("toggling an active theme off removes it from the PUT body", async ({ page }) => {
    await installFetchMock(page, baseRoutes());
    await page.goto("/analyze");

    // "tech" is currently selected — toggle it off
    const techBtn = page.locator('[data-testid="theme-toggle"][data-theme="tech"]');
    await expect(techBtn).toHaveAttribute("aria-pressed", "true");
    await techBtn.click();
    await expect(techBtn).toHaveAttribute("aria-pressed", "false");

    await page.getByTestId("universe-save").click();
    await expect(page.locator("text=Saved")).toBeVisible({ timeout: 5000 });

    const calls = await fetchCalls(page);
    const putCall = calls.find((c) => c.method === "PUT" && c.url.includes("/universe"));
    expect(putCall).toBeTruthy();
    const body = putCall!.body as { themes: string[] };
    expect(body.themes).not.toContain("tech");
  });

  test("PUT /universe 422 → error message shown in the panel", async ({ page }) => {
    await installFetchMock(page, {
      "/universe": { status: 200, body: UNIVERSE_FIXTURE },
      "/strategies": { status: 200, body: STRATEGIES_FIXTURE },
      "/portfolio": { status: 200, body: PORTFOLIO_FIXTURE },
      "/performance": { status: 200, body: PERFORMANCE_FIXTURE },
      "/trades": { status: 200, body: TRADES_FIXTURE },
    });

    // Override /universe PUT to return 422.  Since our mock doesn't discriminate
    // by method we need a URL-distinct stub — we accomplish this by patching fetch
    // AFTER the base init-script via a second addInitScript that wraps the existing mock.
    await page.addInitScript(() => {
      const original = window.fetch.bind(window);
      window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const method = (init?.method ?? "GET").toUpperCase();
        if (method === "PUT" && url.includes("/universe")) {
          return new Response(
            JSON.stringify({ detail: "Invalid theme: badtheme" }),
            { status: 422, headers: { "Content-Type": "application/json" } },
          );
        }
        return original(input, init);
      };
    });

    await page.goto("/analyze");

    await page.getByTestId("universe-save").click();

    // The error message should appear somewhere in the panel
    await expect(page.locator("text=Invalid theme").or(page.locator("text=Validation failed"))).toBeVisible({ timeout: 5000 });
  });
});

// ── AC14-3: Analyze with themes → screen mode polling ─────────────────────

test.describe("AC14-3: Analyze in screen mode — polling screen statuses", () => {
  test("status=screening → Discovering companies shown in screen-status", async ({ page }) => {
    await installFetchMock(page, {
      ...baseRoutes(),
      "/analyze": { status: 200, body: ANALYZE_SCREEN_FIXTURE },
      "/queue": { status: 200, body: QUEUE_FIXTURE_INITIAL },
      "/screen/2026-06-18_batch_screen": { status: 200, body: SCREEN_SCREENING },
    });
    await page.goto("/analyze");

    await page.getByTestId("analyze-button").click();

    // batch-id should appear
    await expect(page.getByTestId("batch-id")).toContainText("2026-06-18_batch_screen", { timeout: 5000 });

    // screen-status panel rendered (screen mode only)
    const screenStatus = page.getByTestId("screen-status");
    await expect(screenStatus).toBeVisible({ timeout: 5000 });
    await expect(screenStatus).toContainText("Discovering companies");
  });

  test("status=analyzing → 'Found N companies' shown with ticker list in screen-status", async ({ page }) => {
    await installFetchMock(page, {
      ...baseRoutes(),
      "/analyze": { status: 200, body: ANALYZE_SCREEN_FIXTURE },
      "/queue": { status: 200, body: QUEUE_FIXTURE_INITIAL },
      // First /screen poll returns screening, second returns analyzing
      "/screen/2026-06-18_batch_screen": [
        { status: 200, body: SCREEN_SCREENING },
        { status: 200, body: SCREEN_ANALYZING },
      ],
    });
    await page.goto("/analyze");

    await page.getByTestId("analyze-button").click();

    const screenStatus = page.getByTestId("screen-status");
    await expect(screenStatus).toBeVisible({ timeout: 5000 });

    // Wait until we see "Found" text (requires the second poll response)
    await expect(screenStatus).toContainText("Found 3 companies", { timeout: 15000 });
    // Ticker badges should appear
    await expect(screenStatus).toContainText("AAPL");
    await expect(screenStatus).toContainText("MSFT");
    await expect(screenStatus).toContainText("NVDA");
  });

  test("status=complete → Complete message with ticker count in screen-status", async ({ page }) => {
    await installFetchMock(page, {
      ...baseRoutes(),
      "/analyze": { status: 200, body: ANALYZE_SCREEN_FIXTURE },
      // Keep queue in-progress for first two polls so polling continues long
      // enough to consume both screen responses; then report done.
      "/queue": [
        { status: 200, body: QUEUE_FIXTURE_INITIAL },
        { status: 200, body: QUEUE_FIXTURE_INITIAL },
        { status: 200, body: QUEUE_FIXTURE_DONE },
      ],
      "/screen/2026-06-18_batch_screen": [
        { status: 200, body: SCREEN_SCREENING },
        { status: 200, body: SCREEN_COMPLETE },
      ],
    });
    await page.goto("/analyze");

    await page.getByTestId("analyze-button").click();

    const screenStatus = page.getByTestId("screen-status");
    await expect(screenStatus).toBeVisible({ timeout: 5000 });
    await expect(screenStatus).toContainText("Complete", { timeout: 15000 });
    await expect(screenStatus).toContainText("3 tickers analyzed");
  });

  test("status=failed → failure message shown in screen-status", async ({ page }) => {
    await installFetchMock(page, {
      ...baseRoutes(),
      "/analyze": { status: 200, body: ANALYZE_SCREEN_FIXTURE },
      "/queue": { status: 200, body: QUEUE_FIXTURE_INITIAL },
      "/screen/2026-06-18_batch_screen": { status: 200, body: SCREEN_FAILED },
    });
    await page.goto("/analyze");

    await page.getByTestId("analyze-button").click();

    const screenStatus = page.getByTestId("screen-status");
    await expect(screenStatus).toBeVisible({ timeout: 5000 });
    await expect(screenStatus).toContainText("Screen step failed", { timeout: 10000 });
  });

  test("status=stalled → stalled message shown in screen-status", async ({ page }) => {
    await installFetchMock(page, {
      ...baseRoutes(),
      "/analyze": { status: 200, body: ANALYZE_SCREEN_FIXTURE },
      "/queue": { status: 200, body: QUEUE_FIXTURE_INITIAL },
      "/screen/2026-06-18_batch_screen": { status: 200, body: SCREEN_STALLED },
    });
    await page.goto("/analyze");

    await page.getByTestId("analyze-button").click();

    const screenStatus = page.getByTestId("screen-status");
    await expect(screenStatus).toBeVisible({ timeout: 5000 });
    await expect(screenStatus).toContainText("Stalled", { timeout: 10000 });
  });

  test("POST /analyze is called with the correct endpoint when clicking Analyze", async ({ page }) => {
    await installFetchMock(page, {
      ...baseRoutes(),
      "/analyze": { status: 200, body: ANALYZE_SCREEN_FIXTURE },
      "/queue": { status: 200, body: QUEUE_FIXTURE_INITIAL },
      "/screen/2026-06-18_batch_screen": { status: 200, body: SCREEN_SCREENING },
    });
    await page.goto("/analyze");

    await page.getByTestId("analyze-button").click();
    await expect(page.getByTestId("batch-id")).toBeVisible({ timeout: 5000 });

    const calls = await fetchCalls(page);
    const postAnalyze = calls.find((c) => c.method === "POST" && c.url.includes("/analyze"));
    expect(postAnalyze).toBeTruthy();
  });

  test("GET /screen is polled using the batch_id from POST /analyze response", async ({ page }) => {
    await installFetchMock(page, {
      ...baseRoutes(),
      "/analyze": { status: 200, body: ANALYZE_SCREEN_FIXTURE },
      "/queue": { status: 200, body: QUEUE_FIXTURE_INITIAL },
      "/screen/2026-06-18_batch_screen": { status: 200, body: SCREEN_SCREENING },
    });
    await page.goto("/analyze");

    await page.getByTestId("analyze-button").click();

    // screen-status appears only after the first /screen poll succeeds AND the
    // component renders "Discovering companies…".  Waiting for that text guarantees
    // at least one GET /screen call has been recorded in __fetchCalls.
    const screenStatus = page.getByTestId("screen-status");
    await expect(screenStatus).toContainText("Discovering companies", { timeout: 10000 });

    const calls = await fetchCalls(page);
    const screenCall = calls.find(
      (c) => c.method === "GET" && c.url.includes("/screen/2026-06-18_batch_screen"),
    );
    expect(screenCall).toBeTruthy();
  });
});

// ── AC14-4: Legacy mode — no themes → queue flow, no screen-status panel ──

test.describe("AC14-4: Legacy queue mode when no themes selected (no screen)", () => {
  test("Analyze with no themes → batch-id shown but screen-status panel NOT shown", async ({ page }) => {
    // Universe with no themes selected
    const emptyUniverse = { ...UNIVERSE_FIXTURE, themes: [] };
    await installFetchMock(page, {
      ...baseRoutes({
        "/universe": { status: 200, body: emptyUniverse },
      }),
      "/analyze": { status: 200, body: ANALYZE_QUEUE_FIXTURE }, // no mode:'screen'
      "/queue": { status: 200, body: QUEUE_FIXTURE_INITIAL },
    });
    await page.goto("/analyze");

    await page.getByTestId("analyze-button").click();

    await expect(page.getByTestId("batch-id")).toBeVisible({ timeout: 5000 });
    await expect(page.getByTestId("batch-id")).toContainText("2026-06-18_batch_queue");

    // screen-status must NOT be present in queue mode
    await expect(page.getByTestId("screen-status")).not.toBeVisible();
  });

  test("Analyze with no themes → queue-status panel IS shown", async ({ page }) => {
    const emptyUniverse = { ...UNIVERSE_FIXTURE, themes: [] };
    await installFetchMock(page, {
      ...baseRoutes({
        "/universe": { status: 200, body: emptyUniverse },
      }),
      "/analyze": { status: 200, body: ANALYZE_QUEUE_FIXTURE },
      "/queue": { status: 200, body: QUEUE_FIXTURE_INITIAL },
    });
    await page.goto("/analyze");

    await page.getByTestId("analyze-button").click();

    await expect(page.getByTestId("queue-status")).toBeVisible({ timeout: 8000 });
  });
});

// ── AC14-5: Regression — existing smoke tests still pass ──────────────────

test.describe("AC14-5 regression: paper-label and analyze button still work", () => {
  test.beforeEach(async ({ page }) => {
    await installFetchMock(page, {
      ...baseRoutes(),
      "/analyze": { status: 200, body: ANALYZE_QUEUE_FIXTURE },
      "/queue": { status: 200, body: QUEUE_FIXTURE_INITIAL },
    });
    await page.goto("/analyze");
  });

  test("shows paper-label", async ({ page }) => {
    await expect(page.getByTestId("paper-label")).toBeVisible();
    await expect(page.getByTestId("paper-label")).toContainText("Paper portfolio — no real orders");
  });

  test("analyze-button is visible and enabled", async ({ page }) => {
    const btn = page.getByTestId("analyze-button");
    await expect(btn).toBeVisible();
    await expect(btn).toBeEnabled();
  });
});

test.describe("AC14-5 regression: nav survives API failure on /analyze route", () => {
  test("nav links remain when all fetches fail", async ({ page }) => {
    await page.addInitScript(() => {
      window.fetch = async () => { throw new TypeError("Failed to fetch"); };
    });
    await page.goto("/analyze");
    await expect(page.getByRole("link", { name: "Analyze" })).toBeVisible();
    await expect(page.getByRole("link", { name: "Portfolio" })).toBeVisible();
  });
});
