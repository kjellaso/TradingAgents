"""Regression tests for the three fixes applied to the screener feature.

Fix 1 (HIGH — strategy-loss):
    SqliteStore.enqueue_screened_batch ON CONFLICT now sets ONLY n_universe,
    never overwriting batches.strategy or batches.trade_date.  The strategy
    set by api._enqueue_screen_job (from POST /analyze?strategy=) must survive
    a subsequent fan-out call that arrives with a fallback strategy='value'.

Fix 2 (MEDIUM — bounded-probe):
    validate_and_cap stops probing once cap valid tickers are found (or after
    cap*3 probes).  Only probed-and-rejected tickers increment drops; tickers
    skipped after cap is satisfied are untaken slack, not drops.

Fix 3 (LOW — cap bool rejection):
    _validate_cap (called from universe.set_selection) rejects bool arguments
    explicitly — True/False must not coerce to 1/0.

All tests are fully offline: no LLM, no yfinance, tmp_path DBs only.
Pattern: mirrors test_phase2_screen_plumbing.py (SqliteStore fixture, _prices
helper, _seed_screen_job helper).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.screen_support import validate_and_cap
from app.sqlite_store import SqliteStore
from app.universe import set_selection

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "store.db"


@pytest.fixture()
def store(db_path):
    s = SqliteStore(db_path=db_path)
    yield s
    s.close()


def _utcnow():
    return datetime.now(timezone.utc).isoformat()


def _seed_batch_row(store, batch_id, trade_date, strategy):
    """Insert a batches row with the given strategy, as api._enqueue_screen_job does."""
    store._write(
        lambda c: c.execute(
            """
            INSERT INTO batches
                (batch_id, trade_date, status, strategy, defer_count, n_universe, created_at)
            VALUES (?, ?, 'open', ?, 0, NULL, ?)
            ON CONFLICT(batch_id) DO UPDATE SET strategy=excluded.strategy
            """,
            (batch_id, trade_date, strategy, _utcnow()),
        )
    )


def _seed_screen_job(store, batch_id, trade_date, status="in_progress"):
    """Seed a kind=screen job row (matches helper in test_phase2_screen_plumbing.py)."""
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


def _prices(**kw):
    """Return a price fetcher stub over a fixed {ticker: price} map."""

    def fetch(ticker, _as_of):
        return kw.get(ticker)

    return fetch


# ---------------------------------------------------------------------------
# Fix 1 — strategy-preservation regression (HIGH)
# ---------------------------------------------------------------------------


def test_enqueue_screened_batch_preserves_existing_strategy(store, db_path):
    """Regression: when the batches row pre-exists with strategy='fast', a call
    to enqueue_screened_batch(..., strategy='value') must NOT overwrite it.

    Rationale: api._enqueue_screen_job authoritatively sets batches.strategy
    from POST /analyze?strategy=fast.  The fan-out (skill STEP 4) calls
    enqueue_screened_batch with strategy=job.get('strategy','value') — a
    fallback because the screen job payload does not carry strategy.  The ON
    CONFLICT must ONLY update n_universe so the user's selection is preserved.
    """
    trade_date = "2026-06-19"
    batch_id = "b_strategy_test"
    universe = ["AAPL", "MSFT", "NVDA"]
    screen_job_id = _seed_screen_job(store, batch_id, trade_date)

    # Simulate api._enqueue_screen_job: row exists with strategy='fast'.
    _seed_batch_row(store, batch_id, trade_date, strategy="fast")

    # Verify pre-condition: strategy is 'fast'.
    pre_row = store._conn.execute(
        "SELECT strategy FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    assert pre_row["strategy"] == "fast"

    # Fan-out arrives with fallback strategy='value' (skill default).
    n = store.enqueue_screened_batch(
        batch_id, trade_date, universe, strategy="value", screen_job_id=screen_job_id
    )

    assert n == len(universe)

    # Strategy must still be 'fast' — NOT clobbered to 'value'.
    post_row = store._conn.execute(
        "SELECT strategy, n_universe FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    assert post_row["strategy"] == "fast", (
        "enqueue_screened_batch must not overwrite batches.strategy when the row "
        "pre-exists; strategy is authoritatively set by api._enqueue_screen_job"
    )
    assert post_row["n_universe"] == len(universe)


def test_enqueue_screened_batch_sets_strategy_when_row_absent(store, db_path):
    """When the batches row does NOT pre-exist, enqueue_screened_batch's INSERT
    must record the strategy it was given (the fallback default 'value' in
    practice, but whatever strategy is passed).

    This is the inverse of the strategy-preservation test: the ON CONFLICT path
    is skipped entirely, so the INSERT must supply a correct initial value.
    """
    trade_date = "2026-06-19"
    batch_id = "b_new_row"
    universe = ["AAPL", "TSLA"]
    screen_job_id = _seed_screen_job(store, batch_id, trade_date)

    # No batches row exists yet.
    absent = store._conn.execute(
        "SELECT 1 FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    assert absent is None

    store.enqueue_screened_batch(
        batch_id, trade_date, universe, strategy="signal", screen_job_id=screen_job_id
    )

    row = store._conn.execute(
        "SELECT strategy, n_universe FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    assert row is not None
    # INSERT path: strategy set to what was given.
    assert row["strategy"] == "signal"
    assert row["n_universe"] == len(universe)


def test_enqueue_screened_batch_only_updates_n_universe_on_conflict(store, db_path):
    """Verify the ON CONFLICT clause updates ONLY n_universe, not trade_date.

    Seeds a batch row with trade_date='2026-06-01', then calls
    enqueue_screened_batch with trade_date='2026-06-19'.  The row's trade_date
    must remain '2026-06-01' after the call.
    """
    original_date = "2026-06-01"
    batch_id = "b_date_guard"
    screen_job_id = _seed_screen_job(store, batch_id, original_date)
    _seed_batch_row(store, batch_id, original_date, strategy="value")

    # Call with a DIFFERENT trade_date — must not overwrite the existing one.
    store.enqueue_screened_batch(
        batch_id, "2026-06-19", ["AAPL"], strategy="value", screen_job_id=screen_job_id
    )

    row = store._conn.execute(
        "SELECT trade_date FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    assert row["trade_date"] == original_date, (
        "enqueue_screened_batch must not overwrite batches.trade_date on conflict"
    )


# ---------------------------------------------------------------------------
# Fix 2 — probe-bound: price_fetcher called at most cap*3 times (MEDIUM)
# ---------------------------------------------------------------------------


def test_validate_and_cap_probe_bound_caps_price_fetcher_calls():
    """With a large proposal (50 valid tickers, cap=5), price_fetcher must be
    called at most cap*3=15 times, and exactly cap=5 tickers are kept.

    This verifies the bounded-probe behaviour added in Fix 2: the expensive
    per-ticker price probe stops once cap valid names are found (or after
    cap*3 probes), preventing an unbounded fetch storm from the LLM screener.
    """
    cap = 5
    # 50 valid US tickers — all have price 100.
    tickers = [f"TICK{i:02d}" for i in range(50)]
    call_count = 0

    def counting_fetcher(ticker, _as_of):
        nonlocal call_count
        call_count += 1
        return 100.0  # all resolve successfully

    kept, drops = validate_and_cap(tickers, ["US"], cap=cap, price_fetcher=counting_fetcher)

    assert len(kept) == cap, f"expected {cap} kept tickers, got {len(kept)}"
    assert drops == 0, "all tickers are valid; no drops expected"
    assert call_count <= cap * 3, (
        f"price_fetcher called {call_count} times with cap={cap}; "
        f"must be at most cap*3={cap * 3}"
    )


def test_validate_and_cap_probe_bound_stops_after_cap_valid():
    """The loop exits as soon as cap valid tickers are accumulated, even when
    there are many more candidates remaining.  The kept list must be exactly
    the first cap valid tickers in input order.
    """
    cap = 3
    # 20 tickers: first 10 valid (price 50), last 10 also valid but must not be reached.
    tickers = [f"GOOD{i}" for i in range(20)]
    probed = []

    def recording_fetcher(ticker, _as_of):
        probed.append(ticker)
        return 50.0

    kept, drops = validate_and_cap(tickers, ["US"], cap=cap, price_fetcher=recording_fetcher)

    assert kept == ["GOOD0", "GOOD1", "GOOD2"]
    # Only exactly cap fetches: once 3 valid tickers are kept the loop breaks.
    assert len(probed) == cap, (
        f"expected exactly {cap} price probes (one per kept ticker), got {len(probed)}: {probed}"
    )


def test_validate_and_cap_probe_count_includes_only_probed_and_rejected():
    """drops counts only tickers that were actually probed (suffix-valid) and then
    rejected by the price fetcher.  Tickers skipped because cap was already
    filled are NOT drops.
    """
    cap = 2
    # Order: AAPL (keep), MSFT (keep, fills cap), NVDA (skipped — never probed)
    tickers = ["AAPL", "MSFT", "NVDA"]
    fetch = _prices(AAPL=100.0, MSFT=200.0, NVDA=300.0)

    kept, drops = validate_and_cap(tickers, ["US"], cap=cap, price_fetcher=fetch)

    assert kept == ["AAPL", "MSFT"]
    assert drops == 0, (
        "NVDA was skipped after cap was satisfied — it is untaken slack, not a drop"
    )


# ---------------------------------------------------------------------------
# Fix 3 — cap bool rejection (LOW)
# ---------------------------------------------------------------------------


def test_set_selection_cap_true_raises_value_error(tmp_path):
    """Fix 3: cap=True must raise ValueError — bool must not coerce to int 1."""
    from app.sqlite_store import SqliteStore

    db = tmp_path / "bool_cap.db"
    store = SqliteStore(db_path=db)
    store.close()

    with pytest.raises(ValueError, match="cap must be an integer"):
        set_selection(str(db), themes=[], exchanges=["US"], cap=True)


def test_set_selection_cap_false_raises_value_error(tmp_path):
    """Fix 3: cap=False must raise ValueError — bool must not coerce to int 0."""
    from app.sqlite_store import SqliteStore

    db = tmp_path / "bool_cap.db"
    store = SqliteStore(db_path=db)
    store.close()

    with pytest.raises(ValueError, match="cap must be an integer"):
        set_selection(str(db), themes=[], exchanges=["US"], cap=False)
