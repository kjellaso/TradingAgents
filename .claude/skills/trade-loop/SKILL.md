---
name: trade-loop
description: The endless ralph-style driver that turns the shared job queue into trade decisions. Use to start the long-running analysis loop. On startup it reclaims interrupted jobs, then forever claims one pending job, runs the trade-orchestrate debate in fresh context, writes the decision, and polls again. MUST run inside an interactive, human-started `claude` session on the user's subscription (no ANTHROPIC_API_KEY).
---

# Trade Loop

The forever-running analysis engine. This skill is the Claude Code
re-implementation of the long-running job processor described in the
orchestration-refactor plan (Component 5). It claims jobs from the shared
file-backed queue (`app/store.py`), runs the four-phase persona debate for each
(`trade-orchestrate`, the T5 skill), writes a structured decision back, and
repeats with no end criterion.

The deterministic, crash-safe glue lives in `app/loop_support.py` and **must**
be used for claim / reclaim / persist / fail — do not re-implement those in
prose. Only the per-job debate is LLM work.

## CRITICAL — run only inside an interactive `claude` session

This loop **must** run inside a single, **interactive, human-started `claude`
session** on the user's Claude subscription, with **no `ANTHROPIC_API_KEY` set**.
That is the only ToS-clean, cost-free path (plan risk R1).

Do **NOT**:

- run this under the Agent SDK,
- run it via `claude -p` / headless / `--print`,
- run it from cron or any non-interactive automation.

Any of those route the work to the programmatic credit pool billed at full API
rates and enter a ToS gray area — defeating the entire purpose. The supervisor
script (`scripts/run_loop.sh`) only ever (re)launches an **interactive** session
and a human starts it.

## Inputs

- The shared store root (default `~/.tradingagents/queue/`, configurable via the
  `FileStore(root=...)` argument or `TRADINGAGENTS_QUEUE_ROOT` if the launcher
  sets it). The app half (scheduler/triggers) drops `inbox/<job_id>.json` files;
  this loop consumes them.
- `poll_interval_seconds` — idle wait when the inbox is empty. Default **30**
  (`app.loop_support.DEFAULT_POLL_INTERVAL_SECONDS`).

## Output

For each `single` job, one exactly-once decision row in the store (status
`done`), or the job marked `failed` with the error. For a `rebalance-apply` job,
a rebalance record + an atomic ledger update (or a deferral / no-op). No
duplicates, ever.

---

## Startup (run once, before the loop)

Reclaim anything interrupted by a previous crash/kill, then construct the store:

```python
from app.sqlite_store import SqliteStore
from app.loop_support import startup_reclaim

store = SqliteStore()  # or SqliteStore(db_path=<configured DB path>)
reclaimed = startup_reclaim(store)  # interrupted in-progress jobs -> back to pending
```

`reclaimed` lists job ids that were stuck in `processing/` (crash recovery, AC6).
They will be re-claimed by the loop below and completed exactly once.

---

## The loop (endless — no end criterion)

Repeat forever. Each iteration is one of two cases.

### 1. Claim one job

```python
from app.loop_support import claim_next_job, DEFAULT_POLL_INTERVAL_SECONDS
job = claim_next_job(store)  # atomic os.rename inbox/ -> processing/, or None
```

### 2a. No job -> idle and poll again

If `job is None`, idle for `poll_interval_seconds` (default
`DEFAULT_POLL_INTERVAL_SECONDS = 30`) and loop back to step 1. Keep the idle
genuinely quiet — no analysis, no tool calls.

### 2b. Job claimed -> ROUTE BY KIND

Decide what to do with the claimed job by its `kind`, using the single routing
helper so this prose and the code agree:

```python
from app.loop_support import route_job

route = route_job(job)  # JobRoute(action, job_id, kind, command, batch_id)
```

- `route.action == "orchestrate"` (kind `"single"`, the default) -> run the LLM
  debate (step 2b-i below).
- `route.action == "rebalance_apply"` (kind `"rebalance-apply"`) -> run the
  deterministic, **zero-LLM** apply job (step 2b-ii below).
- `route.action == "screen"` (kind `"screen"`) -> run the `trade-screen`
  skill in fresh context (step 2b-iii below).

#### 2b-i. `single` -> run the debate IN FRESH CONTEXT

Process the claimed job by invoking the **`trade-orchestrate`** skill **in a
fresh sub-run / cleared context** so the forever-session does not accumulate
context and die (AC7). Each job starts clean; nothing from a prior job's debate
leaks into the next.

Wrap the orchestration result through `run_one_job`, which is exception-safe and
enforces exactly-once persistence:

```python
from app.loop_support import run_one_job

def orchestrate(job):
    # Run the trade-orchestrate debate for this job IN FRESH CONTEXT and RETURN
    # the structured decision record (the dict app.orchestrate_support
    # .build_decision_record produces) — do NOT write it here. run_one_job owns
    # the single store.write_decision call. See "Who owns the write" below.
    ...

result = run_one_job(store, job, orchestrate)  # JobResult(job_id, status, error)
```

`run_one_job` guarantees, no matter what the debate does:

- orchestrator raises -> the job is routed to `store.fail(job_id, error)` and the
  loop continues (`status="failed"`). The forever-session never crashes on one
  bad job (R2/R4).
- a decision already exists for this `job_id` -> the duplicate write is swallowed
  (`status="skipped"`); exactly-once holds even across a mid-job kill (AC6).
- otherwise -> `status="done"`.

Then loop back to step 1 immediately (do not idle after a successful job — drain
the inbox).

#### 2b-ii. `rebalance-apply` -> run the deterministic apply job (NO LLM)

A `rebalance-apply` job is **pure Python** — it must NOT go through
`trade-orchestrate` and must NOT invoke any LLM. Shell the command that
`route_job` already built and let it run to completion:

```bash
python -m app.rebalance_apply <batch_id>
```

(`route.command` is exactly this argv; `<batch_id>` is `route.batch_id`.) The job
reads the batch's per-ticker decisions, enforces the completion barrier, computes
orders, and applies them to the ledger in one transaction — all without the
model. Run it as a **shell command**, not as model reasoning; do not "think
through" the rebalance yourself.

Behaviour you can rely on (see `app/rebalance_apply.py`):

- **Barrier:** the barrier reads `batches.n_universe` (nullable INTEGER, distinct
  from `rebalances.n_universe`): **NULL → defer** (fan-out not committed yet; do
  not treat as 0); **0 → short-circuit to a noop rebalance record + mark batch
  terminal immediately** (do not enter the defer cycle); **else require
  `done + failed == n_universe`** (and live single-count == n_universe) before
  applying.
- **Failed ticker held:** a per-ticker job that `failed` is held at its current
  position — never force-traded.
- **Abort bound:** after too many defers the batch is marked `failed` with a
  no-op rebalance record (exit 1), so it never spins forever.
- **Idempotent:** an already-applied batch is a no-op.

This path does not call `run_one_job` (that helper owns the LLM-decision write
path). The apply command manages its own DB writes (rebalance record, ledger,
summary) inside its own transactions. After it returns, loop back to step 1.

#### 2b-iii. `screen` -> run the `trade-screen` skill in fresh context (LLM)

A `screen` job (kind `"screen"`) is the discovery-only screener that proposes
candidate tickers before the per-ticker debate runs. Route it when
`route.action == "screen"`.

Run the **`trade-screen`** skill **in a fresh sub-run / cleared context** (same
pattern as `trade-orchestrate` in §2b-i — the forever-session must not
accumulate context across jobs):

```python
from app.loop_support import route_job

route = route_job(job)  # route.action == "screen"
# invoke the trade-screen skill in fresh context, passing the full job dict
```

**Reclaim / no-op contract.** The `trade-screen` skill's first action (before
any LLM call) is `screen_support.get_committed_universe(batch_id)`. If a
universe was already committed (crash after txn A but before txn B), the skill
skips discovery entirely and re-runs only the deterministic fan-out — an exact
no-op on the LLM path. The loop does not need to inspect `screen_universe`
itself; the skill's gate handles it.

**Self-terminating contract.** The screen job is marked `done` **inside** the
`screen_support.fan_out` transaction (txn B, plan S2). That transaction also
writes the `kind=single` jobs, the `kind=rebalance-apply` job, and
`batches.n_universe` atomically. Because the terminal marking happens inside the
skill (not via `run_one_job`'s decision write path), the loop **must not** call
`write_decision` or `store.fail` for a successfully completed screen job.
`run_one_job` is not used for this path.

**Failure.** If the skill raises before `fan_out` completes, let the exception
propagate so the loop can call `store.fail(screen_job_id, error)`. No apply job
exists at that point (it is only created in the successful fan-out txn), so
there is no dangling apply row. `GET /screen/{batch_id}` will derive status
`failed`.

After the skill returns (or `store.fail` is called), loop back to step 1 — do
not idle.

| Contract | Mechanism |
|---|---|
| Terminal marking | `fan_out` txn B marks screen job `done`; loop does not write a decision |
| No-op on reclaim | `get_committed_universe` gate in skill (step 1) skips LLM; `fan_out` is idempotent (`DO NOTHING`) |
| Failure before fan-out | Exception propagates → `store.fail`; no dangling apply |
| Context isolation | Skill runs in fresh sub-run; no per-job state leaks into the next job |

### Who owns the `write_decision` call

There must be exactly **one** writer: `run_one_job`. When driving the loop,
build the decision with `app.orchestrate_support.build_decision_record` (NOT
`persist_decision`) inside the orchestrate sub-run and **return** that record;
`run_one_job` is the only thing that calls `store.write_decision`.

Do not also call `persist_decision`/`write_decision` inside the orchestrate
sub-run. A double write would move the job out of `processing/` from the sub-run
and make the second write a swallowed `FileExistsError`, blurring the meaning of
the `skipped` status. Keep `skipped` reserved strictly for the crash-recovery
case (a job re-run after a mid-write kill) so it stays a meaningful diagnostic
signal — a `done` count and a `skipped` count then mean exactly what they say.

(The standalone `trade-orchestrate` skill still ends with `persist_decision` for
direct, non-loop use; under the loop, the loop owns the write instead.)

---

## Crash safety summary (AC6/AC7)

| Concern | Mechanism |
|---|---|
| Killed mid-job | Job stays in `processing/`; `startup_reclaim` returns it to `inbox/` on restart |
| Re-run an already-decided job | `write_decision` raises `FileExistsError`; `run_one_job` swallows it (`skipped`) |
| Bad job (debate error) | `run_one_job` routes to `store.fail`; loop continues |
| Context growth over a long session | Each job runs in a fresh sub-run; `run_one_job` holds no per-job state |
| Double-claim by two loops | `claim` uses atomic `os.rename`; only one wins |

## Launching

A human starts the loop via the supervisor:

```bash
./scripts/run_loop.sh
```

See that script for the exact interactive launch and auto-restart behavior.
