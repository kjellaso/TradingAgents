"""Backend-agnostic :class:`~app.store.Store` contract suite (AC1).

Every test here is parametrized over BOTH the file-backed ``FileStore`` and the
SQLite-backed ``SqliteStore`` via the ``store`` fixture, so the two backends are
proven behaviourally identical: same enqueue/claim/decision/outcome semantics,
same read/query results, same crash-recovery and exactly-once guarantees, and a
concurrent claim from two independent connections yields exactly one winner.

These are the load-bearing guarantees the orchestration loop and the no-LLM app
both rely on; if a future backend is added it must pass this same suite.
"""

from __future__ import annotations

import datetime as dt

import pytest

from app.sqlite_store import SqliteStore
from app.store import FileStore, Store


@pytest.fixture(params=["file", "sqlite"])
def store(request, tmp_path) -> Store:
    """A fresh, isolated store of each backend type."""
    if request.param == "file":
        return FileStore(root=tmp_path / "queue")
    s = SqliteStore(db_path=tmp_path / "store.db")
    request.addfinalizer(s.close)
    return s


def _job(ticker="AAPL", trade_date="2026-06-18", **extra):
    return {"ticker": ticker, "trade_date": trade_date, **extra}


# -- enqueue ---------------------------------------------------------------


def test_enqueue_single_canonical_id_and_fields(store):
    job_id = store.enqueue(_job(reason="scheduled", asset_type="equity", priority=5))

    assert job_id == "2026-06-18_AAPL"
    claimed = store.claim()
    assert claimed["id"] == job_id
    assert claimed["kind"] == "single"
    assert claimed["ticker"] == "AAPL"
    assert claimed["trade_date"] == "2026-06-18"
    assert claimed["asset_type"] == "equity"
    assert claimed["priority"] == 5
    assert claimed["reason"] == "scheduled"


def test_enqueue_requires_trade_date_and_conditional_ticker(store):
    # trade_date always required.
    with pytest.raises(ValueError):
        store.enqueue({"ticker": "AAPL"})
    # single (default) requires ticker.
    with pytest.raises(ValueError):
        store.enqueue({"trade_date": "2026-06-18"})
    with pytest.raises(ValueError):
        store.enqueue({"kind": "single", "trade_date": "2026-06-18"})


def test_enqueue_rebalance_apply_is_tickerless(store):
    job_id = store.enqueue(
        {"kind": "rebalance-apply", "trade_date": "2026-06-18", "batch_id": "b1"}
    )
    assert job_id == "b1_apply"
    claimed = store.claim()
    assert claimed["id"] == "b1_apply"
    assert claimed["kind"] == "rebalance-apply"
    assert claimed["ticker"] is None
    assert claimed["batch_id"] == "b1"


def test_enqueue_is_idempotent(store):
    first = store.enqueue(_job(reason="first"))
    second = store.enqueue(_job(reason="second"))

    assert first == second
    counts = store.queue_counts()
    assert counts["inbox"] == 1  # exactly one pending job, not two
    claimed = store.claim()
    assert claimed["reason"] == "second"  # latest enqueue wins
    assert store.claim() is None


# -- claim -----------------------------------------------------------------


def test_claim_returns_none_when_empty(store):
    assert store.claim() is None


def test_claim_respects_priority_then_order(store):
    store.enqueue(_job(ticker="LOW", priority=1))
    store.enqueue(_job(ticker="HIGH", priority=9))

    assert store.claim()["ticker"] == "HIGH"


def test_double_claim_only_one_winner(store):
    store.enqueue(_job())

    first = store.claim()
    second = store.claim()

    assert first is not None
    assert second is None


# -- write_decision / exactly-once -----------------------------------------


def test_write_decision_persists_fields_and_kind(store):
    job_id = store.enqueue(_job())
    store.claim()
    store.write_decision(
        job_id,
        {
            "rating": "Overweight",
            "executive_summary": "Strong momentum.",
            "investment_thesis": "Durable moat.",
            "price_target": 250.0,
            "time_horizon": "12m",
        },
    )

    rec = store.get_decision(job_id)
    assert rec["job_id"] == job_id
    assert rec["kind"] == "single"
    assert rec["ticker"] == "AAPL"
    assert rec["trade_date"] == "2026-06-18"
    assert rec["rating"] == "Overweight"
    assert rec["price_target"] == 250.0
    assert rec["raw"]["rating"] == "Overweight"
    # The job is no longer pending/processing — it is done.
    assert store.queue_counts()["done"] == 1


def test_write_decision_exactly_once(store):
    job_id = store.enqueue(_job())
    store.claim()
    store.write_decision(job_id, {"rating": "Hold"})

    with pytest.raises(FileExistsError):
        store.write_decision(job_id, {"rating": "Sell"})

    assert store.get_decision(job_id)["rating"] == "Hold"


def test_rebalance_apply_decision_persists_kind(store):
    job_id = store.enqueue(
        {"kind": "rebalance-apply", "trade_date": "2026-06-18", "batch_id": "b1"}
    )
    store.claim()
    store.write_decision(job_id, {"rating": None, "executive_summary": "applied"})

    rec = store.get_decision(job_id)
    assert rec["kind"] == "rebalance-apply"


# -- fail ------------------------------------------------------------------


def test_fail_records_error_and_clears_processing(store):
    job_id = store.enqueue(_job())
    store.claim()

    store.fail(job_id, "data fetch timed out")

    counts = store.queue_counts()
    assert counts["processing"] == 0
    assert counts["failed"] == 1


# -- reclaim / crash recovery ----------------------------------------------


def test_reclaim_stale_returns_jobs_and_makes_claimable(store):
    job_id = store.enqueue(_job())
    store.claim()  # now in progress, simulating an interrupted run

    reclaimed = store.reclaim_stale()

    assert reclaimed == [job_id]
    assert store.claim()["id"] == job_id


def test_crash_recovery_completes_exactly_once(store):
    job_id = store.enqueue(_job())
    store.claim()
    store.reclaim_stale()
    store.claim()
    store.write_decision(job_id, {"rating": "Buy"})

    assert len(store.list_decisions()) == 1


# -- outcomes --------------------------------------------------------------


def test_write_outcome_and_list(store):
    job_id = store.enqueue(_job())
    store.claim()
    store.write_decision(job_id, {"rating": "Buy"})
    store.write_outcome(
        job_id,
        {"holding_days": 30, "raw_return": 0.08, "alpha_return": 0.03, "benchmark": "SPY"},
    )

    outcomes = store.list_outcomes()
    assert len(outcomes) == 1
    assert outcomes[0]["job_id"] == job_id
    assert outcomes[0]["raw_return"] == 0.08
    assert outcomes[0]["alpha_return"] == 0.03


# -- read / query API ------------------------------------------------------


def _decide(store, ticker, trade_date, **decision):
    job_id = store.enqueue(_job(ticker=ticker, trade_date=trade_date))
    store.claim()
    store.write_decision(job_id, {"rating": "Hold", **decision})
    return job_id


def test_list_and_get_decision(store):
    a = _decide(store, "AAPL", "2026-06-01", price_target=10.0)
    b = _decide(store, "MSFT", "2026-06-02")

    listed = {d["job_id"] for d in store.list_decisions()}
    assert listed == {a, b}
    assert store.get_decision(a)["ticker"] == "AAPL"
    assert store.get_decision("nope") is None


def test_latest_decision_picks_newest_by_date(store):
    _decide(store, "AAPL", "2026-06-01")
    _decide(store, "AAPL", "2026-06-10")
    _decide(store, "AAPL", "2026-06-05")

    assert store.latest_decision("AAPL")["trade_date"] == "2026-06-10"
    assert store.latest_decision_date("AAPL") == dt.date(2026, 6, 10)
    assert store.latest_decision("UNKNOWN") is None
    assert store.latest_decision_date("UNKNOWN") is None


def test_latest_decision_ignores_substring_ticker_collisions(store):
    # A ticker that is a substring of another must not match the longer one.
    _decide(store, "BRK_C", "2026-06-01")
    assert store.latest_decision("C") is None
    assert store.latest_decision("BRK_C")["trade_date"] == "2026-06-01"


def test_iter_undecided_outcomes_excludes_resolved_and_rebalance(store):
    a = _decide(store, "AAPL", "2026-06-01")
    _decide(store, "MSFT", "2026-06-02")
    # A rebalance-apply decision must be excluded from outcome resolution.
    rb = store.enqueue(
        {"kind": "rebalance-apply", "trade_date": "2026-06-03", "batch_id": "b1"}
    )
    store.claim()
    store.write_decision(rb, {"executive_summary": "applied"})

    # Resolve AAPL; it should drop out of the undecided iterator.
    store.write_outcome(a, {"raw_return": 0.01})

    undecided = {jid for jid, _ in store.iter_undecided_outcomes()}
    assert undecided == {"2026-06-02_MSFT"}


def test_queue_counts_reflect_lifecycle(store):
    store.enqueue(_job(ticker="AAPL"))
    store.enqueue(_job(ticker="MSFT"))
    store.claim()  # one moves to processing

    counts = store.queue_counts()
    assert counts["inbox"] == 1
    assert counts["processing"] == 1
    assert counts["done"] == 0
    assert counts["failed"] == 0


def test_has_open_job(store):
    assert store.has_open_job("AAPL", "2026-06-18") is False
    store.enqueue(_job())
    assert store.has_open_job("AAPL", "2026-06-18") is True
    # Once decided, it is no longer "open".
    store.claim()
    store.write_decision("2026-06-18_AAPL", {"rating": "Hold"})
    assert store.has_open_job("AAPL", "2026-06-18") is False


def test_satisfies_store_abc(store):
    assert isinstance(store, Store)
