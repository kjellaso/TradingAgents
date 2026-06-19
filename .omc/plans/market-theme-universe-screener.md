# Plan: UI market/theme + country selection → DB → LLM screener → 12-agent debate

**Status: pending approval** (planning only — no code written yet)
**Revision: 4** (architect → critic consensus APPROVED — see §10 changelog)

## 1. Requirements summary

Replace the static `TRADINGAGENTS_WATCHLIST` env universe with a UI-driven, DB-stored
**universe selection**, and add an **LLM screener step** that discovers candidate
companies from that selection before the existing 12-agent debate runs.

Confirmed product decisions (this session):
1. **Discovery = LLM screener job in the interactive `trade-loop`** (new `kind=screen`).
   ToS-clean (subscription, no API key) — matches R1 + the decompose-into-jobs pattern.
   The chosen universe is committed to a durable row so reclaim/retry is a true no-op.
2. **Themes = fixed 3, multi-select**: `tech`, `emerging`, `environmental`. Combinable.
3. **Country = listing exchange**, multi-select → ticker suffixes.
4. **Universe cap = 10 per run, configurable.**

### Flow (Option B — discovery decoupled from batch-opening)
```
UI: themes[]+exchanges[]+cap ──PUT /universe──▶ universe_selection (DB, singleton)
UI: Analyze ──POST /analyze──▶ batch_id = rebalance_batch_id(today); enqueue ONE
        kind=screen job id=f"{batch_id}_screen" (NO LLM in the API)
   interactive trade-loop claims it → trade-screen SKILL (LLM), DISCOVERY ONLY:
     1. committed = screen_universe[batch_id]?  → if present, SKIP the LLM (no-op gate)
     2. else propose ≤cap suffixed tickers (themes ∩ exchanges) → validate_and_cap →
        commit_universe(batch_id, tickers)            # txn A: screen_universe PK insert
     3. enqueue_screened_batch(batch_id, today, held ∪ committed, strategy, screen_job_id)
        # txn B (ONE SqliteStore._write): N single rows + 1 apply row +
        #   batches.n_universe=N + mark the screen job done — ALL atomic
   kind=single → trade-orchestrate (unchanged 12-agent debate)
   kind=rebalance-apply → app.rebalance_apply (engine unchanged; barrier now gates on
        batches.n_universe: NULL→defer, 0→noop, else require done+failed==n_universe)
```

## 2. Architecture & soundness (every mechanism cited to real code)

Existing safety: `enqueue_rebalance_batch` (`app/scheduler.py:324`) enqueues all singles
then apply as **N separate `store.enqueue` transactions** (NOT atomic); the barrier
(`app/rebalance_apply.py:175,182`: `n = len(universe)` from `jobs WHERE kind='single'`;
`if n == 0 or done+failed < n: defer`) is safe only because the API thread fixes N before
apply is claimable. Every LLM job is replay-safe via the exactly-once `decisions` write in
`run_one_job` (`app/loop_support.py:136`). Writes go through `_write` which takes a
**non-reentrant** `threading.Lock` (`app/sqlite_store.py:136`) and issues `BEGIN IMMEDIATE`
(`:169-190`) — so **you cannot nest `store.enqueue` calls inside another `_write`** (it
deadlocks / nests BEGIN). This constraint shapes S2 below.

- **(S1) Exactly-once discovery.** `commit_universe` inserts one `screen_universe(batch_id
  PK)` row (txn A). A reclaimed screen job that finds the row reads it and SKIPS the LLM.
  Discovery becomes replay-safe like `write_decision`.
- **(S2) Atomic fan-out via a NEW single store method.** Add
  `SqliteStore.enqueue_screened_batch(...)` implemented as **one** `_write(_do)` whose
  `_do(conn)` uses **raw `conn.execute`** (NOT `store.enqueue`, which would deadlock on the
  non-reentrant lock) to, in a single `BEGIN IMMEDIATE`: (a) `INSERT … ON CONFLICT(id) DO
  NOTHING` each `single` job (DO NOTHING, not the resurrecting `DO UPDATE SET
  status='pending'` of `sqlite_store.py:256-268`, so a re-run never un-completes a done
  single); (b) `INSERT … ON CONFLICT DO NOTHING` the `rebalance-apply` job (respects the
  `ux_open_rebalance_apply` partial index, `:584-586`); (c) `UPDATE batches SET
  n_universe=?`; (d) `UPDATE jobs SET status='done', finished_at=? WHERE id=screen_job_id`.
  One transaction ⇒ partial fan-out impossible, and the screen job is **never `done`
  without** its singles+apply+n_universe (closes the crash window between discovery and
  fan-out).
- **(S3) Barrier gates on explicit N.** Add a **nullable** `n_universe` column to the
  **`batches`** table via `_ensure_column("batches","n_universe","INTEGER")`
  (`app/sqlite_store.py:151-160` migration helper). NOTE: `rebalances.n_universe`
  (`:660`, NOT NULL DEFAULT 0) already exists as a *terminal audit* count on a *different
  table* — intentional same name, different table; document in the migration. Change the
  barrier (`app/rebalance_apply.py:182`) to read `batches.n_universe`:
  **NULL → defer** (fan-out not committed yet; do NOT treat as 0); **0 → short-circuit to a
  `noop` rebalance record + mark batch terminal immediately** (do NOT enter `_handle_defer`,
  which would abort after `DEFAULT_MAX_DEFERS=20`, `:53`, and falsely mark `failed`);
  **else** require `done+failed == n_universe` (and live single-count == n_universe) to apply.
- **(S4) Held positions always managed.** `enqueue_screened_batch` fans out `held ∪
  discovered` (preserve the union at `app/api.py:257-260`). Empty *discovery* with open
  holdings still enqueues a `single` per held ticker (n_universe = len(held)) so the
  rebalance can trim/hold (`rebalance_apply.py:246-251`). Only empty discovery **and** zero
  holdings ⇒ n_universe = 0 ⇒ S3 noop.
- **(S5) Screen job id, terminal & failure semantics.**
  - `make_job_id` (`app/store.py:59-78`) currently raises `ValueError` for `kind='screen'`
    (no ticker). Add a branch: `if kind=='screen': require batch_id; return
    f"{batch_id}_screen"`. The screen job carries `trade_date = today` (the NOT NULL
    `jobs.trade_date`, `:569`, + `enqueue` require it).
  - The screen job produces NO `PortfolioDecision`; it is marked `done` inside the S2 txn
    (not via `write_decision`). The loop's `screen` action must therefore NOT call
    `write_decision`/`fail` on success. Add `screen` to the `iter_undecided_outcomes`
    exclusion (`app/sqlite_store.py:477-487`, today excludes only `rebalance-apply`).
  - **Failure:** if the LLM step raises *before* fan-out, `run_one_job` →
    `store.fail(screen_job)` (`loop_support.py:167`). No apply job exists (only created in
    the successful S2 txn) ⇒ no dangling apply. `GET /screen/{batch_id}` derives batch
    status from the screen job + `screen_universe` + the rebalance record: screen job
    `failed` & no committed universe ⇒ `failed`; committed universe present & fanned-out ⇒
    `analyzing`; n_universe set & apply done ⇒ `complete`; **committed universe present but
    the batch was `aborted` (fan-out never landed, R9) ⇒ `stalled`** (distinct from a
    genuine screen `failed`, LOW-2).
  - **Screen-job enqueue idempotency (the API side).** `POST /analyze`'s screen enqueue
    MUST use `INSERT … ON CONFLICT(id) DO NOTHING` (or a `has_open_job`-style pre-check on
    `f"{batch_id}_screen"`) — NOT the default `enqueue`'s `DO UPDATE SET status='pending'`
    (`sqlite_store.py:256-268`), so a second same-day click never resets an `in_progress`
    screen job back to `pending`. The deterministic id (`{batch_id}_screen`, batch_id =
    `rebalance_batch_id(today)`) is the authoritative idempotency guard; the `screen`
    partial-unique index on `trade_date` is a structural backstop. Both same-day POSTs
    return the existing `batch_id` (MEDIUM-2).

Other integration points: `route_job` (`app/loop_support.py:107`) add
`screen`→`action="screen"`; loop SKILL `.claude/skills/trade-loop/SKILL.md` add §2b-iii
(note: that file still has stale FileStore/`processing/` prose — do NOT propagate it);
batch id reuses `rebalance_batch_id(trade_date)` (`app/scheduler.py:276`) so screen+singles
+apply share one `batch_id`/`trade_date`; strategy precedent `app/strategy.py` +
`orchestrate_support.py`; exchange suffix `tradingagents/dataflows/returns.py:29`; frontend
`AnalyzeView.tsx` + `lib/api.ts`; validation fetcher = `app.triggers.default_price_fetcher`
(offline-mockable).

## 3. Components

### New Python (no-LLM, deterministic, tested)
- **`app/themes.py`** — `THEMES`, `normalize_themes`, `theme_brief(themes)`. Mirrors `strategy.py`.
- **`app/exchanges.py`** — `EXCHANGES` (`{code,display,suffix}`: US→"", DE→".DE", JP→".T",
  GB→".L", FR→".PA", HK→".HK"), `normalize_exchanges`, `suffix_for`, `exchange_of`.
- **`app/universe.py`** — `universe_selection` read/write + validation (themes⊆THEMES,
  exchanges⊆EXCHANGES, 1≤cap≤50).
- **`app/screen_support.py`** — deterministic glue for the SKILL (no LLM; asserted):
  `screen_brief_for_job`, `get_committed_universe(batch_id)` (S1 no-op gate),
  `validate_and_cap(tickers,exchanges,cap,price_fetcher)`, `commit_universe(batch_id,
  tickers,rows)` (txn A), and a thin wrapper calling the new store method
  `enqueue_screened_batch` (S2).

### Store / schema (`app/sqlite_store.py`, idempotent `_migrate`/`_ensure_column`)
- `universe_selection` (singleton id=1): `themes`,`exchanges`(json),`cap`,`updated_at`.
- `screen_universe` (`batch_id PK`): `tickers`(json),`status`,`created_at` — authoritative.
- `screen_results`: `batch_id,ticker,theme,exchange,rationale,created_at` (audit/UI).
- `batches.n_universe` **nullable** INTEGER (S3) — distinct from `rebalances.n_universe`.
- **`SqliteStore.enqueue_screened_batch(batch_id, trade_date, universe, strategy,
  screen_job_id)`** — the one-txn raw-SQL fan-out (S2).
- `make_job_id` `screen` branch (S5).
- Partial UNIQUE index `UNIQUE(trade_date) WHERE kind='screen' AND status IN
  ('pending','in_progress')` (concurrent double-click; reclaim handled by S1).

### Changed Python
- `app/rebalance_apply.py` — barrier reads `batches.n_universe` (NULL→defer, 0→noop,
  else done+failed==N) (S3/S4).
- `app/loop_support.py` — `route_job` `screen`→`action="screen"`; `screen` success path
  does not write_decision/fail (terminal handled in S2 txn). **Explicit branch order for
  the screen action (same on first run and after reclaim, LOW-1):** (1)
  `get_committed_universe(batch_id)` present? → SKIP the LLM; (2) else run the LLM
  discovery → `validate_and_cap` → `commit_universe`; (3) ALWAYS call
  `enqueue_screened_batch` (idempotent); (4) terminal marking happens only inside that txn.
  The no-op gate (step 1) MUST be the first action in the `trade-screen` SKILL prose,
  before any `get_news`/LLM tool call (so AC6's mock-call-count==1 holds after reclaim).
- `app/sqlite_store.py` — `iter_undecided_outcomes` excludes `screen` (S5).

### API (`app/api.py`, NO LLM)
- `GET /universe`, `PUT /universe` (validate+persist), `GET /screen/{batch_id}` (committed
  universe + screen_results + derived status, S5), `POST /analyze` (themes → enqueue one
  `screen` job via the shared `batch_id`; no themes → today's `held ∪ watchlist` fallback).

### Skills (`.claude/`)
- NEW `trade-screen/SKILL.md` — discovery-only; no-op if `get_committed_universe` returns a
  row; else propose → validate → commit → `enqueue_screened_batch`. Loop-only.
- `trade-loop/SKILL.md` — add §2b-iii `screen` (incl. reclaim/no-op + self-terminating
  contract); `trade-orchestrate` unchanged.

### Frontend (`frontend/`)
- `AnalyzeView.tsx` — theme toggles + exchange multi-select + cap; `GET/PUT /universe`;
  Analyze→`/analyze`; poll `/queue` + `/screen/{batch_id}` (count / analyzing / empty / failed).
- `lib/api.ts` — `apiGetUniverse`, `apiPutUniverse`, `apiGetScreen` + types.

## 4. Acceptance criteria (testable)
1. `universe_selection` round-trips (`PUT`→`GET`); invalid theme/exchange/cap→422; defaults when unset.
2. `make_job_id(kind='screen', batch_id=b)` == `f"{b}_screen"` and requires batch_id;
   `POST /analyze` with a theme selection enqueues **exactly one** `kind=screen` job +
   **zero** singles; API imports **zero LLM clients** (subprocess sys.modules-delta).
3. `route_job({kind:'screen'})`→`action=="screen"`; single/rebalance-apply unchanged.
4. `validate_and_cap`: drops disallowed-suffix + price-unresolvable tickers (mocked
   `default_price_fetcher`), dedups, truncates to `cap`, returns drop count. Exact values.
5. **(S2) Atomic fan-out:** `enqueue_screened_batch` runs as ONE `_write` (raw SQL),
   writing `len(held ∪ universe)` singles (`ON CONFLICT DO NOTHING`) + 1 apply +
   `batches.n_universe` + screen job→`done`; **asserts no LLM import**; a second call is
   idempotent (no duplicated/resurrected singles, no second apply, n_universe unchanged).
6. **(S1) Reclaim no-op:** invoking the screen path twice for one `batch_id` does NOT re-run
   discovery (mock LLM call-count==1) and `screen_universe`/single-count are unchanged.
7. **(S2/S5 crash window):** universe committed (txn A) but fan-out not run, screen job
   still `in_progress` → reclaim re-runs fan-out (no LLM) → singles+apply+n_universe present
   and screen now `done`; assert the screen job is **never `done` with zero singles**.
8. **(S3) Barrier on n_universe:** NULL→`rebalance_apply` defers; n_universe=N with
   done+failed<N→defers; ==N→applies; n_universe=0→**noop record + terminal batch
   immediately** (NOT 20-defer→failed). Exact assertions incl. the no-op path.
9. **(S4) Empty discovery WITH holdings:** 0 discovered + held positions → a single per held
   ticker, n_universe=len(held), rebalance proceeds (trims/holds). Empty + zero holdings →
   n_universe=0 → AC8 noop; `GET /screen`→empty; UI empty state.
10. **(S5) Outcomes/failure:** the screen job writes **no `decisions` row** (so it is
    structurally absent from `iter_undecided_outcomes` — the `kind != 'screen'` filter is a
    defensive guard, not load-bearing); a failed screen LLM step → `store.fail`,
    `GET /screen` status `failed`, no apply row exists.
11. `themes.theme_brief` multi-select composition; `normalize_themes` rejects unknown;
    `exchanges.suffix_for`/`exchange_of` round-trip per exchange.
12. Idempotency: two near-simultaneous `POST /analyze` same-day → one batch (shared
    `rebalance_batch_id` + screen partial-unique index); both return the same `batch_id`,
    and the second POST does **not** reset an `in_progress` screen job to `pending` (screen
    enqueue uses `ON CONFLICT(id) DO NOTHING`, MEDIUM-2).
13. Cap enforced end-to-end: screener proposes > cap → exactly `cap` singles.
14. Frontend: selection renders & persists; Analyze posts; `/screen` states render;
    `npm run build`+lint+Playwright green.
15. Full Python suite + `ruff check .` green; legacy LangGraph path + no-theme fallback pass.
16. **Migration on a pre-existing DB:** opening an old DB lacking `batches.n_universe` runs
    `_ensure_column("batches","n_universe","INTEGER")` inside `_migrate` (idempotent), the
    column is added nullable, and the barrier reads NULL→defer (not 0). Asserts the migration
    line lives in `_migrate`, not only in `_SCHEMA_SQL` (so existing DBs are upgraded).

## 5. Risks & mitigations
- **R1 ToS/headless (HIGH, load-bearing):** screener LLM only in `trade-screen` (loop);
  API writes only a `screen` row. *Mit:* AC2/AC5 no-LLM assertions; `api.py` comment.
- **R2 Non-idempotent discovery vs reclaim (HIGH):** *Mit:* S1 committed universe + no-op
  (AC6); S2 one-txn fan-out incl. screen-done marking (AC5, AC7); S3 barrier N (AC8).
- **R3 Hallucinated/delisted/wrong-suffix tickers (HIGH money-correctness):** *Mit:*
  `validate_and_cap` requires allowed suffix + resolvable price before any single (AC4).
- **R4 Empty discovery strands holdings (HIGH):** *Mit:* S4 held-union + held-only rebalance
  + n_universe=0 noop short-circuit (AC8, AC9).
- **R5 Cost (MEDIUM):** `cap` enforced (AC13); UI shows count.
- **R6 Double-click (MEDIUM):** shared batch_id + screen unique index (AC12).
- **R7 Exchange gaps (LOW):** validation drops unresolved; curated tested set.
- **R8 Back-compat (LOW):** no-theme → `held ∪ watchlist` (AC15).
- **R9 Fan-out never lands (LOW):** if screen fails after commit but before fan-out and is
  never reclaimed, the apply barrier sees NULL n_universe and defers, bounded by
  `max_defers=20` → batch eventually `aborted` (no infinite spin); surfaced via `GET /screen`.

## 6. Implementation phases
1. **Data + selection:** `themes.py`,`exchanges.py`,`universe.py`, migration
   (`universe_selection`,`screen_universe`,`screen_results`,`batches.n_universe`,
   `make_job_id` screen branch, screen unique index). (AC1, AC2-id, AC11)
2. **Screen plumbing (no-LLM, asserted):** `route_job` screen; `screen_support.py`;
   `SqliteStore.enqueue_screened_batch` (one-txn raw SQL); barrier n_universe change +
   n==0 noop; `iter_undecided_outcomes` exclusion. (AC3–AC10, AC13)
3. **API:** `/universe` GET/PUT, `/screen/{id}` (+derived status), `/analyze` screen-enqueue
   + no-theme fallback. (AC2, AC12, AC15)
4. **Skills:** `trade-screen/SKILL.md` (no-op/reclaim/self-terminating); `trade-loop` §2b-iii.
5. **Frontend:** AnalyzeView selection UI + `/screen` polling states. (AC14)
6. **Integration + verify:** full suite + ruff + frontend build/lint/Playwright; mocked
   end-to-end + the AC6 reclaim-no-op, AC7 crash-window, AC8 barrier-N regression paths. (AC15)

## 7. Verification
- `.venv/bin/python -m pytest -q` + `.venv/bin/ruff check .` — green, no regressions.
- API TestClient: `/universe` round-trip; `/analyze` screen-enqueue + no-LLM subprocess
  assertion + idempotency; `/screen` shapes/statuses.
- Unit: `make_job_id` screen; `route_job` screen; `themes`/`exchanges`/`validate_and_cap`;
  `enqueue_screened_batch` one-txn + counts + n_universe + screen-done + idempotent (AC5);
  reclaim no-op (AC6); crash-window (AC7); barrier NULL/0/N (AC8); empty-with-holdings (AC9);
  outcomes-exclusion + screen-failure (AC10).
- Mocked end-to-end: `/analyze`→screen job→inject tickers→commit→atomic fan-out→singles+apply.
- Frontend build/lint/Playwright smoke.
- **Manual (deferred):** real `trade-screen` in an interactive `claude` session (no API key).

## 8. Out of scope
External screener APIs, company-domicile filtering, user-editable themes (CRUD) — deferred;
seams left in `themes.py`/`exchanges.py`/`screen_support`.

## 9. RALPLAN-DR summary
**Principles:** (1) LLM only in the interactive loop (R1). (2) Money-mutating + barrier-
opening units are deterministic, atomic, replay-safe. (3) Non-deterministic discovery is
decoupled from batch-opening. (4) Held positions always risk-managed. (5) Reuse the
per-ticker debate + apply engine verbatim.
**Decision drivers:** ToS-clean cost model; correctness/auditability of the rebalanced
universe; minimal new surface over the proven pipeline.
**Viable options:** **A** screen job fans out singles+apply directly — *rejected:* a
non-idempotent LLM job fans out its own barrier-consumer; reclaim resurrects done singles
(`sqlite_store.py:256-268`) + re-discovers; barrier N racy (architect). **B (chosen)**
discovery-only screen → committed `screen_universe` (S1) → one-txn atomic fan-out incl.
screen-done (S2) → explicit nullable `batches.n_universe` barrier (S3) — replay-safe, R1-
clean, reuses the apply engine. **C** discover-then-open-via-separate-API-hop — *rejected
v1:* more states/latency than B buys.

## 10. Changelog
- **Rev 2 (architect):** adopted Option B (decouple discovery from batch-opening).
- **Rev 3 (critic):** fixed mechanisms specified against misread code —
  (C1) fan-out is a NEW single `SqliteStore.enqueue_screened_batch` using raw `conn.execute`
  in one `_write` txn, NOT nested `store.enqueue` (non-reentrant lock + nested BEGIN would
  deadlock); singles use `ON CONFLICT DO NOTHING` (no resurrecting done singles).
  (C2) `n_universe` added to **`batches`** (nullable; NULL→defer), distinct from the
  existing `rebalances.n_universe`; barrier rewritten to read it.
  (C3) `make_job_id` gains a `screen` branch (`{batch_id}_screen`); screen job carries
  `trade_date`. (H1) screen-done marking is inside the S2 txn → no commit/fan-out crash gap.
  (H2) barrier `n_universe==0` → immediate noop (not 20-defer→failed). (H3) screen-failure
  → `store.fail` + `GET /screen` derived `failed` status, no dangling apply. (H4) batch_id
  /trade_date reuse `rebalance_batch_id(today)` shared across screen/singles/apply. New ACs
  2(id), 5, 6, 7, 8, 10; R9 added for the bounded never-lands case.
- **Rev 4 (critic APPROVED-WITH-RESERVATIONS → clean):** (M2) `POST /analyze` screen enqueue
  uses `ON CONFLICT(id) DO NOTHING` so a double-click never resets an in_progress screen
  job; AC12 asserts it. (M1) AC10 reworded to assert "no `decisions` row for screen" (the
  exclusion filter is defensive, not load-bearing — the prior clause was vacuous). (Gap)
  added AC16 migration test for `batches.n_universe` on a pre-existing DB + required the
  `_ensure_column` call live in `_migrate`. (LOW-1) explicit screen-action branch order
  (no-op gate first, before any LLM tool call). (LOW-2) `GET /screen` `stalled` status for
  committed-universe-but-aborted, distinct from screen `failed`.
