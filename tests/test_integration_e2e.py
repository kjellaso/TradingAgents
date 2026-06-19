"""End-to-end integration test for the file-store pipeline (AC8/AC9, Phase 5).

Chains the whole app half with the LLM/subagent step MOCKED:

    scheduler.enqueue  ->  loop_support.claim_next_job  ->  loop_support.run_one_job
    (mock orchestrate builds a validated PortfolioDecision record)
    ->  store.write_decision  ->  OutcomeTracker.resolve_due (returns patched offline)

Asserts the job flows inbox -> processing -> done -> outcomes with ZERO real LLM
calls and zero network access. The only mocked seams are the two intended
boundaries: the LLM debate (the ``orchestrate`` callable) and the price/return
fetch (``fetch_returns`` / ``resolve_benchmark``), both of which are injected or
patched rather than invoked for real.
"""

import json
from datetime import date

from app.loop_support import claim_next_job, run_one_job, startup_reclaim
from app.orchestrate_support import build_decision_record
from app.outcomes import OutcomeTracker
from app.scheduler import enqueue_ticker
from app.store import FileStore
from tradingagents.agents.schemas import PortfolioDecision, PortfolioRating


def _mock_orchestrate(job):
    """Stand in for the LLM trade-orchestrate sub-run.

    Builds a *validated* PortfolioDecision (the same schema the live manager
    subagent must produce) and returns the structured record run_one_job feeds
    to store.write_decision. No LLM, no network.
    """
    decision = PortfolioDecision(
        rating=PortfolioRating.OVERWEIGHT,
        executive_summary="Accumulate on strength; 4% position; stop below prior low.",
        investment_thesis="Analyst debate favored the bull case on margin expansion.",
        price_target=250.0,
        time_horizon="3-6 months",
    )
    return build_decision_record(
        ticker=job["ticker"],
        trade_date=job["trade_date"],
        decision=decision,
        analyst_reports={"market": "uptrend", "fundamentals": "strong"},
        investment_plan="bull plan",
        trader_plan="enter half now",
    )


def test_pipeline_enqueue_to_outcome(tmp_path, monkeypatch):
    store = FileStore(root=tmp_path / "queue")

    # 1. Scheduler (no-LLM) enqueues a job into inbox/.
    job_id = enqueue_ticker("NVDA", "2026-06-01", store=store)
    assert job_id == "2026-06-01_NVDA"
    assert (store.inbox_dir / f"{job_id}.json").exists()

    # 2. Loop claims the job atomically: inbox/ -> processing/.
    claimed = claim_next_job(store)
    assert claimed is not None and claimed["id"] == job_id
    assert (store.processing_dir / f"{job_id}.json").exists()
    assert not (store.inbox_dir / f"{job_id}.json").exists()

    # 3. Loop runs the (mocked) orchestrate step and writes the decision.
    result = run_one_job(store, claimed, _mock_orchestrate)
    assert result.status == "done"
    assert (store.done_dir / f"{job_id}.decision.json").exists()
    assert (store.done_dir / f"{job_id}.md").exists()
    assert not (store.processing_dir / f"{job_id}.json").exists()

    # 4. Outcome tracker resolves the realized return (price fetch patched offline).
    monkeypatch.setattr("app.outcomes.resolve_benchmark", lambda ticker, config: "SPY")
    monkeypatch.setattr(
        "app.outcomes.fetch_returns",
        lambda ticker, trade_date, holding_days, benchmark: (0.085, 0.031, holding_days),
    )
    tracker = OutcomeTracker(store=store, config={}, holding_days=5)
    resolved = tracker.resolve_due(today=date(2026, 6, 30))

    assert resolved == [job_id]
    outcome_path = store.outcomes_dir / f"{job_id}.json"
    assert outcome_path.exists()

    outcome = json.loads(outcome_path.read_text())
    assert outcome["job_id"] == job_id
    assert outcome["raw_return"] == 0.085
    assert outcome["alpha_return"] == 0.031
    assert outcome["benchmark"] == "SPY"


def test_pipeline_crash_recovery_exactly_once(tmp_path, monkeypatch):
    """Kill after claim -> reclaim on restart -> reprocess writes exactly one decision."""
    store = FileStore(root=tmp_path / "queue")
    job_id = enqueue_ticker("AAPL", "2026-06-01", store=store)

    # Claim, then "crash": job is left stranded in processing/.
    claim_next_job(store)
    assert (store.processing_dir / f"{job_id}.json").exists()

    # Restart: reclaim stale, re-claim, process.
    assert startup_reclaim(store) == [job_id]
    reclaimed = claim_next_job(store)
    assert run_one_job(store, reclaimed, _mock_orchestrate).status == "done"

    # Exactly one decision artifact despite the crash + reprocess.
    assert len(list(store.done_dir.glob("*.decision.json"))) == 1


def test_pipeline_orchestrate_failure_routes_to_failed(tmp_path):
    """An exception in the LLM step fails the job without crashing the loop."""
    store = FileStore(root=tmp_path / "queue")
    job_id = enqueue_ticker("MSFT", "2026-06-01", store=store)
    claimed = claim_next_job(store)

    def boom(job):
        raise RuntimeError("subagent timed out")

    result = run_one_job(store, claimed, boom)

    assert result.status == "failed"
    assert "subagent timed out" in (result.error or "")
    failed = json.loads((store.failed_dir / f"{job_id}.json").read_text())
    assert "subagent timed out" in failed["error"]
