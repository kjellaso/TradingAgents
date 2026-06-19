"""Pure-Python, no-LLM realized-outcome tracker.

Resolves the *numeric* outcome of past trade decisions: for each decision in
the store's ``done/`` directory that is at least ``holding_days`` old, fetch
the raw return and the alpha return versus a benchmark index and persist them
via :meth:`app.store.Store.write_outcome`.

This is the no-LLM counterpart to the interactive reflection path. The LLM
reflection step (``tradingagents.graph.reflection``) is intentionally **out**
of scope here — outcomes written by this module are purely numeric.

The return/benchmark math is shared with the legacy LangGraph path via
:mod:`tradingagents.dataflows.returns`, which is LLM-free, so importing this
module never pulls in an LLM client.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any

from app.sqlite_store import SqliteStore
from app.store import Store
from tradingagents.dataflows.returns import fetch_returns, resolve_benchmark
from tradingagents.default_config import DEFAULT_CONFIG

logger = logging.getLogger(__name__)

__all__ = ["OutcomeTracker"]

# Default minimum age, in calendar days, before a decision is resolved.
DEFAULT_HOLDING_DAYS = 5


class OutcomeTracker:
    """Resolve realized returns for matured, decided jobs in the store.

    The tracker is stateless beyond the store and config it holds: each
    :meth:`resolve_due` pass re-reads the store's undecided-outcome set afresh
    (via the backend-agnostic :class:`~app.store.Store` API) and skips decisions
    that already have an outcome or whose price data is not yet available.
    """

    def __init__(
        self,
        store: Store | None = None,
        config: dict[str, Any] | None = None,
        holding_days: int = DEFAULT_HOLDING_DAYS,
    ) -> None:
        self.store = store if store is not None else SqliteStore()
        self.config = config if config is not None else DEFAULT_CONFIG
        self.holding_days = holding_days

    def resolve_due(self, today: date | None = None) -> list[str]:
        """Resolve every matured, unresolved decision; return resolved job ids.

        A decision is *matured* when its trade date is at least
        ``holding_days`` calendar days before ``today`` (defaults to the
        current UTC date). Decisions that already have an outcome file, or
        whose price data is not yet available (too recent, delisted, network
        error), are skipped — the latter are retried on the next pass.
        """
        if today is None:
            today = datetime.now(timezone.utc).date()

        resolved: list[str] = []
        for job_id, decision in self._iter_undecided_outcomes():
            ticker = decision.get("ticker")
            trade_date = decision.get("trade_date")
            if not ticker or not trade_date:
                continue
            if not self._is_matured(trade_date, today):
                continue

            outcome = self._compute_outcome(ticker, trade_date)
            if outcome is None:
                continue  # price not available yet — retry next pass

            self.store.write_outcome(job_id, outcome)
            resolved.append(job_id)
        return resolved

    def _compute_outcome(self, ticker: str, trade_date: str) -> dict[str, Any] | None:
        """Compute the numeric outcome for one decision, or None if unresolved.

        Mirrors the legacy reflection path: resolve the benchmark, then fetch
        raw + alpha returns over the holding window. Returns the outcome dict
        to persist, or ``None`` when price data is not yet available.
        """
        benchmark = resolve_benchmark(ticker, self.config)
        raw, alpha, actual_days = fetch_returns(
            ticker, trade_date, holding_days=self.holding_days, benchmark=benchmark,
        )
        if raw is None:
            return None
        return {
            "ticker": ticker,
            "trade_date": trade_date,
            "holding_days": actual_days,
            "raw_return": raw,
            "alpha_return": alpha,
            "benchmark": benchmark,
        }

    def _is_matured(self, trade_date: str, today: date) -> bool:
        """True when ``trade_date`` is at least ``holding_days`` before today."""
        try:
            traded = datetime.strptime(trade_date, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return False
        return (today - traded).days >= self.holding_days

    def _iter_undecided_outcomes(self):
        """Yield ``(job_id, decision)`` for decided jobs without an outcome yet.

        Delegates to the store's :meth:`~app.store.Store.iter_undecided_outcomes`
        so it is backend-agnostic: ``rebalance-apply`` decisions (no ticker
        return to resolve) are excluded by the store, and jobs that already have
        an outcome are skipped so each is resolved exactly once.
        """
        yield from self.store.iter_undecided_outcomes()
