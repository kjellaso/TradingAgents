"""Tests for the deterministic, zero-LLM rebalance-apply job (``app.rebalance_apply``).

Covers the plan's money-logic ACs against a TEMP SQLite DB, fully offline:

- AC7: the batch-completion barrier waits for ``done + failed == N``; once
  terminal it snapshots the ledger, reads the committed ratings, computes and
  applies orders in one transaction, and writes a rebalance record + refreshes
  the portfolio summary. The apply path imports no LLM client (subprocess
  ``sys.modules`` delta).
- AC13: 1-of-N failed -> apply proceeds, the failed ticker is HELD at its
  current position (exact resulting weights asserted), and the abort bound
  (too many defers) marks the batch failed with a no-op rebalance record.

The LLM/network seams are never touched: ratings are seeded as decision rows and
prices are supplied by an injected fetcher.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from app.ledger import Ledger
from app.rebalance_apply import apply_batch
from app.sqlite_store import SqliteStore


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "store.db"


@pytest.fixture()
def store(db_path):
    s = SqliteStore(db_path=db_path)
    yield s
    s.close()


def _prices(**kw):
    """Return a price fetcher closure over a fixed {ticker: price} map."""

    def fetch(ticker, _as_of):
        return kw.get(ticker)

    return fetch


def _seed_batch(store, batch_id, trade_date, tickers):
    """Enqueue one rebalance-apply job + N single jobs sharing a batch_id.

    Also seeds the ``batches`` row with ``n_universe = len(tickers)``,
    mirroring what ``enqueue_rebalance_batch`` (scheduler) and
    ``enqueue_screened_batch`` (screen fan-out) both do in production.

    The Phase 2 barrier reads ``batches.n_universe`` and defers on NULL, so
    any helper that seeds a batch for the apply tests MUST create that row
    with N fixed. ``enqueue`` alone only creates a ``jobs`` row, not a
    ``batches`` row, so we must INSERT it explicitly here.
    """
    # Create (or update) the batches row with n_universe set BEFORE the apply
    # job is enqueued, so the barrier can read a non-NULL value immediately.
    tickers = list(tickers)
    n = len(tickers)
    store._write(
        lambda c: c.execute(
            """
            INSERT INTO batches (batch_id, trade_date, status, strategy,
                                 defer_count, n_universe, created_at)
            VALUES (?, ?, 'open', 'value', 0, ?, ?)
            ON CONFLICT(batch_id) DO UPDATE SET
                trade_date=excluded.trade_date,
                n_universe=excluded.n_universe
            """,
            (batch_id, trade_date, n, datetime.now(timezone.utc).isoformat()),
        )
    )
    store.enqueue({"kind": "rebalance-apply", "trade_date": trade_date, "batch_id": batch_id})
    for ticker in tickers:
        store.enqueue(
            {
                "kind": "single",
                "ticker": ticker,
                "trade_date": trade_date,
                "batch_id": batch_id,
            }
        )


def _claim_until(store, job_id):
    """Claim jobs until ``job_id`` is the claimed one.

    Non-target jobs claimed along the way are simply left in the in-progress
    state (which is neither 'done' nor 'failed', so it keeps the batch
    non-terminal) — nothing is discarded, so the target is always reachable.
    """
    seen = []
    while True:
        job = store.claim()
        assert job is not None, f"ran out of jobs before {job_id}; saw {seen}"
        seen.append(job["id"])
        if job["id"] == job_id:
            return


def _decide(store, ticker, trade_date, rating):
    """Move the single job for ticker to 'done' with the given rating."""
    job_id = f"{trade_date}_{ticker}"
    _claim_until(store, job_id)
    store.write_decision(job_id, {"ticker": ticker, "trade_date": trade_date, "rating": rating})


def _fail(store, ticker, trade_date):
    job_id = f"{trade_date}_{ticker}"
    _claim_until(store, job_id)
    store.fail(job_id, "data fetch timed out")


# ---------------------------------------------------------------------------
# AC7 — barrier + apply + record + summary
# ---------------------------------------------------------------------------


def test_barrier_defers_until_all_terminal(store, db_path):
    """While the batch is incomplete the apply job defers (and re-enqueues)."""
    _seed_batch(store, "b1", "2026-06-19", ["AAPL", "MSFT"])
    # Only one of the two single jobs is done; MSFT stays non-terminal.
    _decide(store, "AAPL", "2026-06-19", "Buy")

    result = apply_batch("b1", db_path=db_path, price_fetcher=_prices(AAPL=100.0, MSFT=200.0))

    assert result.status == "deferred"
    assert result.n_universe == 2
    assert result.n_done == 1
    assert result.n_failed == 0
    # No rebalance record yet, ledger untouched.
    led = Ledger(db_path=db_path)
    try:
        assert led.snapshot().positions == {}
    finally:
        led.close()


def test_apply_when_terminal_writes_orders_record_and_summary(store, db_path):
    """AC7: terminal batch -> orders applied, rebalance record + summary written."""
    _seed_batch(store, "b1", "2026-06-19", ["AAPL", "MSFT"])
    _decide(store, "AAPL", "2026-06-19", "Buy")
    _decide(store, "MSFT", "2026-06-19", "Buy")

    result = apply_batch(
        "b1", db_path=db_path, price_fetcher=_prices(AAPL=100.0, MSFT=200.0)
    )

    assert result.status == "applied"
    assert result.n_universe == 2 and result.n_done == 2 and result.n_failed == 0
    # Two Buys, equal conviction, each capped at 25% (0.95/2 = 0.475 -> cap 0.25).
    assert result.plan.targets == {"AAPL": 0.25, "MSFT": 0.25}
    assert {o.ticker for o in result.orders} == {"AAPL", "MSFT"}

    # Ledger now holds both positions; rebalance record + summary persisted.
    conn = SqliteStore(db_path=db_path)
    try:
        rec = conn._conn.execute("SELECT * FROM rebalances WHERE batch_id='b1'").fetchone()
        assert rec["status"] == "applied"
        assert rec["n_orders"] == 2
        detail = json.loads(rec["detail"])
        assert detail["targets"] == {"AAPL": 0.25, "MSFT": 0.25}

        summary = conn._conn.execute("SELECT * FROM portfolio_summary WHERE id=1").fetchone()
        assert summary is not None
        assert summary["total_value"] > 0
    finally:
        conn.close()


def test_apply_is_idempotent(store, db_path):
    """Re-running apply on an already-applied batch is a no-op."""
    _seed_batch(store, "b1", "2026-06-19", ["AAPL"])
    _decide(store, "AAPL", "2026-06-19", "Buy")
    fetch = _prices(AAPL=100.0)

    first = apply_batch("b1", db_path=db_path, price_fetcher=fetch)
    assert first.status in ("applied", "noop")

    second = apply_batch("b1", db_path=db_path, price_fetcher=fetch)
    assert second.status == "noop"
    assert second.reason == "already-applied"

    # Exactly one trade set — the second call added nothing.
    led = Ledger(db_path=db_path)
    try:
        assert len(led.list_trades()) == first.n_universe  # one buy for AAPL
    finally:
        led.close()


def test_all_sell_goes_to_cash_no_orders(store, db_path):
    """All-Sell ratings -> 100% cash target, no buy orders from an all-cash start."""
    _seed_batch(store, "b1", "2026-06-19", ["AAPL", "MSFT"])
    _decide(store, "AAPL", "2026-06-19", "Sell")
    _decide(store, "MSFT", "2026-06-19", "Sell")

    result = apply_batch("b1", db_path=db_path, price_fetcher=_prices(AAPL=100.0, MSFT=200.0))

    assert result.status == "noop"  # nothing to buy from all-cash; targets all 0
    assert result.plan.targets == {"AAPL": 0.0, "MSFT": 0.0}
    assert result.orders == []


# ---------------------------------------------------------------------------
# AC13 — failed ticker held + abort bound
# ---------------------------------------------------------------------------


def test_one_failed_ticker_is_held_exact_weights(store, db_path):
    """AC13: 1 of N failed -> apply proceeds, failed ticker HELD, exact weights.

    Start all-cash. 2 of 3 tickers come back Buy; the 3rd job failed. The failed
    ticker has no current position, so 'held at current weight' = 0: it must get
    NO order and NO target weight. The two done Buys are each capped at 25%.
    """
    _seed_batch(store, "b1", "2026-06-19", ["AAPL", "MSFT", "NVDA"])
    _decide(store, "AAPL", "2026-06-19", "Buy")
    _decide(store, "MSFT", "2026-06-19", "Buy")
    _fail(store, "NVDA", "2026-06-19")

    result = apply_batch(
        "b1",
        db_path=db_path,
        price_fetcher=_prices(AAPL=100.0, MSFT=200.0, NVDA=50.0),
    )

    assert result.status == "applied"
    assert result.n_done == 2 and result.n_failed == 1
    assert result.held == ["NVDA"]
    # Failed ticker held at current weight (0.0) -> no target weight beyond 0, no order.
    assert result.plan.targets["NVDA"] == 0.0
    assert {o.ticker for o in result.orders} == {"AAPL", "MSFT"}
    assert all(o.ticker != "NVDA" for o in result.orders)
    # The two done Buys are each capped at 25%.
    assert result.plan.targets["AAPL"] == 0.25
    assert result.plan.targets["MSFT"] == 0.25

    # NVDA never entered the ledger (truly held / untouched).
    led = Ledger(db_path=db_path)
    try:
        assert "NVDA" not in led.snapshot().positions
    finally:
        led.close()


def test_held_existing_position_is_not_force_sold(store, db_path):
    """A failed ticker that we ALREADY hold must not be force-sold to 0."""
    # Seed an existing NVDA position by applying a prior all-NVDA batch.
    _seed_batch(store, "b0", "2026-06-18", ["NVDA"])
    _decide(store, "NVDA", "2026-06-18", "Buy")
    apply_batch("b0", db_path=db_path, price_fetcher=_prices(NVDA=50.0))

    led = Ledger(db_path=db_path)
    try:
        assert led.snapshot().positions.get("NVDA", (0, 0))[0] > 0
        qty_before = led.snapshot().positions["NVDA"][0]
    finally:
        led.close()

    # New batch: NVDA's job FAILS; AAPL comes back Buy. NVDA must be HELD.
    _seed_batch(store, "b1", "2026-06-19", ["AAPL", "NVDA"])
    _decide(store, "AAPL", "2026-06-19", "Buy")
    _fail(store, "NVDA", "2026-06-19")

    result = apply_batch(
        "b1", db_path=db_path, price_fetcher=_prices(AAPL=100.0, NVDA=50.0)
    )

    assert result.status == "applied"
    assert result.held == ["NVDA"]
    # No sell order for the held ticker.
    assert all(o.ticker != "NVDA" for o in result.orders)

    led = Ledger(db_path=db_path)
    try:
        assert led.snapshot().positions["NVDA"][0] == qty_before  # unchanged
    finally:
        led.close()


def test_abort_bound_marks_batch_failed_with_noop_record(store, db_path):
    """AC13: exceeding the defer bound fails the batch + writes a no-op record."""
    _seed_batch(store, "b1", "2026-06-19", ["AAPL", "MSFT"])
    # Never complete the batch; only one done so it stays non-terminal.
    _decide(store, "AAPL", "2026-06-19", "Buy")

    fetch = _prices(AAPL=100.0, MSFT=200.0)
    last = None
    # max_defers=2 -> 1st and 2nd defer, 3rd trips the abort bound.
    for _ in range(3):
        last = apply_batch("b1", db_path=db_path, price_fetcher=fetch, max_defers=2)

    assert last.status == "aborted"

    conn = SqliteStore(db_path=db_path)
    try:
        rec = conn._conn.execute("SELECT * FROM rebalances WHERE batch_id='b1'").fetchone()
        assert rec["status"] == "failed"
        assert rec["n_orders"] == 0
        assert rec["detail"] is None  # no-op record carries no plan
        batch = conn._conn.execute("SELECT status FROM batches WHERE batch_id='b1'").fetchone()
        assert batch["status"] == "failed"
    finally:
        conn.close()

    # Ledger never mutated by an aborted batch.
    led = Ledger(db_path=db_path)
    try:
        assert led.snapshot().positions == {}
    finally:
        led.close()


# ---------------------------------------------------------------------------
# No-LLM guarantee (AC7)
# ---------------------------------------------------------------------------


def test_rebalance_apply_imports_no_llm_client():
    """The apply path must pull in zero LLM clients (subprocess sys.modules delta)."""
    # Forbidden = actual LLM clients / graph orchestration. NOT the whole
    # `tradingagents` package: importing `tradingagents.agents.schemas`
    # (pure-pydantic PortfolioRating) is fine and expected, exactly as the
    # outcomes/scheduler no-LLM tests treat it.
    code = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "import app.rebalance_apply  # noqa\n"
        "new = set(sys.modules) - before\n"
        "forbidden_prefixes = ('anthropic', 'openai', 'langchain', 'langgraph', "
        "'tradingagents.llm_clients', 'tradingagents.graph', 'tradingagents.agents.utils')\n"
        "leaked = sorted(m for m in new if any(m == p or m.startswith(p + '.') or "
        "m.split('.')[0] in {'anthropic', 'openai', 'langchain', 'langgraph'} "
        "for p in forbidden_prefixes))\n"
        "assert not leaked, 'rebalance_apply pulled in LLM modules: ' + repr(leaked)\n"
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
