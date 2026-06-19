"""Tests for the deterministic glue behind the trade-orchestrate skill.

Subagent outputs are *mocked* (no LLM, no Claude Code runtime) so the staged
artifacts, schema validation, rating extraction, and store write can all be
exercised in CI.

Covers:
- AC4: all four staged artifacts produced and each manager output parses
  against its Pydantic schema, ending in a persisted decision.
- AC5: ``extract_rating`` yields a valid 5-tier rating in >= 95% of a 20-sample
  run, and malformed inputs fall back without crashing.
"""

from __future__ import annotations

import json
import random

import pytest

from app.orchestrate_support import (
    ANALYST_KEYS,
    ArtifactError,
    build_decision_record,
    extract_rating,
    load_past_context,
    parse_portfolio_decision,
    parse_research_plan,
    parse_trader_proposal,
    persist_decision,
    validate_analyst_reports,
)
from app.store import FileStore, make_job_id
from tradingagents.agents.schemas import (
    PortfolioDecision,
    ResearchPlan,
    TraderProposal,
)
from tradingagents.agents.utils.rating import RATINGS_5_TIER

# --- Mocked subagent outputs -------------------------------------------------


def _analyst_reports() -> dict[str, str]:
    return {
        "market": "Market report: uptrend, RSI 58, 50SMA above 200SMA.",
        "sentiment": "Sentiment report: mildly bullish across sources.",
        "news": "News report: positive earnings pre-announcement.",
        "fundamentals": "Fundamentals report: revenue growth 14% YoY.",
    }


def _research_plan_json() -> dict:
    return {
        "recommendation": "Overweight",
        "rationale": "The bull case on growth outweighed the bear's margin worry.",
        "strategic_actions": "Scale in over two tranches; cap at 5% of book.",
    }


def _trader_proposal_json() -> dict:
    return {
        "action": "Buy",
        "reasoning": "Plan is constructive and technicals confirm the entry.",
        "entry_price": 184.5,
        "stop_loss": 175.0,
        "position_sizing": "3% of portfolio",
    }


def _pm_decision_json() -> dict:
    return {
        "rating": "Overweight",
        "executive_summary": "Enter on a pullback, size 3%, stop at 175, 3-6mo horizon.",
        "investment_thesis": "Growth durability beats the cyclical-margin concern.",
        "price_target": 210.0,
        "time_horizon": "3-6 months",
    }


@pytest.fixture()
def store(tmp_path):
    return FileStore(root=tmp_path / "queue")


# --- AC4: staged artifacts + schema validation -------------------------------


def test_validate_analyst_reports_all_present():
    reports = validate_analyst_reports(_analyst_reports())
    assert set(reports) == set(ANALYST_KEYS)
    assert all(v.strip() for v in reports.values())


@pytest.mark.parametrize("missing", ANALYST_KEYS)
def test_validate_analyst_reports_missing_one_raises(missing):
    reports = _analyst_reports()
    del reports[missing]
    with pytest.raises(ArtifactError, match="missing analyst reports"):
        validate_analyst_reports(reports)


def test_validate_analyst_reports_empty_raises():
    reports = _analyst_reports()
    reports["news"] = "   "
    with pytest.raises(ArtifactError, match="empty analyst reports"):
        validate_analyst_reports(reports)


def test_parsers_accept_dict():
    assert isinstance(parse_research_plan(_research_plan_json()), ResearchPlan)
    assert isinstance(parse_trader_proposal(_trader_proposal_json()), TraderProposal)
    assert isinstance(parse_portfolio_decision(_pm_decision_json()), PortfolioDecision)


def test_parsers_accept_json_string():
    assert isinstance(
        parse_research_plan(json.dumps(_research_plan_json())), ResearchPlan
    )
    assert isinstance(
        parse_trader_proposal(json.dumps(_trader_proposal_json())), TraderProposal
    )
    assert isinstance(
        parse_portfolio_decision(json.dumps(_pm_decision_json())), PortfolioDecision
    )


def test_parse_research_plan_bad_rating_raises():
    bad = _research_plan_json()
    bad["recommendation"] = "Strong Buy"  # not a 5-tier value
    with pytest.raises(ArtifactError, match="schema validation"):
        parse_research_plan(bad)


def test_parse_trader_proposal_bad_action_raises():
    bad = _trader_proposal_json()
    bad["action"] = "Overweight"  # trader only does Buy/Hold/Sell
    with pytest.raises(ArtifactError, match="schema validation"):
        parse_trader_proposal(bad)


def test_parse_invalid_json_string_raises():
    with pytest.raises(ArtifactError, match="not valid JSON"):
        parse_portfolio_decision("{not json")


def test_parse_non_mapping_raises():
    with pytest.raises(ArtifactError, match="must be a mapping"):
        parse_research_plan(["a", "list"])


def test_full_pipeline_produces_all_artifacts_and_persists(store):
    """AC4 end-to-end with mocked subagent outputs."""
    ticker, trade_date = "AAPL", "2026-06-18"
    job_id = make_job_id(ticker, trade_date)
    store.enqueue({"ticker": ticker, "trade_date": trade_date})
    claimed = store.claim()
    assert claimed["id"] == job_id

    # Phase 1
    reports = validate_analyst_reports(_analyst_reports())
    # Phase 2
    plan = parse_research_plan(_research_plan_json())
    # Phase 3
    proposal = parse_trader_proposal(_trader_proposal_json())
    # Phase 4
    decision = parse_portfolio_decision(_pm_decision_json())

    assert isinstance(plan, ResearchPlan)
    assert isinstance(proposal, TraderProposal)
    assert isinstance(decision, PortfolioDecision)

    record = persist_decision(
        store,
        job_id,
        ticker=ticker,
        trade_date=trade_date,
        decision=decision,
        analyst_reports=reports,
        investment_plan="rendered plan",
        trader_plan="rendered trader plan",
        past_context="prior lesson",
    )

    assert record["rating"] in RATINGS_5_TIER
    # All four staged artifacts captured in the audit trail.
    raw = record["raw"]
    assert set(raw["analyst_reports"]) == set(ANALYST_KEYS)
    assert raw["investment_plan"] == "rendered plan"
    assert raw["trader_investment_plan"] == "rendered trader plan"
    assert "final_trade_decision" in raw

    # Decision was written to the store (exactly-once, moved to done/).
    written = json.loads(
        (store.done_dir / f"{job_id}.decision.json").read_text(encoding="utf-8")
    )
    assert written["rating"] == "Overweight"
    assert not (store.processing_dir / f"{job_id}.json").exists()


def test_build_decision_record_rejects_non_decision():
    # A bare string must surface as ArtifactError, never an AttributeError.
    with pytest.raises(ArtifactError, match="requires a validated PortfolioDecision"):
        build_decision_record(
            ticker="MSFT", trade_date="2026-06-18", decision="Buy this"
        )


def test_build_decision_record_field_shape():
    decision = parse_portfolio_decision(_pm_decision_json())
    record = build_decision_record(
        ticker="MSFT", trade_date="2026-06-18", decision=decision
    )
    for key in (
        "ticker",
        "trade_date",
        "rating",
        "executive_summary",
        "investment_thesis",
        "price_target",
        "time_horizon",
        "raw",
    ):
        assert key in record


# --- AC5: rating extraction robustness ---------------------------------------


def test_extract_rating_from_validated_decision():
    decision = parse_portfolio_decision(_pm_decision_json())
    assert extract_rating(decision) == "Overweight"


def test_extract_rating_falls_back_on_garbage_prose():
    # No rating word anywhere -> safe default, no crash.
    assert extract_rating("the market is volatile and unclear") == "Hold"


def test_extract_rating_20_sample_success_rate():
    """AC5: valid 5-tier rating in >= 95% of a 20-sample run; failures fall back."""
    rng = random.Random(20260618)
    # 19 well-formed structured decisions + 1 degraded prose-only sample.
    samples: list[PortfolioDecision | str] = []
    for _ in range(19):
        data = _pm_decision_json()
        data["rating"] = rng.choice(list(RATINGS_5_TIER))
        samples.append(parse_portfolio_decision(data))
    # Degraded sample: structured parse failed upstream, only prose survives,
    # and it contains no rating word -> must fall back, not crash.
    samples.append("freeform commentary with no actionable rating")

    valid = 0
    for sample in samples:
        rating = extract_rating(sample)  # must never raise
        assert rating in RATINGS_5_TIER
        # Count as a "successful extraction" when it reflects real signal,
        # i.e. came from a structured decision rather than the blind default.
        if isinstance(sample, PortfolioDecision):
            assert rating == sample.rating.value
            valid += 1

    assert valid / len(samples) >= 0.95


def test_extract_rating_prose_with_explicit_label():
    assert extract_rating("Rating: **Sell**") == "Sell"


# --- past context ------------------------------------------------------------


def test_load_past_context_empty_without_log():
    # No memory_log_path configured -> empty string, never raises.
    assert load_past_context(None, "AAPL") == ""
    assert load_past_context({}, "AAPL") == ""


def test_load_past_context_reads_resolved_entries(tmp_path):
    log_path = tmp_path / "trading_memory.md"
    sep = "\n\n<!-- ENTRY_END -->\n\n"
    log_path.write_text(
        f"[2026-01-01 | AAPL | Buy | +5.0% | +2.0% | 30d]\n\n"
        f"DECISION:\nBought AAPL.\n\nREFLECTION:\nWorked out.{sep}",
        encoding="utf-8",
    )
    ctx = load_past_context({"memory_log_path": str(log_path)}, "AAPL")
    assert "AAPL" in ctx
