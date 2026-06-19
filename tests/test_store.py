"""Unit tests for the file-backed job :class:`~app.store.FileStore`.

These exercise the load-bearing guarantees the orchestration loop relies on:
atomic claim, no double-claim, crash recovery via ``reclaim_stale``,
exactly-once decision writes, and idempotent re-enqueue.
"""

import json

import pytest

from app.store import FileStore, make_job_id


@pytest.fixture()
def store(tmp_path):
    """A FileStore rooted in an isolated temp directory."""
    return FileStore(root=tmp_path / "queue")


def _job(ticker="AAPL", trade_date="2026-06-18", **extra):
    return {"ticker": ticker, "trade_date": trade_date, **extra}


def test_init_creates_all_subdirs(tmp_path):
    store = FileStore(root=tmp_path / "queue")
    for sub in ("inbox", "processing", "done", "failed", "outcomes"):
        assert (store.root / sub).is_dir()


def test_enqueue_writes_pending_job_with_canonical_id(store):
    job_id = store.enqueue(_job(reason="scheduled", asset_type="equity", priority=5))

    assert job_id == "2026-06-18_AAPL"
    path = store.inbox_dir / f"{job_id}.json"
    assert path.exists()
    record = json.loads(path.read_text())
    assert record["id"] == job_id
    assert record["ticker"] == "AAPL"
    assert record["trade_date"] == "2026-06-18"
    assert record["asset_type"] == "equity"
    assert record["priority"] == 5
    assert record["reason"] == "scheduled"
    assert record["created_at"]  # auto-filled


def test_enqueue_requires_ticker_and_date(store):
    """Contract (deliberately relaxed): a ``trade_date`` is always required, and
    a ``ticker`` is required only for the default ``single`` kind.

    The pre-rebalance contract mandated ``ticker`` unconditionally; the rebalance
    work makes ``ticker`` optional for non-``single`` jobs (e.g. a ticker-less
    ``rebalance-apply`` job keyed by ``batch_id``). This is an intentional
    contract rewrite (plan AC11), not a regression.
    """
    # Missing trade_date is always invalid.
    with pytest.raises(ValueError):
        store.enqueue({"ticker": "AAPL"})
    # A 'single' job (the default kind) still requires a ticker.
    with pytest.raises(ValueError):
        store.enqueue({"trade_date": "2026-06-18"})
    with pytest.raises(ValueError):
        store.enqueue({"kind": "single", "trade_date": "2026-06-18"})

    # A non-single, ticker-less job is now valid when it carries a batch_id.
    job_id = store.enqueue(
        {"kind": "rebalance-apply", "trade_date": "2026-06-18", "batch_id": "b1"}
    )
    assert job_id == "b1_apply"
    record = json.loads((store.inbox_dir / f"{job_id}.json").read_text())
    assert record["kind"] == "rebalance-apply"
    assert record["ticker"] is None
    assert record["batch_id"] == "b1"


def test_enqueue_is_idempotent(store):
    first = store.enqueue(_job(reason="first"))
    second = store.enqueue(_job(reason="second"))

    assert first == second
    # Exactly one inbox file for the job; content reflects the latest enqueue.
    files = list(store.inbox_dir.glob("*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text())["reason"] == "second"


def test_claim_moves_job_to_processing(store):
    job_id = store.enqueue(_job())

    claimed = store.claim()

    assert claimed is not None
    assert claimed["id"] == job_id
    assert not (store.inbox_dir / f"{job_id}.json").exists()
    assert (store.processing_dir / f"{job_id}.json").exists()


def test_claim_returns_none_when_empty(store):
    assert store.claim() is None


def test_claim_respects_priority_then_order(store):
    store.enqueue(_job(ticker="LOW", priority=1))
    store.enqueue(_job(ticker="HIGH", priority=9))

    first = store.claim()

    assert first["ticker"] == "HIGH"


def test_double_claim_only_one_winner(store):
    """A single pending job: first claim wins, second sees None.

    This stands in for two racing loop processes — the atomic ``os.rename``
    ensures only one of them can ever own the job.
    """
    store.enqueue(_job())

    first = store.claim()
    second = store.claim()

    assert first is not None
    assert second is None


def test_reclaim_stale_returns_jobs_to_inbox(store):
    job_id = store.enqueue(_job())
    store.claim()  # now in processing/, simulating an interrupted run
    assert (store.processing_dir / f"{job_id}.json").exists()

    reclaimed = store.reclaim_stale()

    assert reclaimed == [job_id]
    assert (store.inbox_dir / f"{job_id}.json").exists()
    assert not (store.processing_dir / f"{job_id}.json").exists()
    # Reclaimed job is claimable again and completes exactly once.
    assert store.claim()["id"] == job_id


def test_crash_recovery_completes_exactly_once(store):
    """Crash mid-job -> reclaim -> reprocess yields a single decision file."""
    job_id = store.enqueue(_job())
    store.claim()  # crash leaves the job in processing/

    store.reclaim_stale()
    store.claim()
    store.write_decision(job_id, {"rating": "Buy"})

    decisions = list(store.done_dir.glob("*.decision.json"))
    assert len(decisions) == 1


def test_write_decision_writes_all_artifacts_and_moves_to_done(store):
    job_id = store.enqueue(_job())
    store.claim()

    store.write_decision(
        job_id,
        {
            "rating": "Overweight",
            "executive_summary": "Strong momentum.",
            "investment_thesis": "Durable moat and expanding margins.",
            "price_target": 250.0,
            "time_horizon": "12m",
        },
    )

    assert not (store.processing_dir / f"{job_id}.json").exists()
    assert (store.done_dir / f"{job_id}.json").exists()

    decision = json.loads((store.done_dir / f"{job_id}.decision.json").read_text())
    assert decision["job_id"] == job_id
    assert decision["ticker"] == "AAPL"
    assert decision["trade_date"] == "2026-06-18"
    assert decision["rating"] == "Overweight"
    assert decision["price_target"] == 250.0
    assert decision["raw"]["rating"] == "Overweight"

    md = (store.done_dir / f"{job_id}.md").read_text()
    assert "Overweight" in md
    assert "Strong momentum." in md
    assert "Durable moat" in md


def test_write_decision_exactly_once(store):
    job_id = store.enqueue(_job())
    store.claim()
    store.write_decision(job_id, {"rating": "Hold"})

    with pytest.raises(FileExistsError):
        store.write_decision(job_id, {"rating": "Sell"})

    # The first decision is preserved; no duplicate, no overwrite.
    decision = json.loads((store.done_dir / f"{job_id}.decision.json").read_text())
    assert decision["rating"] == "Hold"


def test_fail_records_error_and_clears_processing(store):
    job_id = store.enqueue(_job())
    store.claim()

    store.fail(job_id, "data fetch timed out")

    assert not (store.processing_dir / f"{job_id}.json").exists()
    record = json.loads((store.failed_dir / f"{job_id}.json").read_text())
    assert record["error"] == "data fetch timed out"
    assert record["ticker"] == "AAPL"
    assert record["failed_at"]


def test_write_outcome(store):
    job_id = make_job_id("AAPL", "2026-06-18")

    store.write_outcome(
        job_id,
        {"holding_days": 30, "raw_return": 0.08, "alpha_return": 0.03, "benchmark": "SPY"},
    )

    record = json.loads((store.outcomes_dir / f"{job_id}.json").read_text())
    assert record["job_id"] == job_id
    assert record["raw_return"] == 0.08
    assert record["alpha_return"] == 0.03
    assert record["resolved_at"]


def test_default_store_is_abstract_contract():
    """FileStore satisfies the Store interface so a SQLite impl can swap in."""
    from app.store import Store

    assert issubclass(FileStore, Store)
