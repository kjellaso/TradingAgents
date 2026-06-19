"""Tests for the deterministic loop-driver glue (``app.loop_support``).

The LLM orchestration is *mocked* (a plain callable) so the loop's crash-safe
contract can be exercised offline. Covers:

- AC6: crash recovery via ``startup_reclaim``, and exactly-once decision writes
  under a simulated mid-job kill (re-claim + re-run never duplicates).
- AC7: ``run_one_job`` is stateless between jobs (fresh context per job) and the
  forever-loop never crashes — a raising orchestrator routes the job to
  ``store.fail`` and processing continues.
"""

from __future__ import annotations

import json
import shutil
import sys

import pytest

from app.loop_support import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    JobResult,
    claim_next_job,
    route_job,
    run_one_job,
    startup_reclaim,
)
from app.store import FileStore, make_job_id


@pytest.fixture()
def store(tmp_path):
    return FileStore(root=tmp_path / "queue")


def _decision(ticker="AAPL", trade_date="2026-06-18"):
    return {
        "ticker": ticker,
        "trade_date": trade_date,
        "rating": "Buy",
        "executive_summary": "Enter now.",
        "investment_thesis": "Strong growth.",
        "price_target": 200.0,
        "time_horizon": "3-6 months",
        "raw": {"final_trade_decision": "Rating: Buy"},
    }


# --- claim / poll passthroughs ----------------------------------------------


def test_claim_next_job_returns_none_when_empty(store):
    assert claim_next_job(store) is None


def test_claim_next_job_returns_claimed(store):
    store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-18"})
    job = claim_next_job(store)
    assert job["id"] == make_job_id("AAPL", "2026-06-18")


def test_default_poll_interval_is_30():
    assert DEFAULT_POLL_INTERVAL_SECONDS == 30


# --- happy path --------------------------------------------------------------


def test_run_one_job_success_writes_decision(store):
    store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-18"})
    job = claim_next_job(store)

    result = run_one_job(store, job, lambda j: _decision())

    assert result == JobResult(job_id=job["id"], status="done", error=None)
    decision_path = store.done_dir / f"{job['id']}.decision.json"
    assert decision_path.exists()
    assert json.loads(decision_path.read_text())["rating"] == "Buy"
    # Moved out of processing/.
    assert not (store.processing_dir / f"{job['id']}.json").exists()


# --- AC4/R2: never crash the loop on a bad job ------------------------------


def test_run_one_job_orchestrator_raises_routes_to_failed(store):
    store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-18"})
    job = claim_next_job(store)

    def boom(_job):
        raise RuntimeError("subagent exploded")

    result = run_one_job(store, job, boom)

    assert result.status == "failed"
    assert "subagent exploded" in result.error
    # Job recorded as failed, removed from processing/, no decision written.
    failed_path = store.failed_dir / f"{job['id']}.json"
    assert failed_path.exists()
    assert json.loads(failed_path.read_text())["error"].endswith("subagent exploded")
    assert not (store.processing_dir / f"{job['id']}.json").exists()
    assert not (store.done_dir / f"{job['id']}.decision.json").exists()


def test_run_one_job_missing_id_fails_without_raising(store):
    result = run_one_job(store, {"ticker": "AAPL"}, lambda j: _decision())
    assert result.status == "failed"
    assert "missing id" in result.error


def test_loop_continues_after_a_bad_job(store):
    """A failing job must not stop the next good job from completing."""
    store.enqueue({"ticker": "BAD", "trade_date": "2026-06-18"})
    store.enqueue({"ticker": "GOOD", "trade_date": "2026-06-18"})

    results = []
    while (job := claim_next_job(store)) is not None:
        ticker = job["ticker"]
        if ticker == "BAD":
            results.append(run_one_job(store, job, lambda j: (_ for _ in ()).throw(ValueError("nope"))))
        else:
            results.append(
                run_one_job(store, job, lambda j: _decision(ticker=j["ticker"]))
            )

    statuses = {r.job_id: r.status for r in results}
    assert statuses[make_job_id("BAD", "2026-06-18")] == "failed"
    assert statuses[make_job_id("GOOD", "2026-06-18")] == "done"


# --- AC6: crash recovery + exactly-once -------------------------------------


def test_startup_reclaim_returns_stuck_jobs_to_inbox(store):
    store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-18"})
    job = claim_next_job(store)  # now in processing/ (simulating an interrupted run)
    assert (store.processing_dir / f"{job['id']}.json").exists()

    reclaimed = startup_reclaim(store)

    assert job["id"] in reclaimed
    assert (store.inbox_dir / f"{job['id']}.json").exists()
    assert not (store.processing_dir / f"{job['id']}.json").exists()


def test_full_recovery_chain_reclaim_then_complete(store):
    """AC6: reclaim a stuck job, re-claim it, and complete it exactly once."""
    store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-18"})
    job_id = make_job_id("AAPL", "2026-06-18")
    # Simulate an interrupted run: claimed but never finished.
    claim_next_job(store)
    assert (store.processing_dir / f"{job_id}.json").exists()

    # Restart: reclaim, then drain the inbox as the loop would.
    reclaimed = startup_reclaim(store)
    assert job_id in reclaimed

    job = claim_next_job(store)
    assert job["id"] == job_id
    result = run_one_job(store, job, lambda j: _decision())

    assert result.status == "done"
    assert (store.done_dir / f"{job_id}.decision.json").exists()
    assert len(list(store.done_dir.glob("*.decision.json"))) == 1


def test_mid_write_kill_then_reclaim_is_exactly_once(store):
    """AC6 (the real path): killed *inside* write_decision, then recovered.

    Reproduces the genuine crash artifact: the decision file was written but the
    process died before ``processing/<id>.json`` was cleared, so the job exists
    in BOTH ``done/`` and ``processing/``. On restart ``startup_reclaim`` returns
    it to the inbox, it is re-claimed and re-run; the re-run must NOT write a
    second decision (``skipped``), the single decision must stand, and crucially
    the stale processing marker must be cleared so the job is not reclaimed
    forever.
    """
    store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-18"})
    job_id = make_job_id("AAPL", "2026-06-18")

    # First pass writes the decision (and clears processing/).
    first = run_one_job(store, claim_next_job(store), lambda j: _decision())
    assert first.status == "done"
    original = (store.done_dir / f"{job_id}.decision.json").read_text()

    # Recreate the mid-write-kill artifact: decision exists AND a processing
    # marker is left behind.
    shutil.copy(
        store.done_dir / f"{job_id}.json",
        store.processing_dir / f"{job_id}.json",
    )

    # Restart recovery: reclaim moves the orphan marker back to inbox/.
    reclaimed = startup_reclaim(store)
    assert job_id in reclaimed

    rejob = claim_next_job(store)
    second = run_one_job(store, rejob, lambda j: _decision())

    assert second.status == "skipped"
    # Exactly one decision, unchanged.
    assert (store.done_dir / f"{job_id}.decision.json").read_text() == original
    assert len(list(store.done_dir.glob("*.decision.json"))) == 1
    # Stale marker cleared — the job will NOT be reclaimed again on next restart.
    assert not (store.processing_dir / f"{job_id}.json").exists()
    assert startup_reclaim(store) == []


def test_re_enqueue_of_decided_job_is_exactly_once(store):
    """Re-enqueuing an already-decided job_id never produces a duplicate decision.

    Distinct from the mid-write-kill path: here the first pass fully completed
    (decision in done/, processing/ cleared), then the same job_id is enqueued
    again and re-claimed. ``run_one_job`` must report ``skipped`` and the single
    decision must stand unchanged.
    """
    store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-18"})
    job_id = make_job_id("AAPL", "2026-06-18")

    # First pass: claim + decide successfully.
    job = claim_next_job(store)
    first = run_one_job(store, job, lambda j: _decision())
    assert first.status == "done"

    # Capture the written decision content for an identity check later.
    decision_path = store.done_dir / f"{job_id}.decision.json"
    original = decision_path.read_text()

    # Re-enqueue overwrites (idempotent job_id) and is re-claimed; the second
    # write must be swallowed as exactly-once.
    store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-18"})
    rejob = claim_next_job(store)
    second = run_one_job(store, rejob, lambda j: _decision())

    assert second.status == "skipped"
    # Exactly one decision, unchanged.
    assert decision_path.read_text() == original
    assert len(list(store.done_dir.glob("*.decision.json"))) == 1
    # The re-claimed marker is cleared too — no perpetual reclaim.
    assert not (store.processing_dir / f"{job_id}.json").exists()


def test_write_decision_failure_other_than_exists_routes_to_failed(store):
    """A non-FileExistsError during persist must fail the job, not crash."""
    store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-18"})
    job = claim_next_job(store)

    class Boom(FileStore):
        def write_decision(self, job_id, decision):  # type: ignore[override]
            raise OSError("disk full")

    boom_store = Boom(root=store.root)
    result = run_one_job(boom_store, job, lambda j: _decision())
    assert result.status == "failed"
    assert "disk full" in result.error


# --- AC7: stateless between jobs (fresh context) ----------------------------


def test_run_one_job_is_stateless_between_jobs(store):
    """Processing many jobs holds no per-job state in run_one_job (AC7 proxy).

    This proves the *glue* is stateless: each call only touches the store and the
    passed-in orchestrator, nothing accumulates across calls, and the
    orchestrator sees exactly one job per call. The literal AC7 property
    (per-job latency does not grow) depends on the skill running each job in a
    fresh sub-run/cleared context, which lives in SKILL.md prose and is not
    observable from here — statelessness of this glue is the part we can assert.
    """
    seen_jobs = []

    def orchestrate(job):
        # Fresh per call: the orchestrator only ever receives the single current
        # job, never a growing history.
        seen_jobs.append(job["id"])
        return _decision(ticker=job["ticker"], trade_date=job["trade_date"])

    for i in range(10):
        store.enqueue({"ticker": f"T{i}", "trade_date": "2026-06-18"})

    done = 0
    while (job := claim_next_job(store)) is not None:
        result = run_one_job(store, job, orchestrate)
        assert result.status == "done"
        done += 1

    assert done == 10
    # Orchestrator was invoked once per job, never with batched/accumulated state.
    assert len(seen_jobs) == 10
    assert len(set(seen_jobs)) == 10


# --- AC8: loop routing by job kind ------------------------------------------


def test_route_single_job_goes_to_orchestrate():
    route = route_job({"id": "2026-06-19_AAPL", "kind": "single", "ticker": "AAPL"})
    assert route.action == "orchestrate"
    assert route.kind == "single"
    assert route.command is None


def test_route_defaults_missing_kind_to_orchestrate():
    """A pre-rebalance job with no 'kind' must still route to orchestrate."""
    route = route_job({"id": "2026-06-19_AAPL", "ticker": "AAPL"})
    assert route.action == "orchestrate"
    assert route.kind == "single"


def test_route_rebalance_apply_job_shells_python_module():
    route = route_job({"id": "b1_apply", "kind": "rebalance-apply", "batch_id": "b1"})
    assert route.action == "rebalance_apply"
    assert route.kind == "rebalance-apply"
    assert route.batch_id == "b1"
    # Dispatched as an out-of-process command so no LLM client loads in the loop.
    assert route.command == [sys.executable, "-m", "app.rebalance_apply", "b1"]
