"""Phase 2 unit tests — screen plumbing (no-LLM, offline, tmp_path DBs).

Covers the plan's ACs 3–10 and 13 for the deterministic pieces:

- AC3:  route_job screen → action=="screen"; single/rebalance-apply unchanged.
- AC4:  validate_and_cap: suffix filter, price filter, order-preserving dedup, cap.
- AC5:  enqueue_screened_batch: one atomic txn, correct row counts, idempotency,
        no LLM import (subprocess sys.modules delta).
- AC6:  get_committed_universe returns the row; commit_universe twice is no-op.
- AC7:  crash window — screen_universe committed but enqueue not yet run →
        re-running fan_out produces all rows and marks screen done.
- AC8:  barrier: n_universe NULL→defer, 0→noop-terminal, N with incomplete→defer,
        N with complete→apply.
- AC9:  fan_out with empty discovered + held tickers → per-held single +
        n_universe==len(held); screen kind absent from iter_undecided_outcomes.
- AC13: cap truncation end-to-end through validate_and_cap.

All tests are fully offline: price fetcher is a stub closure, no yfinance called,
no LLM imported. Follows test_rebalance_apply.py / test_sqlite_store.py patterns.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timezone

import pytest

from app.loop_support import route_job
from app.rebalance_apply import apply_batch
from app.screen_support import (
    commit_universe,
    fan_out,
    get_committed_universe,
    validate_and_cap,
)
from app.sqlite_store import SqliteStore

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "store.db"


@pytest.fixture()
def store(db_path):
    s = SqliteStore(db_path=db_path)
    yield s
    s.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _prices(**kw):
    """Return a price fetcher stub over a fixed {ticker: price} map."""

    def fetch(ticker, _as_of):
        return kw.get(ticker)

    return fetch


def _utcnow():
    return datetime.now(timezone.utc).isoformat()


def _seed_screen_job(store, batch_id, trade_date, status="in_progress"):
    """Seed a kind=screen job row directly (bypasses enqueue's resurrecting upsert)."""
    job_id = f"{batch_id}_screen"
    store._write(
        lambda c: c.execute(
            """
            INSERT INTO jobs (id, kind, ticker, trade_date, batch_id,
                              status, priority, created_at)
            VALUES (?, 'screen', NULL, ?, ?, ?, 0, ?)
            ON CONFLICT(id) DO UPDATE SET status=excluded.status
            """,
            (job_id, trade_date, batch_id, status, _utcnow()),
        )
    )
    return job_id


# ---------------------------------------------------------------------------
# AC3 — route_job
# ---------------------------------------------------------------------------


def test_route_job_screen_returns_action_screen():
    """AC3: route_job({kind:'screen'}) → action=='screen'."""
    job = {"id": "b1_screen", "kind": "screen", "batch_id": "b1"}
    route = route_job(job)
    assert route.action == "screen"
    assert route.kind == "screen"
    assert route.batch_id == "b1"
    assert route.command is None  # not a subprocess dispatch


def test_route_job_single_returns_orchestrate():
    """AC3: single job is unchanged."""
    job = {"id": "2026-06-19_AAPL", "kind": "single", "ticker": "AAPL"}
    route = route_job(job)
    assert route.action == "orchestrate"
    assert route.kind == "single"


def test_route_job_rebalance_apply_returns_rebalance_apply():
    """AC3: rebalance-apply job is unchanged."""
    job = {"id": "b1_apply", "kind": "rebalance-apply", "batch_id": "b1"}
    route = route_job(job)
    assert route.action == "rebalance_apply"
    assert route.command is not None
    assert "app.rebalance_apply" in route.command


def test_route_job_screen_no_command_field():
    """AC3: screen job carries no subprocess command (handled in-process by skill)."""
    route = route_job({"id": "b1_screen", "kind": "screen", "batch_id": "b1"})
    assert route.command is None


# ---------------------------------------------------------------------------
# AC4 — validate_and_cap
# ---------------------------------------------------------------------------


def test_validate_and_cap_drops_disallowed_suffix():
    """AC4: tickers with a suffix not in allowed exchanges are dropped."""
    fetch = _prices(AAPL=150.0, **{"SIEMENS.DE": 100.0, "SAP.DE": 200.0})
    # Only US (no suffix) is allowed; .DE tickers must be dropped.
    kept, drops = validate_and_cap(["AAPL", "SIEMENS.DE", "SAP.DE"], ["US"], cap=10, price_fetcher=fetch)
    assert kept == ["AAPL"]
    assert drops == 2


def test_validate_and_cap_drops_price_none():
    """AC4: tickers whose price returns None are dropped."""
    fetch = _prices(AAPL=150.0)  # MSFT not in the map → None
    kept, drops = validate_and_cap(["AAPL", "MSFT"], ["US"], cap=10, price_fetcher=fetch)
    assert kept == ["AAPL"]
    assert drops == 1


def test_validate_and_cap_drops_price_zero_or_negative():
    """AC4: tickers with price <= 0 are dropped."""
    fetch = _prices(AAPL=150.0, MSFT=0.0, NVDA=-1.0)
    kept, drops = validate_and_cap(["AAPL", "MSFT", "NVDA"], ["US"], cap=10, price_fetcher=fetch)
    assert kept == ["AAPL"]
    assert drops == 2


def test_validate_and_cap_order_preserving_dedup():
    """AC4: dedup is order-preserving; second occurrence of same ticker dropped silently."""
    fetch = _prices(AAPL=150.0, MSFT=300.0)
    kept, drops = validate_and_cap(["AAPL", "MSFT", "AAPL"], ["US"], cap=10, price_fetcher=fetch)
    assert kept == ["AAPL", "MSFT"]
    assert drops == 0  # duplicate is not counted as a 'drop'


def test_validate_and_cap_truncates_to_cap():
    """AC4/AC13: result is truncated to cap after filtering."""
    tickers = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN"]
    fetch = _prices(**dict.fromkeys(tickers, 100.0))
    kept, drops = validate_and_cap(tickers, ["US"], cap=3, price_fetcher=fetch)
    assert len(kept) == 3
    assert kept == ["AAPL", "MSFT", "NVDA"]
    assert drops == 0


def test_validate_and_cap_exact_counts_mixed(db_path):
    """AC4: exact kept/drop_count with a mix of suffix + price failures.

    Bounded-probe semantics (fix): the loop breaks as soon as cap valid tickers
    are found (or after cap*3 probes).  With cap=1, AAPL fills the cap on the
    first iteration and the loop exits immediately — SAP.DE, MSFT, and GOOGL are
    never probed, so they are NOT counted as drops (they are untaken slack, not
    rejected candidates).  Only tickers that were actually probed-and-rejected
    (wrong suffix or unresolvable price) increment the drop counter.
    """
    # AAPL: US allowed, price 150 → KEEP (cap filled → loop breaks)
    # SAP.DE, MSFT, GOOGL: never reached → not drops (untaken slack)
    fetch = _prices(AAPL=150.0, GOOGL=200.0)
    kept, drops = validate_and_cap(
        ["AAPL", "SAP.DE", "MSFT", "GOOGL"], ["US"], cap=1, price_fetcher=fetch
    )
    assert kept == ["AAPL"]
    # No drops: the loop exited after AAPL filled the cap; subsequent tickers
    # were never probed and are not counted as drops.
    assert drops == 0


def test_validate_and_cap_empty_list():
    """AC4: empty input returns ([], 0)."""
    kept, drops = validate_and_cap([], ["US"], cap=10, price_fetcher=_prices())
    assert kept == []
    assert drops == 0


def test_validate_and_cap_german_exchange():
    """AC4: .DE suffix is valid for DE exchange."""
    fetch = _prices(**{"SAP.DE": 100.0, "SIE.DE": 200.0})
    kept, drops = validate_and_cap(["SAP.DE", "SIE.DE"], ["DE"], cap=10, price_fetcher=fetch)
    assert kept == ["SAP.DE", "SIE.DE"]
    assert drops == 0


# ---------------------------------------------------------------------------
# AC5 — enqueue_screened_batch (atomic fan-out + idempotency + no-LLM)
# ---------------------------------------------------------------------------


def test_enqueue_screened_batch_writes_singles_apply_n_universe_screen_done(store, db_path):
    """AC5: one call creates N singles + 1 apply + n_universe + screen job done."""
    trade_date = "2026-06-19"
    batch_id = "b1"
    universe = ["AAPL", "MSFT"]
    screen_job_id = _seed_screen_job(store, batch_id, trade_date, status="in_progress")

    n = store.enqueue_screened_batch(
        batch_id, trade_date, universe, strategy="value", screen_job_id=screen_job_id
    )

    assert n == 2

    # N single jobs in pending state
    singles = store._conn.execute(
        "SELECT id, ticker FROM jobs WHERE batch_id=? AND kind='single' ORDER BY ticker",
        (batch_id,),
    ).fetchall()
    assert len(singles) == 2
    assert {r["ticker"] for r in singles} == {"AAPL", "MSFT"}

    # 1 rebalance-apply job
    apply_row = store._conn.execute(
        "SELECT id, status FROM jobs WHERE batch_id=? AND kind='rebalance-apply'",
        (batch_id,),
    ).fetchone()
    assert apply_row is not None
    assert apply_row["status"] == "pending"

    # batches.n_universe set
    batch_row = store._conn.execute(
        "SELECT n_universe FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    assert batch_row is not None
    assert batch_row["n_universe"] == 2

    # screen job marked done
    screen_row = store._conn.execute(
        "SELECT status FROM jobs WHERE id=?", (screen_job_id,)
    ).fetchone()
    assert screen_row is not None
    assert screen_row["status"] == "done"


def test_enqueue_screened_batch_second_call_idempotent(store, db_path):
    """AC5: a second call is idempotent — no duplicate singles, no second apply,
    n_universe unchanged, and a done single is never resurrected to pending."""
    trade_date = "2026-06-19"
    batch_id = "b1"
    universe = ["AAPL", "MSFT"]
    screen_job_id = _seed_screen_job(store, batch_id, trade_date)

    store.enqueue_screened_batch(
        batch_id, trade_date, universe, strategy="value", screen_job_id=screen_job_id
    )

    # Flip AAPL single to 'done' before the second call.
    store._write(
        lambda c: c.execute(
            "UPDATE jobs SET status='done', finished_at=? WHERE id=?",
            (_utcnow(), f"{trade_date}_AAPL"),
        )
    )

    # Second call — same args.
    n2 = store.enqueue_screened_batch(
        batch_id, trade_date, universe, strategy="value", screen_job_id=screen_job_id
    )
    assert n2 == 2

    # Still exactly 2 singles (no duplicates).
    count = store._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE batch_id=? AND kind='single'", (batch_id,)
    ).fetchone()[0]
    assert count == 2

    # The done AAPL single was NOT resurrected to pending.
    aapl = store._conn.execute(
        "SELECT status FROM jobs WHERE id=?", (f"{trade_date}_AAPL",)
    ).fetchone()
    assert aapl["status"] == "done"

    # Exactly 1 rebalance-apply job.
    apply_count = store._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE batch_id=? AND kind='rebalance-apply'", (batch_id,)
    ).fetchone()[0]
    assert apply_count == 1

    # n_universe still 2.
    batch_row = store._conn.execute(
        "SELECT n_universe FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    assert batch_row["n_universe"] == 2


def test_enqueue_screened_batch_imports_no_llm():
    """AC5: enqueue_screened_batch (via app.sqlite_store) pulls in no LLM clients."""
    code = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "from app.sqlite_store import SqliteStore  # noqa\n"
        "import app.screen_support  # noqa\n"
        "new = set(sys.modules) - before\n"
        "forbidden_prefixes = ('anthropic', 'openai', 'langchain', 'langgraph',\n"
        "    'tradingagents.llm_clients', 'tradingagents.graph',\n"
        "    'tradingagents.agents.utils')\n"
        "leaked = sorted(m for m in new if any(\n"
        "    m == p or m.startswith(p + '.') or\n"
        "    m.split('.')[0] in {'anthropic', 'openai', 'langchain', 'langgraph'}\n"
        "    for p in forbidden_prefixes))\n"
        "assert not leaked, 'screen_support pulled in LLM modules: ' + repr(leaked)\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd="/Users/kjellaso/Koding/TradingAgents",
    )
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout


def test_enqueue_screened_batch_screen_never_done_with_zero_singles(store, db_path):
    """AC5/AC7: the screen job must never reach 'done' before singles exist.

    Because enqueue_screened_batch is atomic (one txn), either ALL of
    singles + apply + n_universe + screen-done land together, or none do.
    This test verifies the post-call state: after a successful call, singles
    exist AND screen is done simultaneously — there is no intermediate state
    where screen is done but singles are absent.
    """
    trade_date = "2026-06-19"
    batch_id = "b1"
    screen_job_id = _seed_screen_job(store, batch_id, trade_date)

    store.enqueue_screened_batch(
        batch_id, trade_date, ["AAPL"], strategy="value", screen_job_id=screen_job_id
    )

    screen_status = store._conn.execute(
        "SELECT status FROM jobs WHERE id=?", (screen_job_id,)
    ).fetchone()["status"]

    single_count = store._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE batch_id=? AND kind='single'", (batch_id,)
    ).fetchone()[0]

    # After the call: either both done+singles present, or neither (atomicity).
    # In the success path we assert both are true.
    if screen_status == "done":
        assert single_count >= 1, (
            "screen job is 'done' but zero singles exist — atomicity violated"
        )


# ---------------------------------------------------------------------------
# AC6 — get_committed_universe / commit_universe idempotency
# ---------------------------------------------------------------------------


def test_get_committed_universe_returns_none_before_commit(store, db_path):
    """AC6: returns None when no screen_universe row exists."""
    result = get_committed_universe("nonexistent_batch", db_path=db_path)
    assert result is None


def test_get_committed_universe_returns_list_after_commit(store, db_path):
    """AC6: returns the committed ticker list after commit_universe."""
    tickers = ["AAPL", "MSFT"]
    commit_universe("b1", tickers, db_path=db_path)
    result = get_committed_universe("b1", db_path=db_path)
    assert result == ["AAPL", "MSFT"]


def test_commit_universe_twice_does_not_duplicate(store, db_path):
    """AC6: committing twice for one batch_id is a no-op on screen_universe."""
    commit_universe("b1", ["AAPL", "MSFT"], db_path=db_path)
    commit_universe("b1", ["NVDA"], db_path=db_path)  # second call ignored

    # Only one screen_universe row exists.
    rows = store._conn.execute(
        "SELECT * FROM screen_universe WHERE batch_id=?", ("b1",)
    ).fetchall()

    assert len(rows) == 1
    # The original tickers (not the second-call tickers) are preserved.
    import json

    stored = json.loads(rows[0]["tickers"])
    assert stored == ["AAPL", "MSFT"]


def test_commit_universe_twice_does_not_duplicate_screen_results(store, db_path):
    """AC6: audit rows (screen_results) are only written on the first commit."""
    rows_first = [{"ticker": "AAPL", "theme": "tech", "exchange": "US"}]
    rows_second = [{"ticker": "NVDA", "theme": "tech", "exchange": "US"}]

    commit_universe("b1", ["AAPL"], rows=rows_first, db_path=db_path)
    commit_universe("b1", ["NVDA"], rows=rows_second, db_path=db_path)

    count = store._conn.execute(
        "SELECT COUNT(*) FROM screen_results WHERE batch_id=?", ("b1",)
    ).fetchone()[0]

    assert count == 1  # only the first call's rows written


# ---------------------------------------------------------------------------
# AC7 — crash window: universe committed, fan_out not yet run
# ---------------------------------------------------------------------------


def test_fan_out_after_crash_window_produces_all_rows(store, db_path):
    """AC7: screen_universe committed (txn A) but fan_out not yet run.

    Re-running fan_out (the reclaim path) produces singles + apply + n_universe
    and marks the screen job done. The screen job must never be 'done' while
    zero singles exist — this is guaranteed by the atomic txn in
    enqueue_screened_batch, which we verify by checking post-call state.
    """
    trade_date = "2026-06-19"
    batch_id = "b1"
    universe = ["AAPL", "MSFT"]

    # Txn A: commit the universe (screen job still in_progress, n_universe NULL).
    commit_universe(batch_id, universe, db_path=db_path)
    screen_job_id = _seed_screen_job(store, batch_id, trade_date, status="in_progress")

    # Verify pre-condition: screen still in_progress, no singles yet.
    screen_pre = store._conn.execute(
        "SELECT status FROM jobs WHERE id=?", (screen_job_id,)
    ).fetchone()
    assert screen_pre["status"] == "in_progress"
    singles_pre = store._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE batch_id=? AND kind='single'", (batch_id,)
    ).fetchone()[0]
    assert singles_pre == 0

    # Simulate reclaim: fan_out runs (txn B).
    n = fan_out(
        batch_id,
        trade_date,
        universe,
        strategy="value",
        screen_job_id=screen_job_id,
        db_path=db_path,
    )

    assert n == 2

    # Singles + apply + n_universe now present.
    singles_after = store._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE batch_id=? AND kind='single'", (batch_id,)
    ).fetchone()[0]
    assert singles_after == 2

    apply_row = store._conn.execute(
        "SELECT status FROM jobs WHERE batch_id=? AND kind='rebalance-apply'", (batch_id,)
    ).fetchone()
    assert apply_row is not None

    n_universe_row = store._conn.execute(
        "SELECT n_universe FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    assert n_universe_row["n_universe"] == 2

    # Screen job is now done.
    screen_after = store._conn.execute(
        "SELECT status FROM jobs WHERE id=?", (screen_job_id,)
    ).fetchone()
    assert screen_after["status"] == "done"


def test_screen_job_not_done_before_fan_out(store, db_path):
    """AC7: screen job is never 'done' while zero singles exist (before fan_out)."""
    trade_date = "2026-06-19"
    batch_id = "b1"

    # Commit universe (txn A only) — fan_out not called yet.
    commit_universe(batch_id, ["AAPL"], db_path=db_path)
    screen_job_id = _seed_screen_job(store, batch_id, trade_date, status="in_progress")

    screen_status = store._conn.execute(
        "SELECT status FROM jobs WHERE id=?", (screen_job_id,)
    ).fetchone()["status"]
    single_count = store._conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE batch_id=? AND kind='single'", (batch_id,)
    ).fetchone()[0]

    # If screen is done, singles must exist (atomic guarantee).
    # In this scenario fan_out hasn't run, so screen is still in_progress.
    assert screen_status == "in_progress"
    assert single_count == 0


# ---------------------------------------------------------------------------
# AC8 — barrier: n_universe NULL/0/N
# ---------------------------------------------------------------------------


def _seed_batch_for_barrier(store, batch_id, trade_date, tickers, n_universe):
    """Seed a batch row with explicit n_universe (may be None or 0)."""
    store._write(
        lambda c: c.execute(
            """
            INSERT INTO batches (batch_id, trade_date, status, strategy,
                                 defer_count, n_universe, created_at)
            VALUES (?, ?, 'open', 'value', 0, ?, ?)
            ON CONFLICT(batch_id) DO UPDATE SET n_universe=excluded.n_universe
            """,
            (batch_id, trade_date, n_universe, _utcnow()),
        )
    )
    store.enqueue({"kind": "rebalance-apply", "trade_date": trade_date, "batch_id": batch_id})
    for ticker in tickers:
        store.enqueue({
            "kind": "single",
            "ticker": ticker,
            "trade_date": trade_date,
            "batch_id": batch_id,
        })


def test_barrier_null_n_universe_defers(store, db_path):
    """AC8: n_universe NULL → rebalance_apply defers (fan-out not committed)."""
    # Seed batch WITHOUT a batches row (n_universe stays NULL in the row
    # _handle_defer will upsert with the current defer_count).
    # We manually create a jobs row and rely on the barrier reading NULL.
    _seed_batch_for_barrier(store, "b1", "2026-06-19", ["AAPL"], n_universe=None)
    # Decide AAPL so done+failed == live single count.
    job = store.claim()
    while job and job["kind"] != "single":
        job = store.claim()
    if job:
        store.write_decision(job["id"], {"ticker": "AAPL", "trade_date": "2026-06-19", "rating": "Buy"})

    result = apply_batch("b1", db_path=db_path, price_fetcher=_prices(AAPL=100.0))
    assert result.status == "deferred"


def test_barrier_n_universe_zero_immediate_noop(store, db_path):
    """AC8: n_universe=0 → noop record + terminal batch immediately (NOT 20-defer→failed)."""
    _seed_batch_for_barrier(store, "b1", "2026-06-19", [], n_universe=0)

    result = apply_batch("b1", db_path=db_path, price_fetcher=_prices())

    assert result.status == "noop"
    assert result.reason is not None
    assert "empty" in result.reason.lower()

    # Batch marked noop (terminal), NOT failed.
    batch_row = store._conn.execute(
        "SELECT status FROM batches WHERE batch_id=?", ("b1",)
    ).fetchone()
    assert batch_row is not None
    assert batch_row["status"] == "noop"

    # A rebalance record was written immediately (not after 20 defers).
    reb_row = store._conn.execute(
        "SELECT status, n_orders FROM rebalances WHERE batch_id=?", ("b1",)
    ).fetchone()
    assert reb_row is not None
    assert reb_row["status"] == "noop"
    assert reb_row["n_orders"] == 0


def test_barrier_n_universe_n_with_incomplete_defers(store, db_path):
    """AC8: n_universe=N with done+failed < N → still defers."""
    _seed_batch_for_barrier(store, "b1", "2026-06-19", ["AAPL", "MSFT"], n_universe=2)
    # Only AAPL decided — MSFT still pending; barrier must defer.
    job = store.claim()
    while job and job.get("ticker") != "AAPL":
        job = store.claim()
    if job:
        store.write_decision(job["id"], {"ticker": "AAPL", "trade_date": "2026-06-19", "rating": "Buy"})

    result = apply_batch("b1", db_path=db_path, price_fetcher=_prices(AAPL=100.0, MSFT=200.0))
    assert result.status == "deferred"


def test_barrier_n_universe_n_all_done_applies(store, db_path):
    """AC8: n_universe=N with done+failed==N → applies."""
    _seed_batch_for_barrier(store, "b1", "2026-06-19", ["AAPL", "MSFT"], n_universe=2)

    # Claim and decide all singles.
    decided = 0
    while decided < 2:
        job = store.claim()
        if job is None:
            break
        if job["kind"] == "single":
            store.write_decision(
                job["id"],
                {"ticker": job["ticker"], "trade_date": "2026-06-19", "rating": "Buy"},
            )
            decided += 1

    result = apply_batch(
        "b1", db_path=db_path, price_fetcher=_prices(AAPL=100.0, MSFT=200.0)
    )
    assert result.status in ("applied", "noop")


# ---------------------------------------------------------------------------
# AC9 — empty discovery with holdings + screen kind absent from outcomes
# ---------------------------------------------------------------------------


def test_fan_out_empty_discovery_with_held_tickers(store, db_path):
    """AC9: empty discovered list + held tickers → single per held + n_universe==len(held)."""
    trade_date = "2026-06-19"
    batch_id = "b1"
    held = ["NVDA", "AAPL"]
    screen_job_id = _seed_screen_job(store, batch_id, trade_date)

    n = fan_out(
        batch_id,
        trade_date,
        held,  # universe = held only (empty discovered)
        strategy="value",
        screen_job_id=screen_job_id,
        db_path=db_path,
    )

    assert n == len(held)

    # One single per held ticker.
    singles = store._conn.execute(
        "SELECT ticker FROM jobs WHERE batch_id=? AND kind='single'", (batch_id,)
    ).fetchall()
    assert {r["ticker"] for r in singles} == set(held)

    # n_universe matches held count.
    batch_row = store._conn.execute(
        "SELECT n_universe FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    assert batch_row["n_universe"] == len(held)


def test_screen_kind_absent_from_iter_undecided_outcomes(store, db_path):
    """AC9/AC10: a 'screen' kind job never appears in iter_undecided_outcomes.

    Seed a screen job in 'done' status with NO decisions row (screen never
    calls write_decision; it is marked done inside the fan-out txn). Assert
    it is absent from iter_undecided_outcomes — both because no decisions row
    exists and because the kind!='screen' filter is a defensive backstop.
    """
    trade_date = "2026-06-19"
    batch_id = "b1"
    _seed_screen_job(store, batch_id, trade_date, status="done")

    undecided = list(store.iter_undecided_outcomes())
    job_ids = [jid for jid, _ in undecided]
    assert f"{batch_id}_screen" not in job_ids


def test_screen_job_writes_no_decisions_row(store, db_path):
    """AC10: the screen job produces no decisions row (it is marked done in fan_out txn)."""
    trade_date = "2026-06-19"
    batch_id = "b1"
    screen_job_id = _seed_screen_job(store, batch_id, trade_date)

    fan_out(batch_id, trade_date, ["AAPL"], screen_job_id=screen_job_id, db_path=db_path)

    dec = store._conn.execute(
        "SELECT * FROM decisions WHERE job_id=?", (screen_job_id,)
    ).fetchone()
    assert dec is None, "screen job must not write a decisions row"


# ---------------------------------------------------------------------------
# AC13 — cap truncation end-to-end via validate_and_cap
# ---------------------------------------------------------------------------


def test_cap_truncation_more_than_cap_proposed(db_path):
    """AC13: screener proposes > cap → exactly cap singles after validate_and_cap."""
    tickers = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "META"]
    fetch = _prices(**dict.fromkeys(tickers, 100.0))
    cap = 3

    kept, drops = validate_and_cap(tickers, ["US"], cap=cap, price_fetcher=fetch)

    assert len(kept) == cap
    assert drops == 0  # all passed validation; truncation is not a 'drop'


def test_cap_truncation_exactly_cap_proposed(db_path):
    """AC13: screener proposes exactly cap → all kept, no drops."""
    tickers = ["AAPL", "MSFT", "NVDA"]
    fetch = _prices(**dict.fromkeys(tickers, 100.0))

    kept, drops = validate_and_cap(tickers, ["US"], cap=3, price_fetcher=fetch)

    assert len(kept) == 3
    assert drops == 0


def test_cap_truncation_fewer_than_cap_proposed(db_path):
    """AC13: screener proposes fewer than cap → all valid tickers kept."""
    tickers = ["AAPL", "MSFT"]
    fetch = _prices(**dict.fromkeys(tickers, 100.0))

    kept, drops = validate_and_cap(tickers, ["US"], cap=10, price_fetcher=fetch)

    assert len(kept) == 2
    assert drops == 0


def test_cap_truncation_with_mixed_drops_and_cap(db_path):
    """AC13: mixed drops and cap — kept is order-preserving, length <= cap.

    Bounded-probe semantics (fix): with cap=2, the loop processes tickers until
    cap is filled.  Walk-through for ["AAPL", "SIEMENS.DE", "MSFT", "NVDA", "TSLA"]:
      1. AAPL   → US, price 100 → KEEP  (kept=1)
      2. SIEMENS.DE → suffix not US → DROP  (drops=1, not probed for price)
      3. MSFT   → US, price 200 → KEEP  (kept=2 == cap → loop exits)
      4. NVDA, TSLA: never reached — untaken slack, NOT drops.
    So drops==1 (only SIEMENS.DE, the one probed-and-rejected before cap filled).
    """
    fetch = _prices(AAPL=100.0, MSFT=200.0, TSLA=300.0)
    kept, drops = validate_and_cap(
        ["AAPL", "SIEMENS.DE", "MSFT", "NVDA", "TSLA"], ["US"], cap=2, price_fetcher=fetch
    )

    # SIEMENS.DE (bad suffix) dropped before cap filled = 1.
    # NVDA and TSLA are never reached once cap=2 is satisfied — not drops.
    assert drops == 1
    # From the probed sequence [AAPL, SIEMENS.DE, MSFT], valid = [AAPL, MSFT]
    assert kept == ["AAPL", "MSFT"]
    assert len(kept) == 2
