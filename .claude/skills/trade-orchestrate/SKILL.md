---
name: trade-orchestrate
description: Run the four-phase TradingAgents persona debate for one claimed analysis job and write a structured decision back to the shared store. Use when a job has been claimed from the queue (inbox -> processing) and a final trade decision must be produced. Drives the 12 persona subagents and mirrors the LangGraph flow in tradingagents/graph/setup.py.
---

# Trade Orchestrate

Run the full TradingAgents analyst-and-debate pipeline for **one** claimed job and
persist the resulting decision. This skill is the Claude Code re-implementation of
the LangGraph state machine in `tradingagents/graph/setup.py` +
`tradingagents/graph/conditional_logic.py`. The LLM reasoning happens in the
persona subagents; the deterministic glue (past-context load, schema validation,
rating extraction, store write) lives in `app/orchestrate_support.py` and **must**
be used for those steps — do not re-implement them in prose.

## Inputs

A single claimed job (already moved `inbox/` -> `processing/` by the loop driver),
with at least:

- `job_id` — canonical id, `<trade_date>_<ticker>` (from `app.store.make_job_id`)
- `ticker` — the instrument symbol
- `trade_date` — the analysis date (`YYYY-MM-DD`)

Optional knobs (defaults match the legacy `ConditionalLogic`):

- `max_debate_rounds` — bull/bear rounds, default **1**
- `max_risk_discuss_rounds` — risk debate rounds, default **1**

## Output

Exactly one structured decision written via `store.write_decision(job_id, record)`,
which produces `done/<job_id>.decision.json` (+ `.md`) and moves the job to `done/`.
The record carries a valid 5-tier rating, executive summary, investment thesis,
optional price target / time horizon, and a `raw` audit trail of every staged
artifact.

## Setup (deterministic, run first)

Load the realized-return memory context to inject into every persona prompt:

```python
from app.orchestrate_support import load_past_context, strategy_brief_for_job
past_context = load_past_context(config=None, ticker=ticker)  # "" when no history
strategy_brief = strategy_brief_for_job(job)  # "" for an ad-hoc (non-batch) job
```

Pass `past_context` (when non-empty) into the prompt of each subagent so prior
lessons inform the new analysis, exactly as `memory.py` feeds the LangGraph run.

When `strategy_brief` is non-empty (the job belongs to a rebalance batch with a
selected strategy — value/signal/fast), **prepend it to the prompt of every
analyst and researcher subagent** so the whole debate reasons under that
strategy bias. It only steers the agents' judgement; the deterministic
rating→weight/order math in `app/rebalance.py` is unchanged.

---

## Phase 1 — Analyst reports (parallel fan-out)

Mirror of the analyst nodes in `setup.py`. Dispatch the four analyst subagents
**in parallel** (one message, four Task calls). Each gets `ticker`, `trade_date`,
and `past_context`, and uses its granted `mcp__tradingagents__*` data tools:

| Subagent | Report key |
|---|---|
| `market-analyst` | `market` |
| `sentiment-analyst` | `sentiment` |
| `news-analyst` | `news` |
| `fundamentals-analyst` | `fundamentals` |

Collect the four prose reports into a dict and validate completeness:

```python
from app.orchestrate_support import validate_analyst_reports
analyst_reports = validate_analyst_reports({
    "market": market_report,
    "sentiment": sentiment_report,
    "news": news_report,
    "fundamentals": fundamentals_report,
})
```

`validate_analyst_reports` raises `ArtifactError` if any of the four is missing or
empty — that is the AC4 "all four staged artifacts produced" gate.

---

## Phase 2 — Bull/bear debate -> investment plan

Mirror of `should_continue_debate`. Run **exactly `max_debate_rounds`** full
Bull -> Bear rounds — i.e. `2 * max_debate_rounds` total turns (one round = one Bull
turn then one Bear turn; the legacy guard stops at `count >= 2 * max_debate_rounds`).
With the default `max_debate_rounds = 1` that is one Bull turn and one Bear turn:

1. `bull-researcher` argues, given the four analyst reports + debate history so far.
2. `bear-researcher` rebuts, given the same context + the bull's latest argument.
3. If fewer than `max_debate_rounds` rounds have run, go back to step 1; otherwise stop.

Then hand the full debate transcript + analyst reports to `research-manager`, which
returns structured `ResearchPlan` JSON (recommendation, rationale, strategic
actions). Validate it:

```python
from app.orchestrate_support import parse_research_plan
from tradingagents.agents.schemas import render_research_plan
research_plan = parse_research_plan(research_manager_output)  # ResearchPlan
investment_plan = render_research_plan(research_plan)         # markdown for trader
```

---

## Phase 3 — Trader proposal

`Research Manager -> Trader` edge in `setup.py`. Give `trader` the analyst reports
and the rendered `investment_plan`; it returns structured `TraderProposal` JSON
(action Buy/Hold/Sell, reasoning, optional entry/stop/sizing). Validate:

```python
from app.orchestrate_support import parse_trader_proposal
from tradingagents.agents.schemas import render_trader_proposal
trader_proposal = parse_trader_proposal(trader_output)        # TraderProposal
trader_plan = render_trader_proposal(trader_proposal)         # markdown
```

---

## Phase 4 — Risk debate -> final decision

Mirror of `should_continue_risk_analysis` (three-way rotation, stops at
`count >= 3 * max_risk_discuss_rounds`). Run **exactly `max_risk_discuss_rounds`**
full rotations — i.e. `3 * max_risk_discuss_rounds` total turns — in this order:

1. `aggressive-analyst`
2. `conservative-analyst`
3. `neutral-analyst`

If fewer than `max_risk_discuss_rounds` rotations have run, repeat from the top;
otherwise stop.

Each speaks given the `trader_plan`, the analyst reports, and the risk-debate
history so far. Then hand the full risk-debate transcript to `portfolio-manager`,
which returns structured `PortfolioDecision` JSON. Validate and extract the rating:

```python
from app.orchestrate_support import parse_portfolio_decision, extract_rating
final_decision = parse_portfolio_decision(portfolio_manager_output)  # PortfolioDecision
rating = extract_rating(final_decision)  # always a valid 5-tier rating
```

`extract_rating` returns the validated enum value directly; for a degraded prose-only
path it falls back to `parse_rating` and collapses any unrecognised value to `"Hold"`
rather than crashing (AC5).

---

## Persist (deterministic, run last)

Write the decision through the store. This is exactly-once and moves the job to
`done/`:

```python
from app.orchestrate_support import persist_decision
record = persist_decision(
    store, job_id,
    ticker=ticker, trade_date=trade_date,
    decision=final_decision,
    analyst_reports=analyst_reports,
    investment_plan=investment_plan,
    trader_plan=trader_plan,
    past_context=past_context,
)
```

## Error handling

Any `ArtifactError` from the parsers means a subagent produced malformed output.
Do **not** retry indefinitely inside the skill — surface it to the loop driver so
it can `store.fail(job_id, error)`. The forever-session must never crash on a single
bad job (plan risk R2/R4).
