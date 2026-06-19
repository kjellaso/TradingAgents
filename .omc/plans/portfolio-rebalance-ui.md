# Plan: Portfolio rebalance engine + Analyze-button UI

**Status:** pending approval
**Created:** 2026-06-18
**Mode:** direct (interview-gathered)
**Builds on:** `.omc/plans/claude-code-orchestration-refactor.md` (the file-store + scheduler + trade-loop + trade-orchestrate + outcomes already shipped)

---

## Requirements Summary

Evolve the shipped queue/loop system from "forever-polling per-ticker decisions" into an **on-demand + scheduled portfolio rebalancer with a real UI**:

- **Trigger model changes, infra does not.** No infinite spin. Two enqueue sources drop a `rebalance` job file:
  1. an **"Analyze"** button in the UI (one button), and
  2. a **cron every 2 days** (`scheduler.run_schedule`).
  The already-running interactive `trade-loop` `claude` session (listening on the queue) claims the job and runs the analysis. The enqueue side is pure file-write, no LLM — so the ToS-clean split holds (R1).
- **Paper portfolio ledger + auto target weights (chosen scope).** A simulated positions/cash ledger with live P&L. On a rebalance run the agents re-rate the universe; **deterministic Python maps each ticker's 5-tier rating → a target weight**, computes drift vs current weights, emits sized buy/sell orders, and applies them to the paper ledger.
- **New UI:** **TanStack Start (Solid)** + **DaisyUI**, built via the `/frontend-design:frontend-design` skill. Shows current holdings/trades, portfolio composition (current vs target weights), and performance (value/P&L/alpha over time). One action button: **Analyze**.
- **"Where to pick up" memory:** the **ledger file + a rolling portfolio summary** are the durable state (survive session restarts). The per-ticker memory files already exist; the run injects the current ledger snapshot + summary so agents reason about existing positions. No separate always-on requirement for correctness — state is on disk — though keeping the `trade-loop` session running is how an enqueued job actually gets processed.

**Backend split (baked in):** ledger + rebalance math live in **Python** (one source of truth, alongside store/outcomes/dataflows, no-LLM, deterministic), exposed as a small **JSON API**. The Solid UI is presentation + the Analyze enqueue call.

**Supersedes:** `app/ui/dashboard.py` (the T10 FastAPI HTML dashboard) — its store-reading logic is repurposed into the JSON API; HTML rendering retired.

**Out of scope:** real brokerage integration / real-money execution (paper only — must be labelled in the UI).

---

## Critical Constraint (unchanged from prior plan)

LLM work runs ONLY inside the interactive, human-started `trade-loop` `claude` session. The UI's Analyze button and the cron MUST only **write a job file** — never invoke the agents headlessly. Any FastAPI/Node process stays strictly no-LLM. This is load-bearing (R1).

---

## Target Architecture

```
┌──────────────────────────────────────┐        ┌─────────────────────────────────────┐
│  TanStack Start (Solid) + DaisyUI UI   │        │  CLAUDE CODE SESSION (subscription)  │
│  • holdings / weights vs target        │        │  trade-loop, listening on queue      │
│  • current trades, performance/P&L     │        │   claim `rebalance` job               │
│  • ONE button: "Analyze"               │        │    → trade-rebalance skill:           │
└───────────────┬────────────────────────┘        │       for each ticker in universe:    │
                │ HTTP (JSON)                       │         trade-orchestrate (reuse)     │
                ▼                                   │       → ratings                       │
┌──────────────────────────────────────┐  enqueue  │    → app/rebalance.py (DETERMINISTIC):│
│  PYTHON JSON API (FastAPI, NO LLM)     │ ────────▶ │       rating→target wt, drift, orders │
│  GET /portfolio /trades /performance   │  job file │    → app/ledger.py apply orders       │
│  GET /queue   POST /analyze            │ ◀──────── │    → write ledger + portfolio summary │
└───────────────┬────────────────────────┘  results └─────────────────────────────────────┘
                │ reads/writes
                ▼
   file store (existing) + portfolio/ledger.json, portfolio/trades.jsonl, portfolio/summary.md
   reuses: app/store.py, app/scheduler.py, app/outcomes.py, dataflows price fetch, rating.py
```

### New components

1. **`app/ledger.py`** — paper portfolio ledger (no LLM).
   - `Position(ticker, quantity, cost_basis)`, `Ledger(positions: dict, cash: float)`.
   - Persists to `portfolio/ledger.json` (under store root) via the store's atomic-write pattern; append-only `portfolio/trades.jsonl`.
   - `mark_to_market(price_fetcher)` → per-holding value + weight + unrealized P&L + total value (cash + holdings); `price_fetcher` injectable/offline-mockable (reuse the lazy `load_ohlcv` fetcher from `app/triggers.py:default_price_fetcher`).
   - `apply_orders(orders, prices)` → updates positions/cash, appends trades, recomputes cost basis.

2. **`app/rebalance.py`** — deterministic rebalance engine (no LLM).
   - `RATING_WEIGHTS` (configurable default): `Buy→2.0, Overweight→1.5, Hold→1.0, Underweight→0.5, Sell→0.0`.
   - `compute_targets(ratings, universe)` → normalize rating weights to sum ≤ 1 across the universe, apply `cash_buffer` (default 5%) and `max_position_weight` cap (default 25%).
   - `compute_orders(ledger, targets, prices, min_trade_pct=2%)` → drift = target − current weight; emit buy/sell orders sized to close drift, skipping drifts below `min_trade_pct` (anti-churn). Returns a `RebalancePlan` (before/after weights + orders).
   - Pure functions; rating taxonomy reused from `tradingagents/agents/utils/rating.py`.

3. **`app/api.py`** — FastAPI JSON API (no LLM; repurposes `app/ui/dashboard.py` store-reading code).
   - `GET /portfolio` → holdings, current vs target weights, cash, total value, P&L (from ledger.mark_to_market).
   - `GET /trades` → recent entries from `portfolio/trades.jsonl`.
   - `GET /performance` → time series of total value + alpha vs benchmark (reuse `app/outcomes.py` / `dataflows/returns.py`).
   - `GET /queue` → inbox/processing/done/failed counts (from store).
   - `POST /analyze` → enqueue a `{kind:"rebalance"}` job into `inbox/` (via `app/scheduler` / `app/store.enqueue`); returns job_id. **Writes a file only — no LLM.**
   - CORS enabled for the Solid dev server origin.

4. **`.claude/skills/trade-rebalance/`** — rebalance orchestration skill.
   - Claimed for a `rebalance` job. Builds the **universe** = current holdings ∪ configured watchlist.
   - Injects current ledger snapshot + `portfolio/summary.md` so agents know existing positions.
   - For each ticker: runs the existing **`trade-orchestrate`** skill (reuse) → collects the 5-tier rating (via `parse_rating`).
   - Calls `app/rebalance.py` → targets/drift/orders; `app/ledger.py` → apply; writes a rebalance decision record to the store and refreshes `portfolio/summary.md` (last rebalance date, holdings, target weights, one-paragraph rationale digest = the "where to pick up" memory).

5. **`frontend/`** — TanStack Start (Solid) + DaisyUI app, built via `/frontend-design:frontend-design`.
   - Views: Portfolio overview (holdings table w/ current vs target weight, value, P&L), Performance (value/P&L/alpha chart), Current trades (recent orders), prominent **Analyze** button → `POST /analyze` + a queue-status indicator so the user sees the job was picked up. Paper-portfolio label.

### Modifications

- **`app/scheduler.py`** — add a `rebalance` job kind; the every-2-day `run_schedule` enqueues ONE `rebalance` job (not per-ticker).
- **`.claude/skills/trade-loop/SKILL.md`** — route by job `kind`: `rebalance` → `trade-rebalance`; legacy single-ticker → `trade-orchestrate`.
- **Job schema (`app/store.py` enqueue payload)** — add optional `kind` (default `"single"`); `rebalance` jobs carry the universe/watchlist reference. Backward compatible.
- **`app/ui/dashboard.py`** — retire HTML rendering; migrate store-reading helpers into `app/api.py` (adapt its tests).

---

## Acceptance Criteria (testable)

1. `app/ledger.py`: applying a buy then a sell order updates quantity, cash, and cost basis correctly; `mark_to_market` with a mocked price fetcher returns expected per-holding weight, total value, and unrealized P&L (unit tests, exact values).
2. Ledger persistence is atomic and round-trips: save→load yields an identical `Ledger`; a simulated crash mid-write never leaves a half-written `ledger.json` (reuse store atomic-write; test).
3. `app/rebalance.compute_targets`: given ratings {Buy, Hold, Sell} over a 3-ticker universe, returns normalized weights honoring `cash_buffer` and `max_position_weight`, summing to ≤ (1 − cash_buffer); a Sell → 0 target (exact-value test).
4. `app/rebalance.compute_orders`: drift below `min_trade_pct` emits NO order (anti-churn); drift above emits a correctly-signed, correctly-sized order; `RebalancePlan` before/after weights are internally consistent (unit tests).
5. `POST /analyze` enqueues exactly one `rebalance` job into `inbox/` and the API process imports **zero** LLM clients (sys.modules subprocess-delta assertion, same pattern as `app/scheduler` tests). Double-click within the same day is idempotent (deterministic job_id).
6. `GET /portfolio`, `/trades`, `/performance`, `/queue` return correct JSON for a seeded temp store+ledger (FastAPI TestClient; assert shapes + values; assert no LLM import).
7. `trade-rebalance` end-to-end with the LLM step MOCKED: enqueue `rebalance` → claim → mocked per-ticker ratings → `rebalance.py` orders → `ledger.py` applied → ledger + `portfolio/summary.md` updated → a rebalance record written. Zero real LLM/network (integration test).
8. `trade-loop` routes a `kind:"rebalance"` job to `trade-rebalance` and a legacy job to `trade-orchestrate` (routing unit test on `loop_support`).
9. Frontend builds and runs: `npm run build` succeeds; the Analyze button issues `POST /analyze` (component/integration test or Playwright smoke); holdings/performance views render seeded API data. Paper-only label present.
10. Full Python suite + `ruff check .` green (incl. the migrated dashboard→api tests); legacy LangGraph path and the prior orchestration tests still pass (no regressions). Frontend lints/builds clean.

---

## Implementation Steps

### Phase 0 — Job-kind plumbing (small, unblocks both halves)
1. Extend `app/store.py` enqueue payload with optional `kind` (default `"single"`); update `loop_support` routing helper to expose `job.kind`. Tests.

### Phase 1 — Ledger + rebalance engine (Python, no-LLM, fully testable headless)
2. `app/ledger.py` — positions/cash, atomic persistence, mark-to-market, apply_orders, trades log. (AC1, AC2)
3. `app/rebalance.py` — rating→weight map, compute_targets, compute_orders, RebalancePlan. (AC3, AC4)

### Phase 2 — JSON API (replaces HTML dashboard)
4. `app/api.py` — migrate store-reading from `app/ui/dashboard.py`; add `/portfolio /trades /performance /queue` + `POST /analyze`; CORS; no-LLM. Retire `app/ui/dashboard.py` HTML, adapt its tests. (AC5, AC6)
5. Extend `app/scheduler.py` with the `rebalance` job kind + 2-day cadence enqueue. Test.

### Phase 3 — Rebalance orchestration skill
6. `.claude/skills/trade-rebalance/SKILL.md` — universe build, ledger/summary injection, per-ticker `trade-orchestrate` reuse, call rebalance.py + ledger.py, write rebalance record + refresh `portfolio/summary.md`. Testable glue in `app/rebalance_support.py` (mockable). (AC7)
7. Update `.claude/skills/trade-loop/SKILL.md` to route by `kind`. (AC8)

### Phase 4 — Frontend (via /frontend-design)
8. Invoke `/frontend-design:frontend-design` to build `frontend/` (TanStack Start Solid + DaisyUI): portfolio overview, performance, trades, Analyze button → `POST /analyze`, queue indicator, paper-only labelling. Wire to the Python API (dev proxy / CORS). (AC9)

### Phase 5 — Integration + verify
9. End-to-end (mocked LLM) enqueue→rebalance→ledger→API→UI-data path; full `pytest` + `ruff check .` green, no regressions; frontend build/lint green. (AC10)

---

## Risks and Mitigations

- **R1 — ToS / headless (HIGH, unchanged).** Analyze + cron must only write job files; API/Node stay no-LLM; the interactive `trade-loop` session does all LLM work. *Mitigation:* AC5/AC6 assert no-LLM imports in the API; carry the prior plan's R1 caveat (verify current Anthropic terms).
- **R2 — Naive rating→weight mapping (MEDIUM).** Conviction→weight is a heuristic, not real portfolio optimization (no risk model, covariance, vol targeting). *Mitigation:* document explicitly; make `RATING_WEIGHTS`, `cash_buffer`, `max_position_weight`, `min_trade_pct` configurable; isolate in `rebalance.py` so a smarter optimizer can replace it.
- **R3 — Rebalance churn / over-trading (MEDIUM).** Small drifts each run cause needless trades. *Mitigation:* `min_trade_pct` threshold + `cash_buffer`; AC4 tests anti-churn.
- **R4 — Ledger corruption / concurrency (MEDIUM).** Two rebalance jobs or a crash mid-apply corrupts the ledger. *Mitigation:* atomic writes (reuse store pattern); date-based idempotent job_id dedupes; orders applied transactionally; AC2.
- **R5 — Pricing dependency (MEDIUM).** Valuation needs live prices; vendor flakiness/offline. *Mitigation:* injectable price fetcher (reuse triggers' lazy fetcher), offline-mockable in all tests; degrade gracefully (skip valuation, keep last known).
- **R6 — TanStack Start (Solid) maturity (MEDIUM).** It's the newest of the considered frameworks. *Mitigation:* keep all logic in the Python API behind a clean JSON contract so the frontend is thin and swappable; `/frontend-design` handles idioms; pin versions.
- **R7 — Paper vs real confusion (LOW but important).** Users may think trades are real. *Mitigation:* explicit "Paper portfolio — no real orders" labelling in UI (AC9) and API docs.
- **R8 — Universe scope creep (LOW).** Rebalancing a large universe = many per-ticker LLM runs per Analyze. *Mitigation:* universe = holdings ∪ a bounded watchlist; document the per-run cost; serial processing.

---

## Verification Steps

1. `pytest` full suite + `ruff check .` (in a `.[dev,ui,mcp]` venv) — green, no regressions vs the prior 555-pass baseline plus new tests.
2. Ledger unit tests (AC1–AC2), rebalance engine tests (AC3–AC4) — exact-value assertions.
3. API tests via FastAPI TestClient (AC5–AC6) incl. no-LLM subprocess assertion on `POST /analyze`.
4. Mocked end-to-end rebalance integration (AC7) + loop routing (AC8).
5. Frontend: `npm install && npm run build && npm run lint` clean; Analyze-button → `POST /analyze` exercised (component test or Playwright smoke) (AC9).
6. Manual (deferred, like prior AC1): real Analyze in an interactive `claude` session (no `ANTHROPIC_API_KEY`) → job processed → ledger + UI update.

---

## Open decisions (sensible defaults chosen; change at execution time)

- **Rating→weight:** Buy 2.0 / Overweight 1.5 / Hold 1.0 / Underweight 0.5 / Sell 0.0, normalized; cash_buffer 5%; max_position_weight 25%; min_trade_pct 2%. All configurable.
- **Universe:** current holdings ∪ configured watchlist file.
- **Ledger location:** `portfolio/` under the existing store root (`~/.tradingagents/queue/` default).
- **Initial capital:** configurable starting cash (default e.g. $100k paper).
- **API host/port + CORS origin:** localhost defaults; dev proxy for the Solid app.

---

## RALPLAN-DR Deliberation (deliberate mode)

### Principles
1. **Keep the LLM/non-LLM split sacred** — all agent work inside the interactive `trade-loop` session; everything else deterministic Python. Preserves the ToS-clean cost model and testability.
2. **Determinism where money is computed** — ledger + weight/order math is pure, exact-value-tested Python; agents only emit ratings/conviction, never position sizes.
3. **Reuse over rebuild** — extend the shipped store/scheduler/loop/orchestrate/outcomes; add only ledger, rebalance, API, rebalance skill, frontend.
4. **Thin frontend over a clean JSON contract** — UI carries no business logic; framework is swappable.
5. **Paper-safe by default** — no real-money path; explicit labelling; the rebalance heuristic is an isolated, replaceable module.

### Decision Drivers (top 3)
1. **Cost/ToS** — must ride the subscription via the interactive session; triggers are enqueue-only.
2. **Correctness & auditability of financial state** — ledger and orders must be deterministic and crash-safe.
3. **Time-to-usable internal dashboard** with minimal new surface area.

### Viable Options
- **Option A — Python engine + JSON API + Solid UI (CHOSEN).** Ledger/rebalance math in Python behind a JSON API; Solid/DaisyUI UI presents + Analyze enqueues; new `trade-rebalance` skill reuses `trade-orchestrate` per ticker.
  *Pros:* clean LLM/non-LLM split; deterministic, testable money math co-located with the store/dataflows; max reuse; swappable UI. *Cons:* two languages (Py + TS); new domain logic; conviction→weight is a heuristic.
- **Option B — All-in-Node (TanStack Start server owns ledger + store + trigger).**
  *Pros:* one language for UI+server; fewer processes. *Cons:* splits/duplicates financial logic away from the Python store/`dataflows`/`outcomes` (two sources of truth for pricing/returns); poor reuse of shipped Python; higher ToS-regression risk (server function tempted to call agents directly). **Rejected** — violates Principles 1–3.
- **Option C — Decisions-view-only dashboard, no ledger.**
  *Pros:* minimal build, reuses everything as-is. *Cons:* does not meet the chosen requirement (ledger + auto target weights). **Invalidated by requirement** (user explicitly chose the full ledger + target-weight scope).

### Pre-mortem (3 failure scenarios)
1. **Ledger corruption / double-apply.** A crash mid-apply or two concurrent rebalance jobs double-applies orders; the ledger silently diverges from the trades log → wrong P&L. *Mitigations:* atomic writes (store pattern); date-based idempotent job_id; orders applied as one transaction; a **reconcile-on-load invariant** (`replay(trades.jsonl)` must equal `ledger.json` positions/cash) that raises on mismatch (AC2 extended).
2. **Churn / unmodeled transaction cost.** Naive rating→weight flips holdings each run → unrealistic turnover; with no cost modeled, P&L is falsely flattering. *Mitigations:* `min_trade_pct` + `cash_buffer`; model a simple per-trade cost (configurable bps) so paper P&L is not naively optimistic; document the heuristic's limits (R2).
3. **ToS regression via the button.** To make Analyze feel "instant," someone wires it to call agents headlessly (Agent SDK / `claude -p`) → billing/ToS breach. *Mitigations:* `POST /analyze` no-LLM subprocess assertion (AC5); explicit architectural comment in `api.py`; the button only writes a job file; queue indicator sets the UX expectation of async processing.

### Expanded Test Plan
- **Unit:** ledger apply/mark-to-market (incl. trades-replay reconciliation), `compute_targets` (normalization, cash_buffer, max_position cap, Sell→0), `compute_orders` (anti-churn threshold, sign/size, before/after consistency), rating→weight map, transaction-cost application. (AC1–AC4)
- **Integration:** `POST /analyze` enqueue + no-LLM subprocess-delta assertion; API JSON shape/value tests over a seeded temp store+ledger; `trade-loop` job-kind routing; mocked `trade-rebalance` orchestration enqueue→ratings→orders→ledger→summary. (AC5–AC8)
- **E2E:** frontend `npm run build` + Playwright smoke (Analyze → `POST /analyze` → queue indicator updates; holdings/performance render seeded API data); mocked full enqueue→rebalance→ledger→API→UI-data path. (AC9)
- **Observability:** each rebalance writes a structured record (universe, per-ticker ratings, current vs target weights, orders, resulting cash/total value) + refreshes `portfolio/summary.md`; ledger reconciliation result logged on every load; queue depth + last-rebalance timestamp surfaced in the UI.

## Suggested next step

Multi-workstream (Python engine + API + skill + JS frontend). Execution: **`/team`** (parallelize: ledger/rebalance, API, skill, frontend) — with the **frontend workstream delegated to `/frontend-design:frontend-design`**. Given the new financial logic (R2–R4), an **architect + critic consensus review** (`/plan --consensus --deliberate`) on this plan before execution is recommended.
