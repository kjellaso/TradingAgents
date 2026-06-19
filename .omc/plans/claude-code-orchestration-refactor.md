# Plan: Move TradingAgents orchestration into Claude Code

**Status:** pending approval
**Created:** 2026-06-18
**Mode:** direct (interview-gathered)

---

## Requirements Summary

Refactor TradingAgents so the LLM work runs on the user's **Claude Code subscription** instead of a paid LLM API key. Achieve this by inverting ownership of orchestration:

- **Claude Code** becomes the analysis engine. The 12 trading personas become Claude Code **subagents**; the LangGraph 4-phase debate becomes a Claude Code **orchestration skill**. A long-running Claude Code session runs in an **endless ralph-style loop** (no end criteria): poll a shared store for new analysis jobs → run the debate → write the structured decision back → idle → repeat.
- **A new pure-Python app** (no LLM, runs free as cron/daemon) owns everything else: a **scheduler** that enqueues jobs, an **outcome tracker** (realized return vs benchmark), a **decision/portfolio store**, a **UI/dashboard**, and **re-analysis triggers**.
- The two halves communicate only through a shared **store**. **v1 = plain files on disk** (no DB setup — keep the first version dead simple); SQLite is a later upgrade once the loop is proven. The app never invokes Claude Code; it writes job files, and the always-on Claude Code session picks them up.

**Reuse, do not rewrite** the valuable non-LLM Python already in the repo:
- `tradingagents/dataflows/` — vendor routing + indicator math (yfinance, alpha_vantage, FRED, Polymarket)
- `tradingagents/agents/utils/memory.py` — realized-return + alpha reflection log
- `tradingagents/graph/signal_processing.py` + `agents/utils/rating.py` — deterministic rating extraction
- Persona system prompts already authored in `tradingagents/agents/**/*.py`

**Explicitly out of scope / accepted tradeoffs:** loss of LangGraph deterministic control flow; reduced reproducibility; ToS gray-area for a continuously-looping interactive session (see Risks R1).

---

## Critical Constraint (read first)

The cost goal only holds because the work runs inside an **interactive, human-started `claude` session**. The moment anything fires the agents **headlessly** (Agent SDK, `claude -p` from cron), Anthropic terms route it to the programmatic credit pool billed at **full API rates** — defeating the goal and entering a ToS violation.

Therefore the architecture **must** keep the LLM step inside the looping `claude` session and keep the scheduler/app strictly non-LLM. This is the load-bearing design rule; every step below respects it.

---

## Target Architecture

```
┌─────────────────────────────────────────┐         ┌──────────────────────────────────────┐
│  PYTHON APP  (cron/daemon, no LLM, free)  │         │  CLAUDE CODE SESSION (subscription)    │
│                                           │         │  long-running ralph loop, no end       │
│  • scheduler  → enqueue jobs              │  jobs   │                                        │
│  • re-analysis trigger (stale/move/news)  │ ──────▶ │  poll store for status=pending         │
│  • outcome tracker (returns vs benchmark) │ SQLite  │    → run orchestration skill           │
│  • decision/portfolio store               │ ◀────── │       → 4-phase persona debate         │
│  • UI / dashboard                         │ results │       → structured decision            │
│                                           │         │    → write result, mark done           │
│  reuses: dataflows/, memory.py, rating    │         │    → idle until new pending            │
└─────────────────────────────────────────┘         └──────────────────────────────────────┘
                         │                                          │
                         └─── shared store (v1 = files on disk: inbox/processing/done) ──┘
                                   data tools exposed via one MCP server
```

### Components

1. **Shared store (v1 = files on disk).** No DB setup — the contract between halves is a directory tree of JSON files. Status is encoded by **which directory** a job lives in; the loop claims a job by an **atomic `os.rename`** from `inbox/` → `processing/` (atomic on one filesystem, gives crash-safe exactly-once with zero locking). Layout (default under `~/.tradingagents/queue/`, configurable):
   - `inbox/<job_id>.json` — pending job: `{id, ticker, trade_date, asset_type, priority, reason, created_at}`
   - `processing/<job_id>.json` — claimed (in progress)
   - `done/<job_id>.json` — finished; decision written alongside as `done/<job_id>.decision.json` `{job_id, ticker, trade_date, rating, executive_summary, investment_thesis, price_target, time_horizon, raw}` (+ a human-readable `.md`)
   - `failed/<job_id>.json` — failed, with `error` field
   - `outcomes/<job_id>.json` — `{holding_days, raw_return, alpha_return, benchmark, resolved_at}` (written later by the app's outcome tracker)
   `job_id` is `<trade_date>_<ticker>` so re-enqueue is naturally idempotent.
   **Later upgrade (out of v1 scope):** swap this file store behind a small `Store` interface for SQLite when querying/UI needs outgrow the filesystem. The `Store` interface is defined in v1 so the swap is local.

2. **MCP data-tools server** (`mcp_server/tradingagents_tools.py`, net-new). Wraps the existing `tradingagents/agents/utils/agent_utils.py` tool functions (`get_stock_data`, `get_indicators`, `get_verified_market_snapshot`, `get_news`, `get_global_news`, `get_insider_transactions`, `get_macro_indicators`, `get_prediction_markets`, `get_fundamentals`, `get_balance_sheet`, `get_cashflow`, `get_income_statement`) as MCP tools. These functions are already provider-agnostic Python — the MCP server is a thin adapter, not a rewrite. Registered in the project `.mcp.json` / Claude Code settings.

3. **Claude Code personas** (`.claude/agents/*.md`, net-new, 12 files). One subagent per persona, system prompt ported verbatim from the existing factories:
   - analysts: market (`agents/analysts/market_analyst.py:24`), sentiment, news, fundamentals
   - researchers: bull, bear; manager: research-manager
   - trader
   - risk: aggressive, conservative, neutral; manager: portfolio-manager
   Each analyst subagent is granted the MCP data tools; debate/manager subagents are read-only over the shared state passed in their prompt.

4. **Orchestration skill** (`.claude/skills/trade-orchestrate/`, net-new). Encodes the 4-phase flow currently in `tradingagents/graph/setup.py`:
   - Phase 1: fan out the 4 analyst subagents (parallel), collect reports
   - Phase 2: bull/bear debate (≤ `max_debate_rounds`), research-manager synthesizes `investment_plan`
   - Phase 3: trader produces `trader_investment_plan`
   - Phase 4: aggressive/conservative/neutral debate (≤ `max_risk_discuss_rounds`), portfolio-manager produces `final_trade_decision`
   - Injects `get_past_context()` from `memory.py` at start; writes structured decision to the store at end.
   Subagent outputs are validated against the existing Pydantic schemas (`tradingagents/agents/schemas.py`); rating extracted via existing `parse_rating()` — keeps determinism where it matters.

5. **Loop driver** (`.claude/skills/trade-loop/` or a documented `/loop` invocation, net-new). The endless ralph loop: claim one `pending` job (atomic `UPDATE ... status=in_progress`), invoke the orchestration skill, write result + `status=done` (or `failed` with error), then poll again. **Each job runs with fresh/cleared context** (sub-run per job) so the forever-session does not accumulate context and die. Crash-safe via job status; supervisor restarts the `claude` session if it exits.

6. **Python app** (`app/`, net-new, no LLM):
   - `app/scheduler.py` — enqueue jobs on schedule/event
   - `app/outcomes.py` — wraps existing `memory.py` + `_fetch_returns()`/`_resolve_benchmark()` logic (`graph/trading_graph.py:203-307`) to resolve realized returns and write `outcomes`
   - `app/triggers.py` — re-analysis rules (stale N days, |move| > X%, new news) → enqueue
   - `app/ui/` — dashboard over the store (read-only first; framework TBD, default FastAPI + simple HTML)

---

## Acceptance Criteria (testable)

1. With **no `ANTHROPIC_API_KEY` set** and a logged-in `claude` CLI, the loop processes a job from `inbox/` end-to-end and writes a `done/<job_id>.decision.json` with a valid 5-tier rating. *(verifies subscription path, no key)*
2. The MCP server returns identical data to direct Python calls: for a fixed ticker/date, `get_indicators` via MCP == `get_indicators(...)` Python output (byte-equal after normalization). *(verifies no-rewrite reuse)*
3. Each of the 12 subagent prompt files contains the persona's system prompt text matching its source factory (no semantic drift) — checked by a string-presence test against the source `.py`.
4. Orchestration skill produces all four staged artifacts (`market/sentiment/news/fundamentals` reports, `investment_plan`, `trader_investment_plan`, `final_trade_decision`) for one job; each manager output parses against its Pydantic schema.
5. `parse_rating()` extracts a rating ∈ {Buy, Overweight, Hold, Underweight, Sell} from the portfolio-manager output in ≥ 95% of runs over a 20-run sample; failures fall back without crashing the loop.
6. Loop is crash-safe: killing the `claude` process mid-job leaves the job in `processing/`; a restart re-claims stale `processing/` jobs and completes exactly once (no duplicate `done/<job_id>.decision.json`).
7. Loop is context-stable: processing 10 sequential jobs in one session does not grow per-job latency unboundedly (each job in fresh context). *(verifies forever-loop viability)*
8. App scheduler drops a file in `inbox/` that the running loop picks up within one poll interval (default ≤ 30s) with **zero LLM calls in the app process** (assert no anthropic/openai client import path executed).
9. Outcome tracker resolves a past decision from `done/`: given a decision ≥ holding_days old, writes `outcomes/<job_id>.json` with `raw_return` and `alpha_return` matching the existing `memory.py` computation for the same inputs.
10. Full repo still passes `ruff check` and `pytest`; the legacy LangGraph + API-key path remains runnable unchanged (parallel, not deleted).

---

## Implementation Steps

> Build in dependency order. The legacy LangGraph path stays intact throughout (fallback + reference). Each step is independently verifiable.

### Phase 0 — Store + MCP foundation (no behavior change)
1. Add `app/store.py`: a small `Store` interface + **file-backed v1 implementation** — `inbox/processing/done/failed/outcomes` dirs, `enqueue()`, atomic `claim()` via `os.rename`, `write_decision()`, `write_outcome()`. No DB. (SQLite impl deferred behind the same interface.)
2. Add `mcp_server/tradingagents_tools.py`: MCP server exposing the 12 data-tool functions from `agents/utils/agent_utils.py`. Thin adapters only.
3. Register MCP server in project `.mcp.json`. Verify each tool callable from a `claude` session.
   → *Verifies AC2.*

### Phase 1 — Personas as subagents
4. Generate 12 `.claude/agents/<persona>.md` files. Port each system prompt from its source factory verbatim. Grant analyst subagents the MCP tools; debate/manager subagents none.
5. Add a test asserting each persona file embeds its source prompt text.
   → *Verifies AC3.*

### Phase 2 — Orchestration skill
6. Add `.claude/skills/trade-orchestrate/SKILL.md` encoding the 4-phase flow (mirror `graph/setup.py` + `conditional_logic.py`), including `get_past_context()` injection and schema validation of manager outputs via `agents/schemas.py` + `parse_rating()`.
7. Skill writes `final_trade_decision` → `decisions` table.
   → *Verifies AC4, AC5.*

### Phase 3 — Loop driver
8. Add `.claude/skills/trade-loop/SKILL.md`: claim-one-job → run orchestrate skill in fresh context → write result/status → poll. Atomic claim; exactly-once write keyed on `job_id`.
9. Add a small supervisor doc/script (`scripts/run_loop.sh`) that (re)starts the `claude` loop session and documents how a human launches it.
   → *Verifies AC1, AC6, AC7.*

### Phase 4 — Python app (no LLM)
10. `app/scheduler.py` — enqueue jobs (CLI + cron-friendly entrypoint).
11. `app/outcomes.py` — wrap `memory.py` + return/benchmark logic from `graph/trading_graph.py:203-307`; resolve outcomes, write `outcomes`.
12. `app/triggers.py` — re-analysis rules → enqueue.
13. `app/ui/` — read-only dashboard over the store (default FastAPI + minimal HTML; confirm framework at execution time).
    → *Verifies AC8, AC9.*

### Phase 5 — Integration + hardening
14. End-to-end test: scheduler enqueues → loop processes (mocked/stubbed subagents in CI) → decision written → outcome resolved.
15. `ruff check` + `pytest` green; confirm legacy path untouched.
    → *Verifies AC10.*

---

## Risks and Mitigations

- **R1 — ToS / billing gray area (HIGH).** A *continuously looping* interactive session may be viewed by Anthropic as automation rather than interactive use, risking the full-rate programmatic credit pool or account action. *Mitigation:* keep it a single human-started session on the user's machine under their login; document the risk; user has explicitly accepted it. **Verify current Anthropic terms before relying on this** — the pricing/ToS specifics in this plan are from a 2026 research pass and must be re-confirmed. No automated/headless fallback is built into the default path.
- **R2 — Forever-session context exhaustion / crashes (HIGH).** A session running indefinitely will hit context limits or crash. *Mitigation:* per-job fresh context (sub-run), stateless-between-jobs design (all state in the store), supervisor restart, job-status crash recovery (AC6, AC7).
- **R3 — Loss of deterministic control flow (MEDIUM).** LLM-driven orchestration is less reproducible than LangGraph's state machine. *Mitigation:* keep structured Pydantic schemas + deterministic `parse_rating()`; validate every manager output; pin debate-round counts; snapshot raw outputs to `decisions.raw_json` for audit.
- **R4 — Subscription rate limits / fair-use throttling (MEDIUM).** Heavy continuous use may throttle. *Mitigation:* serial job processing by default; configurable poll interval and inter-job delay; surface throttle errors as `failed` jobs, not crashes.
- **R5 — MCP adapter drift (LOW).** MCP wrappers diverge from underlying functions. *Mitigation:* adapters are pass-through; AC2 equivalence test guards it.
- **R6 — Double-processing / lost jobs (MEDIUM).** Concurrency bug claims a job twice. *Mitigation:* atomic `os.rename` claim (only one rename of a given file succeeds); deterministic `job_id` = `<date>_<ticker>` so re-enqueue overwrites rather than duplicates; decision keyed by `job_id`; AC6.
- **R7 — Persona prompt drift (LOW).** Ported prompts diverge from source over time. *Mitigation:* AC3 string-presence test; single source-of-truth note in each agent file.

---

## Verification Steps

1. `pytest` (new tests for store, MCP equivalence, persona prompts, rating extraction, loop crash-recovery, app/no-LLM assertion) — all green.
2. `ruff check` — clean.
3. Manual E2E with `ANTHROPIC_API_KEY` unset + logged-in `claude`: enqueue one job, start loop, observe `decisions` row + valid rating (AC1).
4. MCP equivalence run for a fixed ticker/date (AC2).
5. Kill-and-restart drill mid-job; confirm exactly-once completion (AC6).
6. 10-job sequential run; confirm stable per-job latency (AC7).
7. Outcome resolution check against `memory.py` for a known prior decision (AC9).
8. Confirm legacy LangGraph path still runs: `python main.py` (or CLI) with an API key (AC10).

---

## Open decisions for execution time (sensible defaults chosen)

- **Store:** **v1 = files on disk** (`inbox/processing/done/failed/outcomes` dirs, atomic `os.rename` claim) — no DB setup, keeps the first version simple. SQLite deferred behind the `Store` interface for when querying/UI outgrow the filesystem.
- **UI framework:** default FastAPI + minimal HTML; swap if user prefers Streamlit/Next.
- **Poll interval:** default 30s; configurable.
- **Concurrency:** serial (one job at a time) by default to respect rate limits; analyst fan-out within a job stays parallel.

---

## Suggested next step

This is a multi-week build touching new app code, MCP, subagents, and skills. Recommended execution path: **`/team`** (parallel agents across the staged pipeline) or **`/oh-my-claudecode:ralph`** (sequential with verification). Given R1/R2 are load-bearing, recommend an **architect + critic consensus review** (`/plan --consensus --deliberate`) on this plan before execution.
