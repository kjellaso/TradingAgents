---
name: trade-screen
description: Discovery-only LLM screener for a claimed kind=screen job. Proposes candidate tickers for the user's theme/exchange selection, validates and caps them, commits the universe, then atomically fans out the screened batch into the rebalance pipeline. Runs ONLY inside an interactive, human-started `claude` session on the user's subscription (no ANTHROPIC_API_KEY). Must NOT be called from the API, cron, or any headless context.
---

# Trade Screen

Discovery-only screener skill. This skill is invoked by the trade loop for a
claimed `kind=screen` job. Its single purpose is to propose ≤cap candidate
tickers that fit the user's selected themes and listing exchanges, then hand
off — deterministically — to the atomic fan-out that opens the per-ticker
debate pipeline.

The LLM's only job is ticker discovery (step 2 below). Every other step is
deterministic, zero-LLM glue in `app/screen_support.py`; those functions must
be called, not re-implemented in prose.

## CRITICAL — run only inside an interactive `claude` session

This skill **must** run inside a single, **interactive, human-started `claude`
session** on the user's Claude subscription, with **no `ANTHROPIC_API_KEY` set**
(plan risk R1). That is the only ToS-clean path.

Do **NOT**:

- call this skill from the API handler,
- run it via `claude -p` / headless / `--print`,
- run it from cron or any non-interactive automation.

The API only enqueues a `kind=screen` job row (no LLM at all). The loop picks
it up and invokes this skill in an interactive session.

## Inputs

A single claimed `kind=screen` job (already moved to `in_progress` by the
loop), with at least:

- `id` — the screen job id, `f"{batch_id}_screen"` (from `app.store.make_job_id`)
- `batch_id` — the shared rebalance batch id (same as singles + apply)
- `trade_date` — the analysis date (`YYYY-MM-DD`)

The rebalance `strategy` is NOT on the job payload — it lives on `batches.strategy`
(set by the API and never overwritten by the fan-out), and the downstream singles
read it via `orchestrate_support.strategy_brief_for_job`. The screen skill does not
need it (it passes a harmless fallback to `fan_out`; see step 4).

Scope (themes / exchanges / cap) is read from the persisted `universe_selection`
singleton via `screen_brief_for_job` — the current API (`app/api.py`) does NOT
put these on the screen job. The deterministic helpers DO honor job-level
`themes`/`exchanges`/`cap` overrides **if a future producer ever sets them**
(reserved; unused today — the persisted selection is authoritative).

## Output

No `PortfolioDecision`. No `write_decision` call. The screen job is marked
`done` **inside** the `enqueue_screened_batch` transaction (step 4). On any
unrecoverable error before fan-out, let `run_one_job` route to `store.fail` so
`GET /screen/{batch_id}` surfaces `failed`.

---

## Branch order (identical on first run and after reclaim)

Execute these five steps in order — do not reorder them. The no-op gate (step
1) **must be the very first action**, before any LLM tool call, `get_news`
call, or web call.

### Step 1 — No-op gate (FIRST, before any LLM call)

```python
from app.screen_support import get_committed_universe

committed = get_committed_universe(batch_id)
```

**If `committed` is not `None` → a universe was already committed for this
`batch_id`.** Skip steps 2 and 3 entirely and jump straight to step 4.

**Why this gate is first:** a reclaimed screen job (crashed after txn A but
before txn B) must not re-run the LLM and propose a different ticker set —
that would change the committed universe and break replay-safety (plan S1 /
LOW-1). Checking the store before any LLM call makes reclaim a true no-op on
discovery: AC6's mock-call-count is exactly 1 regardless of how many times the
job is claimed.

### Step 2 — Read scope and propose candidate tickers (LLM)

Read the discovery scope:

```python
from app.screen_support import screen_brief_for_job
from app.universe import get_selection

selection = get_selection()          # {themes, exchanges, cap}
brief = screen_brief_for_job(job)    # composed directive (deterministic)
```

`screen_brief_for_job` builds the full discovery directive: one paragraph per
selected theme (from `app.themes.theme_brief`), the listing-exchange
constraints with their required Yahoo-style suffixes, and the per-run cap.
Read it; do not reconstruct the brief yourself.

Using the brief, **propose ≤cap candidate tickers** via your own research and
reasoning. The brief is the authoritative scope constraint:

- Propose only companies that genuinely fit the selected themes.
- Emit each ticker WITH the correct Yahoo-style exchange suffix:
  - US (NYSE/Nasdaq) → no suffix (e.g. `AAPL`)
  - Germany (Frankfurt) → `.DE` (e.g. `SAP.DE`)
  - Japan (Tokyo) → `.T` (e.g. `6758.T`)
  - United Kingdom (London) → `.L` (e.g. `SHEL.L`)
  - France (Paris) → `.PA` (e.g. `AIR.PA`)
  - Hong Kong → `.HK` (e.g. `0700.HK`)
- Only propose currently-listed companies resolvable to a live price.
- Stay within the cap; rank best-first.

Collect the result as `proposed_tickers: list[str]` and `audit_rows: list[dict]`
(one dict per ticker with keys `ticker` / `theme` / `exchange` / `rationale` —
matching `commit_universe`'s `rows` param / the `screen_results` columns). Both
names are used in Step 3 below.

### Step 3 — Validate, cap, and commit (deterministic, NO LLM)

```python
from app.screen_support import validate_and_cap, commit_universe

kept, drops = validate_and_cap(
    tickers=proposed_tickers,
    exchanges=selection["exchanges"],
    cap=selection["cap"],
)
committed = commit_universe(batch_id, kept, rows=audit_rows)
```

`validate_and_cap` drops:
- any ticker whose suffix does not map to a selected exchange,
- any ticker whose price is unresolvable (via `app.triggers.default_price_fetcher`),
- duplicates,
then truncates to `cap`. `drops` is the count of rejected distinct tickers —
log it if non-zero.

`commit_universe` writes the authoritative `screen_universe(batch_id PK)` row
plus `screen_results` audit rows in one `BEGIN IMMEDIATE` transaction (txn A,
S1). Idempotent: a second call for the same `batch_id` is a no-op on
`screen_universe`.

### Step 4 — Fan out (ALWAYS, deterministic, NO LLM)

Always execute this step — whether discovery ran (steps 2–3) or was skipped
(step 1 short-circuit). The union of held positions and the committed universe
ensures existing holdings are still re-evaluated.

```python
from app.ledger import Ledger
from app.screen_support import fan_out

# Held positions are sourced from the paper ledger — exactly as the no-theme
# fallback does in app/api.py. The screen job row carries NO held list, so this
# read is the ONLY correct source. Skipping it silently breaks the S4 guarantee
# (existing holdings must stay risk-managed even when discovery returns nothing).
ledger = Ledger(db_path=db_path)
try:
    held = list(ledger.snapshot().positions.keys())
finally:
    ledger.close()

universe = list(dict.fromkeys(held + committed))   # held ∪ committed, order-preserving

# NOTE: the claimed screen-job payload does NOT carry `strategy` — the
# authoritative strategy was written to `batches.strategy` by the API
# (`_enqueue_screen_job`) and `enqueue_screened_batch` never overwrites it.
# So the value passed here is only a fallback for the (never-in-practice)
# case where the batch row is absent; use `.get` to avoid a KeyError.
n = fan_out(
    batch_id=batch_id,
    trade_date=trade_date,
    universe=universe,
    strategy=job.get("strategy", "value"),
    screen_job_id=job["id"],
)
```

`fan_out` is a thin wrapper over
`SqliteStore.enqueue_screened_batch(batch_id, trade_date, universe, strategy,
screen_job_id)`, which in **one `BEGIN IMMEDIATE` transaction** (txn B, S2):

- inserts one `kind=single` job per ticker (`ON CONFLICT(id) DO NOTHING` — never
  resurrects a done single),
- inserts the `kind=rebalance-apply` job (`ON CONFLICT DO NOTHING`),
- sets `batches.n_universe = len(universe)`,
- marks the screen job `done` (`status='done'`, `finished_at=now`).

One transaction means partial fan-out is impossible and the screen job is never
`done` without its singles + apply + n_universe (S2 crash-window guarantee).
Idempotent: calling `fan_out` twice for the same `batch_id` is a no-op on all
four of those writes.

### Step 5 — Done (self-terminating)

The skill is now complete. Do **not** call `write_decision`, `persist_decision`,
or `store.fail` — the terminal marking happened inside the `fan_out` transaction
in step 4. Return to the loop driver; `run_one_job` will detect the `done`
status and move on.

If an unrecoverable error occurs **before** `fan_out` completes, do not swallow
it — let it propagate so `run_one_job` routes to `store.fail(screen_job_id,
error)`. No apply job is created until txn B lands, so a failed screen job
leaves no dangling apply row. `GET /screen/{batch_id}` will derive status
`failed`.

---

## Self-terminating contract (summary)

| Event | Who marks terminal |
|---|---|
| Normal completion | `fan_out` txn B marks screen job `done` |
| Error before fan-out | `run_one_job` → `store.fail` |
| Reclaim (crash after txn A, before txn B) | No-op gate (step 1) skips LLM; step 4 re-runs fan-out (idempotent) |

The loop driver must **not** write a decision for `kind=screen` jobs. The screen
job has no `PortfolioDecision` row in the `decisions` table; `iter_undecided_outcomes`
excludes `kind='screen'` as a defensive guard (the structural absence of a
decisions row is the load-bearing guarantee — plan S5).

---

## Crash safety summary

| Concern | Mechanism |
|---|---|
| Killed before txn A (commit_universe) | `get_committed_universe` → None; reclaim re-runs full discovery |
| Killed after txn A, before txn B (fan_out) | `get_committed_universe` → returns tickers; reclaim skips LLM, re-runs fan_out (idempotent DO NOTHING) |
| Killed after txn B | Screen job already `done`. If `startup_reclaim` returns it to pending, the no-op gate (step 1) skips the LLM and `fan_out`'s `ON CONFLICT DO NOTHING` makes re-running a no-op — singles/apply already exist, the done single stays done. |
| LLM proposes wrong-suffix / delisted ticker | `validate_and_cap` drops it; money-correctness guard (plan R3) |
| Empty discovery + zero holdings | `n_universe = 0`; barrier short-circuits to noop rebalance immediately (plan S3/S4) |
| Double same-day POST /analyze | `POST /analyze` uses `ON CONFLICT(id) DO NOTHING`; second click returns same `batch_id`, never resets an in_progress screen job (plan MEDIUM-2 / AC12) |
