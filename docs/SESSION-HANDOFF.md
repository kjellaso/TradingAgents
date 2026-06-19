# TradingAgents — Session Handoff

> Durable handoff for continuing in a fresh session. Read this first, then
> `git status` + `.omc/plans/*.md` for the original plans. Everything below is
> implemented and on disk (currently **untracked / uncommitted**).

## 1. Goal / why this exists

Turn the API-key-driven TradingAgents (LangGraph + paid LLM API) into a system whose
**LLM work runs on the user's interactive Claude Code subscription** (no API key), with:

1. A **file/SQLite job queue** the agents process, decoupled from a no-LLM Python app.
2. A **paper portfolio + rebalancing engine** (positions, cash, P&L, target weights).
3. A **web UI** (one "Analyze" button + portfolio/performance/trades/backtest views).
4. **Strategy selection** (value / signal / fast) that biases the agent debate.
5. **Walk-forward backtesting** with a hard **no-lookahead** guarantee, gated to
   Alpha Vantage (point-in-time data).

**Load-bearing constraint (R1):** LLM work happens ONLY inside an interactive,
human-started `claude` session (the `trade-loop` skill). The no-LLM app (scheduler,
API, triggers, outcomes, ledger, rebalance) only reads/writes the store — never calls
agents headlessly. Headless/Agent-SDK automation = ToS gray-area + full-rate billing,
so it is deliberately avoided.

## 2. Architecture

```
Browser UI (TanStack Solid + DaisyUI)  ──HTTP(JSON)──▶  Python JSON API (FastAPI, NO LLM)
  Portfolio / Performance / Trades /                      GET /portfolio /trades /performance
  Backtest / Analyze(+strategy)                           GET /queue /strategies /backtests/...
        ▲                                                  POST /analyze?strategy=  → write job rows
        │ reads                                                    │  (SQLite, WAL)
        └─────────────────────  one SQLite DB  ◀───────────────────┘
                    jobs · decisions · outcomes · positions · trades · ledger_meta ·
                    batches · rebalances · portfolio_summary · backtest_runs · backtest_equity
                                              ▲ claims/writes
   CLAUDE CODE SESSION (subscription, interactive)
   trade-loop skill → claim job:
     kind=single          → trade-orchestrate skill (12 persona subagents, 4-phase debate)
     kind=rebalance-apply → python -m app.rebalance_apply <batch_id>  (deterministic, NO LLM)
```

The "Analyze" flow (architect synthesis): `POST /analyze` enqueues **N per-ticker
`single` jobs** (universe = holdings ∪ watchlist) + **one `rebalance-apply` job**. The
interactive loop runs the 12-agent debate per ticker; the deterministic apply job then
maps the 5-tier ratings → target weights → orders and applies them to the ledger in one
transaction.

## 3. What's built (all tested; full suite ~741 passed / 2 skipped, ruff clean)

### Python — no-LLM app half (`app/`)
- **`store.py`** — `Store` ABC (enqueue/claim/write_decision/fail/write_outcome/reclaim_stale
  + read API: list_decisions/get_decision/latest_decision/latest_decision_date/
  iter_undecided_outcomes/list_outcomes/queue_counts/has_open_job) + `FileStore` (kept for
  parity tests).
- **`sqlite_store.py`** — `SqliteStore(Store)` = production store. WAL, transactional
  `claim` (BEGIN IMMEDIATE), `_write` with write-lock + bounded SQLITE_BUSY retry,
  partial UNIQUE index (one open `rebalance-apply` per trade_date → idempotent /analyze),
  idempotent **schema self-migration** (`_migrate`/`_ensure_column`). `connect()` is the
  shared connection helper; `DEFAULT_DB_PATH = ~/.tradingagents/tradingagents.db`.
- **`scheduler.py`** — enqueue_ticker/from_watchlist/run_schedule + `enqueue_rebalance_batch`
  (creates batch + N singles + apply job; persists `strategy`; idempotent per day).
- **`ledger.py`** — paper positions/cash/P&L; `mark_to_market(price_fetcher)`;
  `apply_orders` atomic (single ledger-mutator). Default initial cash $100k.
- **`rebalance.py`** — pure: `RATING_WEIGHTS` (Buy 2.0…Sell 0.0), `compute_targets`
  (cash_buffer, max_position_weight cap, all-Sell→cash), `compute_orders` (min_trade_pct
  anti-churn, cost_bps).
- **`rebalance_apply.py`** — deterministic apply job (CLI `python -m app.rebalance_apply
  <batch_id>`): completion barrier (terminal at done+failed==N), **failed ticker HELD at
  current weight** (no surprise trade), abort bound, atomic ledger apply, writes rebalance
  record + refreshes portfolio_summary. Zero LLM.
- **`outcomes.py`** + `tradingagents/dataflows/returns.py` — realized return/alpha vs
  benchmark (extracted from trading_graph, LLM-free).
- **`triggers.py`** — re-analysis rules (stale/price-move/news) → enqueue. No LLM.
- **`orchestrate_support.py`** — deterministic glue for the orchestration skill
  (load_past_context, schema validation, parse_rating, persist_decision,
  `strategy_brief_for_job`).
- **`loop_support.py`** — loop driver glue (claim/route by kind/run-one-job, crash-safe).
- **`strategy.py`** — `STRATEGIES=(value,signal,fast)`, `normalize_strategy`,
  `strategy_brief` (prompt directive per strategy; `fast` honestly disclaims intraday).
- **`backtest.py`** — walk-forward `run_backtest` (no-lookahead, AV-gated via
  `_assert_alpha_vantage` incl. tool_vendors; `require_alpha_vantage=False` for mechanical
  runs), equity curve, `momentum_decision_fn` (no-LLM rule), persistence
  (`save_backtest`/`list_backtests`/`load_equity`).
- **`backtest_cli.py`** — `python -m app.backtest_cli --universe ... --start ... --end ...`
  momentum backtest over yfinance (point-in-time), saves a run for the UI.
- **`api.py`** — FastAPI JSON (NO LLM). Endpoints: GET `/portfolio` `/trades` `/performance`
  `/queue` `/strategies` `/backtests` `/backtests/{run_id}/equity`; POST `/analyze?strategy=`.
  Env overrides: `TRADINGAGENTS_DB`, `TRADINGAGENTS_WATCHLIST`, `TRADINGAGENTS_STRATEGY`.
  CORS open (local single-user). Lazy module-level `app` (no DB open at import).

### No-lookahead trust core
`tradingagents/dataflows/interface.py::route_to_vendor` clamps EVERY data call to
`config["backtest_as_of"]` when set (leading-date-prefix regex → timestamps clamped too).
Backtests are AV-gated because Alpha Vantage's path is point-in-time (fundamentals filtered
to `fiscalDateEnding <= curr_date`, news/prices bounded by date); yfinance returns latest
fundamentals → barred. AV `get_fundamentals` (OVERVIEW) is **withheld** in backtest mode
(latest-only → lookahead).

### Claude Code skills + agents (`.claude/`)
- `agents/*.md` — 12 persona subagents (analysts, researchers, managers, trader, risk).
- `skills/trade-orchestrate/SKILL.md` — 4-phase debate for one job; injects past-context +
  **strategy brief**; writes decision via orchestrate_support.
- `skills/trade-loop/SKILL.md` — endless ralph loop: claim → route by kind → run → poll.
  MUST run interactively, no `ANTHROPIC_API_KEY`.

### Frontend (`frontend/`, TanStack Solid Router SPA + DaisyUI)
Views: **Portfolio** (holdings table, weights vs target, P&L, refresh), **Performance**
(value chart, alpha), **Trades**, **Backtest** (equity-curve chart + run summary),
**Analyze** (strategy dropdown + Analyze button → POST /analyze, queue polling). Paper
banner everywhere. API base via `VITE_API_BASE_URL` (default http://localhost:8000).
`npm run dev | build | lint | test` (Playwright smoke).

## 4. How to run

```bash
# Backend (no-LLM) on a chosen DB:
TRADINGAGENTS_DB=/tmp/ta.db TRADINGAGENTS_WATCHLIST=AAPL,MSFT,NVDA \
  .venv/bin/python -m uvicorn app.api:app --host 127.0.0.1 --port 8000
# Frontend:
cd frontend && VITE_API_BASE_URL=http://127.0.0.1:8000 npm run dev   # → http://localhost:3002
# Tests:
.venv/bin/python -m pytest -q      # ~741 passed / 2 skipped
.venv/bin/ruff check .             # clean
# Backtest (no quota, mechanical, proves rebalancing):
.venv/bin/python -m app.backtest_cli --universe AAPL,MSFT,NVDA,GOOGL \
  --start 2024-06-03 --end 2025-06-02 --step 2 --db /tmp/ta_bt.db
```

The real per-ticker debate is driven by a human in an interactive `claude` session running
the `trade-loop` skill (subscription, no API key).

## 5. Verified

- Full Python suite green; ruff clean; frontend build/lint/Playwright green.
- Legacy LangGraph + API-key path still imports/runs.
- **Live UI run:** Analyze (strategy=signal) → 3 single jobs + apply → decisions → apply →
  portfolio rendered 25/25/25 + 25% cash at real prices.
- **Rebalancing verified:** 1-year momentum backtest = 161 trades, holdings rotated each
  period (incl. going 100% cash), equity curve shown in the Backtest UI tab.
- Multiple independent code-review passes; all CRITICAL/HIGH fixed.

## 6. Known gaps / next steps

- **UI bugs when clicking buttons (REPORTED, NEXT TASK):** user hits errors clicking around
  the live UI. Need a thorough click-through of every interactive element across all 5
  views (esp. error/empty states, refresh, decision detail links, strategy select, analyze,
  backtest view) to reproduce, then fix → review → test loop until clean over several passes.
  Likely suspects: API not running / CORS / a view fetching a shape it doesn't get / empty
  data states / a route param edge.
- **Live trustworthy AV backtest** not yet run (free tier ≈ 1 ticker/day; needs premium AV).
  Harness + gating + clamp are ready.
- **Strategy → live agent prompt** is wired in the SKILL (reads batch strategy, prepends
  brief) but only exercised in a real interactive debate, not unit-tested end-to-end.
- All work is **untracked/uncommitted** — decide on a branch + commit.
- Minor accepted nits: calendar-day backtest stepping (non-trading days carry forward);
  `default_price_fetcher` uses yfinance (PIT) even under the AV gate (documented).

## 7. Plans on disk
- `.omc/plans/claude-code-orchestration-refactor.md` — phase 1 (queue/loop/personas).
- `.omc/plans/portfolio-rebalance-ui.md` — phase 2 (ledger/rebalance/API/UI) + RALPLAN-DR + ADR.
- `/Users/kjellaso/.claude/plans/transient-knitting-storm.md` — the approved SQLite plan.
