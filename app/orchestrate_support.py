"""Deterministic glue for the ``trade-orchestrate`` Claude Code skill.

The orchestration skill (``.claude/skills/trade-orchestrate/SKILL.md``) drives
the 12 persona subagents through the same four-phase debate that
``tradingagents/graph/setup.py`` runs under LangGraph. The *LLM* steps live in
the skill prose; everything that must stay deterministic — loading past
context, validating manager/trader outputs against the Pydantic schemas,
extracting the 5-tier rating, and writing the structured decision to the shared
store — lives here so it is importable and unit-testable with mocked subagent
outputs.

The skill calls these helpers at the phase boundaries:

- start of run: :func:`load_past_context`
- end of phase 2: :func:`parse_research_plan`
- end of phase 3: :func:`parse_trader_proposal`
- end of phase 4: :func:`parse_portfolio_decision` then :func:`persist_decision`

Each parser accepts either a ``dict`` (subagent returned JSON / structured
output) or a JSON string, validates it against the corresponding schema from
:mod:`tradingagents.agents.schemas`, and raises :class:`ArtifactError` on
malformed input so the loop can mark the job ``failed`` rather than crash.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from tradingagents.agents.schemas import (
    PortfolioDecision,
    ResearchPlan,
    TraderProposal,
    render_pm_decision,
)
from tradingagents.agents.utils.memory import TradingMemoryLog
from tradingagents.agents.utils.rating import RATINGS_5_TIER, parse_rating

__all__ = [
    "ArtifactError",
    "ANALYST_KEYS",
    "load_past_context",
    "validate_analyst_reports",
    "parse_research_plan",
    "parse_trader_proposal",
    "parse_portfolio_decision",
    "extract_rating",
    "build_decision_record",
    "persist_decision",
]

# The four phase-1 analyst reports the skill must collect before the debate.
ANALYST_KEYS: tuple[str, ...] = ("market", "sentiment", "news", "fundamentals")


class ArtifactError(ValueError):
    """A subagent artifact was missing or failed schema validation.

    Raised by the parsers so the loop driver can route the job to
    ``store.fail(...)`` instead of letting an unhandled exception kill the
    forever-session.
    """


def _coerce_mapping(artifact: Any, *, label: str) -> dict[str, Any]:
    """Return ``artifact`` as a dict, parsing a JSON string if needed.

    Subagents may hand back either native structured output (a dict) or a JSON
    string; both are accepted. Anything else, or invalid JSON, is an
    :class:`ArtifactError`.
    """
    if isinstance(artifact, str):
        try:
            artifact = json.loads(artifact)
        except json.JSONDecodeError as exc:
            raise ArtifactError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(artifact, dict):
        raise ArtifactError(
            f"{label} must be a mapping or JSON object, got {type(artifact).__name__}"
        )
    return artifact


def load_past_context(
    config: dict[str, Any] | None,
    ticker: str,
    *,
    n_same: int = 5,
    n_cross: int = 3,
) -> str:
    """Return the realized-return memory context to inject at the run start.

    Thin wrapper over :meth:`TradingMemoryLog.get_past_context` so the skill has
    a single import. Returns an empty string when no log is configured or no
    resolved entries exist — the skill then proceeds on current analysis alone.

    The ``n_same=5`` / ``n_cross=3`` defaults intentionally mirror
    :meth:`TradingMemoryLog.get_past_context`; keep them in sync if that source
    changes.
    """
    log = TradingMemoryLog(config)
    return log.get_past_context(ticker, n_same=n_same, n_cross=n_cross)


def validate_analyst_reports(reports: dict[str, Any]) -> dict[str, str]:
    """Verify all four phase-1 analyst reports are present and non-empty.

    Returns the reports as ``{key: text}`` with whitespace stripped. Raises
    :class:`ArtifactError` if any of the four expected analysts is missing or
    produced empty text — this guards AC4's "all four staged artifacts
    produced" requirement.
    """
    missing = [k for k in ANALYST_KEYS if k not in reports]
    if missing:
        raise ArtifactError(f"missing analyst reports: {', '.join(missing)}")

    cleaned: dict[str, str] = {}
    empty: list[str] = []
    for key in ANALYST_KEYS:
        text = reports[key]
        if not isinstance(text, str) or not text.strip():
            empty.append(key)
        else:
            cleaned[key] = text.strip()
    if empty:
        raise ArtifactError(f"empty analyst reports: {', '.join(empty)}")
    return cleaned


def parse_research_plan(artifact: Any) -> ResearchPlan:
    """Validate the research-manager output against :class:`ResearchPlan`."""
    data = _coerce_mapping(artifact, label="research plan")
    try:
        return ResearchPlan.model_validate(data)
    except ValidationError as exc:
        raise ArtifactError(f"research plan failed schema validation: {exc}") from exc


def parse_trader_proposal(artifact: Any) -> TraderProposal:
    """Validate the trader output against :class:`TraderProposal`."""
    data = _coerce_mapping(artifact, label="trader proposal")
    try:
        return TraderProposal.model_validate(data)
    except ValidationError as exc:
        raise ArtifactError(
            f"trader proposal failed schema validation: {exc}"
        ) from exc


def parse_portfolio_decision(artifact: Any) -> PortfolioDecision:
    """Validate the portfolio-manager output against :class:`PortfolioDecision`."""
    data = _coerce_mapping(artifact, label="portfolio decision")
    try:
        return PortfolioDecision.model_validate(data)
    except ValidationError as exc:
        raise ArtifactError(
            f"portfolio decision failed schema validation: {exc}"
        ) from exc


def extract_rating(decision: PortfolioDecision | str, default: str = "Hold") -> str:
    """Return a valid 5-tier rating for a portfolio-manager decision.

    When the decision is a validated :class:`PortfolioDecision` the rating is
    already a :class:`~tradingagents.agents.schemas.PortfolioRating` enum, so we
    use it directly. When only prose is available (a degraded path where
    structured parsing failed upstream) we fall back to the heuristic
    :func:`parse_rating`. Either way the result is guaranteed to be one of
    ``RATINGS_5_TIER``; an unrecognised value collapses to ``default``. This is
    the deterministic guarantee behind AC5: a valid rating or a safe fallback,
    never a crash.
    """
    if isinstance(decision, PortfolioDecision):
        return decision.rating.value

    rating = parse_rating(decision, default=default)
    if rating not in RATINGS_5_TIER:
        return default
    return rating


def build_decision_record(
    *,
    ticker: str,
    trade_date: str,
    decision: PortfolioDecision,
    analyst_reports: dict[str, str] | None = None,
    investment_plan: str | None = None,
    trader_plan: str | None = None,
    past_context: str | None = None,
) -> dict[str, Any]:
    """Assemble the structured decision dict passed to ``store.write_decision``.

    Mirrors the field shape :meth:`app.store.FileStore.write_decision` expects
    (``rating``, ``executive_summary``, ``investment_thesis``, ``price_target``,
    ``time_horizon``) and stashes the full staged-artifact audit trail under
    ``raw`` so a run can be reconstructed (plan risk R3). ``raw["final_trade_decision"]``
    is the canonical rendered prose for any downstream memory logging.

    Only a validated :class:`PortfolioDecision` is ever persisted: a degraded
    prose-only rating never reaches the store. Guarding the type here keeps the
    never-crash contract (R2) — a stray string surfaces as :class:`ArtifactError`
    rather than an ``AttributeError`` deep in the persist path.
    """
    if not isinstance(decision, PortfolioDecision):
        raise ArtifactError(
            "build_decision_record requires a validated PortfolioDecision, "
            f"got {type(decision).__name__}"
        )

    raw: dict[str, Any] = {
        "final_trade_decision": render_pm_decision(decision),
        "portfolio_decision": decision.model_dump(mode="json"),
    }
    if analyst_reports is not None:
        raw["analyst_reports"] = analyst_reports
    if investment_plan is not None:
        raw["investment_plan"] = investment_plan
    if trader_plan is not None:
        raw["trader_investment_plan"] = trader_plan
    if past_context:
        raw["past_context"] = past_context

    return {
        "ticker": ticker,
        "trade_date": trade_date,
        "rating": extract_rating(decision),
        "executive_summary": decision.executive_summary,
        "investment_thesis": decision.investment_thesis,
        "price_target": decision.price_target,
        "time_horizon": decision.time_horizon,
        "raw": raw,
    }


def persist_decision(
    store: Any,
    job_id: str,
    *,
    ticker: str,
    trade_date: str,
    decision: PortfolioDecision,
    analyst_reports: dict[str, str] | None = None,
    investment_plan: str | None = None,
    trader_plan: str | None = None,
    past_context: str | None = None,
) -> dict[str, Any]:
    """Build the decision record and write it through ``store.write_decision``.

    Returns the record that was written so callers (and tests) can assert on
    it. ``store`` is any :class:`app.store.Store`; the write is exactly-once and
    moves the job from ``processing/`` to ``done/``.
    """
    record = build_decision_record(
        ticker=ticker,
        trade_date=trade_date,
        decision=decision,
        analyst_reports=analyst_reports,
        investment_plan=investment_plan,
        trader_plan=trader_plan,
        past_context=past_context,
    )
    store.write_decision(job_id, record)
    return record


def strategy_brief_for_job(job: dict[str, Any], *, db_path: Any = None) -> str:
    """Return the strategy directive to prepend to the persona prompts for ``job``.

    If the job belongs to a rebalance batch, read that batch's selected strategy
    (value/signal/fast) and return its brief so the analysts/researchers debate
    under that bias. An ad-hoc single job (no ``batch_id``) returns ``""`` — no
    bias. Deterministic + unit-testable; the skill prepends the result to each
    persona prompt.
    """
    from app.strategy import strategy_brief

    batch_id = (job or {}).get("batch_id")
    if not batch_id:
        return ""

    from app.sqlite_store import connect

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT strategy FROM batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
    finally:
        conn.close()
    strategy = row["strategy"] if row is not None else None
    return strategy_brief(strategy)
