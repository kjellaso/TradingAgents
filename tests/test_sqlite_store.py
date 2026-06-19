"""SqliteStore-specific tests: schema, idempotency index, and concurrency.

The cross-backend behavioural parity lives in ``test_store_contract.py``; this
file covers what is unique to the SQLite backend:

- the WAL/connection helper and pragmas,
- the partial UNIQUE index that enforces one open rebalance-apply per date
  (closing the POST /analyze TOCTOU race) at the DB layer,
- concurrent claim from two independent connections → exactly one winner (AC1),
- concurrent enqueue + claim against one WAL DB neither deadlocks nor loses a
  write (AC12).
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

from app.sqlite_store import DEFAULT_DB_PATH, SqliteStore, connect


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "store.db"


@pytest.fixture()
def store(db_path):
    s = SqliteStore(db_path=db_path)
    yield s
    s.close()


def _job(ticker="AAPL", trade_date="2026-06-18", **extra):
    return {"ticker": ticker, "trade_date": trade_date, **extra}


# -- connection / pragmas --------------------------------------------------


def test_connect_sets_wal_and_busy_timeout(db_path):
    conn = connect(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        conn.close()


def test_default_db_path_is_under_tradingagents():
    assert DEFAULT_DB_PATH.name == "tradingagents.db"
    assert DEFAULT_DB_PATH.parent.name == ".tradingagents"


def test_schema_has_ledger_and_batch_tables(store):
    names = {
        r["name"]
        for r in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert {"jobs", "decisions", "outcomes", "positions", "trades", "ledger_meta", "batches"} <= names


# -- partial unique index: one open rebalance-apply per date ---------------


def test_partial_unique_index_blocks_second_open_rebalance_same_date(store):
    store.enqueue({"kind": "rebalance-apply", "trade_date": "2026-06-18", "batch_id": "b1"})

    # A different batch_id, same date, while the first is still open: the
    # partial unique index must reject the second open apply for that date.
    with pytest.raises(sqlite3.IntegrityError):
        store.enqueue({"kind": "rebalance-apply", "trade_date": "2026-06-18", "batch_id": "b2"})


def test_partial_unique_index_allows_after_first_resolves(store):
    store.enqueue({"kind": "rebalance-apply", "trade_date": "2026-06-18", "batch_id": "b1"})
    store.claim()
    store.write_decision("b1_apply", {"executive_summary": "applied"})

    # First apply is now 'done' (not pending/in_progress), so the partial index
    # no longer covers it and a fresh apply for the same date is allowed.
    job_id = store.enqueue(
        {"kind": "rebalance-apply", "trade_date": "2026-06-18", "batch_id": "b2"}
    )
    assert job_id == "b2_apply"


def test_same_open_rebalance_reenqueue_is_idempotent(store):
    a = store.enqueue({"kind": "rebalance-apply", "trade_date": "2026-06-18", "batch_id": "b1"})
    b = store.enqueue({"kind": "rebalance-apply", "trade_date": "2026-06-18", "batch_id": "b1"})
    assert a == b  # same id -> ON CONFLICT(id) update, no index violation


# -- re-enqueue lifecycle reset / robustness -------------------------------


def test_reenqueue_of_failed_job_clears_error_and_is_claimable(store):
    job_id = store.enqueue(_job())
    store.claim()
    store.fail(job_id, "boom")
    assert store.queue_counts()["failed"] == 1

    # Re-enqueue resets the terminal job to pending and clears its error.
    again = store.enqueue(_job(reason="retry"))
    assert again == job_id
    counts = store.queue_counts()
    assert counts["failed"] == 0
    assert counts["inbox"] == 1
    claimed = store.claim()
    assert claimed["id"] == job_id
    assert claimed["reason"] == "retry"


def test_write_decision_tolerates_non_json_raw(store):
    """A non-JSON-serializable value in ``raw`` must not discard the decision."""
    job_id = store.enqueue(_job())
    store.claim()

    class _Weird:
        def __str__(self):
            return "weird-value"

    # default=str in the raw dump keeps this from raising mid-transaction.
    store.write_decision(job_id, {"rating": "Buy", "raw": {"obj": _Weird()}})

    rec = store.get_decision(job_id)
    assert rec["rating"] == "Buy"
    assert rec["raw"]["obj"] == "weird-value"


# -- concurrent claim: exactly one winner (AC1) ----------------------------


def test_concurrent_claim_two_connections_one_winner(db_path):
    seed = SqliteStore(db_path=db_path)
    seed.enqueue(_job())
    seed.close()

    results: list[dict | None] = []
    barrier = threading.Barrier(2)

    def worker():
        s = SqliteStore(db_path=db_path)
        try:
            barrier.wait()
            results.append(s.claim())
        finally:
            s.close()

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    winners = [r for r in results if r is not None]
    assert len(winners) == 1, f"expected exactly one winner, got {results}"


# -- concurrency: enqueue + claim, no deadlock / no lost write (AC12) -------


def test_concurrent_enqueue_and_claim_no_lost_write(db_path):
    """N producers enqueue distinct jobs while M consumers claim concurrently.

    Every enqueued job must end up either still pending or claimed exactly once
    — never lost, and the run must not deadlock (WAL + busy_timeout + BEGIN
    IMMEDIATE + bounded retry).
    """
    n_jobs = 40
    tickers = [f"T{i:03d}" for i in range(n_jobs)]
    claimed_ids: list[str] = []
    lock = threading.Lock()
    start = threading.Barrier(6)  # 3 producers + 3 consumers

    def producer(chunk):
        s = SqliteStore(db_path=db_path)
        try:
            start.wait()
            for t in chunk:
                s.enqueue(_job(ticker=t))
        finally:
            s.close()

    def consumer():
        s = SqliteStore(db_path=db_path)
        try:
            start.wait()
            for _ in range(200):
                job = s.claim()
                if job is not None:
                    with lock:
                        claimed_ids.append(job["id"])
        finally:
            s.close()

    chunks = [tickers[0::3], tickers[1::3], tickers[2::3]]
    threads = [threading.Thread(target=producer, args=(c,)) for c in chunks]
    threads += [threading.Thread(target=consumer) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "a worker deadlocked"

    # No job was claimed twice.
    assert len(claimed_ids) == len(set(claimed_ids)), "a job was double-claimed"

    # No write was lost: claimed + still-pending == all enqueued jobs.
    final = SqliteStore(db_path=db_path)
    try:
        pending = final.queue_counts()["inbox"]
        all_ids = {
            r["id"] for r in final._conn.execute("SELECT id FROM jobs").fetchall()
        }
    finally:
        final.close()
    assert all_ids == {f"2026-06-18_{t}" for t in tickers}
    assert len(claimed_ids) + pending == n_jobs
