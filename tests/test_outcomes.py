"""Unit tests for the no-LLM outcome tracker (:mod:`app.outcomes`).

AC9: given a matured decision with mocked price history, the persisted
``raw_return``/``alpha_return`` match the shared return helper computation for
the same inputs, and the outcomes path imports no LLM client.
"""

from __future__ import annotations

import json
import sys
from datetime import date

import pandas as pd
import pytest

from app.outcomes import OutcomeTracker
from app.store import FileStore
from tradingagents.dataflows.returns import fetch_returns, resolve_benchmark


@pytest.fixture()
def store(tmp_path):
    return FileStore(root=tmp_path / "queue")


def _hist(closes):
    """Build a minimal yfinance-style history frame from a list of closes."""
    return pd.DataFrame({"Close": closes})


@pytest.fixture()
def mock_prices(monkeypatch):
    """Patch yfinance.Ticker.history with deterministic per-symbol closes.

    The stock rises 10% over the window; the benchmark (SPY) rises 4%, so the
    expected alpha is +6 percentage points.
    """
    series = {
        # 6 days so actual_days (min(holding_days=5, len-1)) lands on index 5.
        "AAPL": [100.0, 101.0, 102.0, 105.0, 108.0, 110.0],
        "SPY": [400.0, 401.0, 402.0, 405.0, 410.0, 416.0],
    }

    class _FakeTicker:
        def __init__(self, symbol):
            self._symbol = symbol

        def history(self, *args, **kwargs):
            return _hist(series[self._symbol])

    monkeypatch.setattr("tradingagents.dataflows.returns.yf.Ticker", _FakeTicker)
    return series


def _write_done_decision(store, ticker, trade_date):
    """Create a done decision the way Store.write_decision would (job + decision)."""
    job_id = store.enqueue({"ticker": ticker, "trade_date": trade_date})
    store.claim()
    store.write_decision(job_id, {"rating": "BUY", "executive_summary": "x"})
    return job_id


def test_resolved_returns_match_shared_helper(store, mock_prices):
    """AC9: persisted raw/alpha match fetch_returns for the same inputs."""
    job_id = _write_done_decision(store, "AAPL", "2026-01-01")

    tracker = OutcomeTracker(store=store, holding_days=5)
    resolved = tracker.resolve_due(today=date(2026, 6, 18))

    assert resolved == [job_id]

    record = json.loads((store.outcomes_dir / f"{job_id}.json").read_text())

    # Recompute via the shared helper the legacy memory path also uses.
    benchmark = resolve_benchmark("AAPL", tracker.config)
    raw, alpha, days = fetch_returns(
        "AAPL", "2026-01-01", holding_days=5, benchmark=benchmark,
    )

    assert record["raw_return"] == raw
    assert record["alpha_return"] == alpha
    assert record["holding_days"] == days
    assert record["benchmark"] == benchmark == "SPY"
    # Sanity: stock +10%, bench +4% => alpha +6pp.
    assert record["raw_return"] == pytest.approx(0.10)
    assert record["alpha_return"] == pytest.approx(0.06)
    assert record["resolved_at"]  # filled in by the store


def test_immature_decision_is_skipped(store, mock_prices):
    """A decision younger than holding_days is not resolved yet."""
    _write_done_decision(store, "AAPL", "2026-06-17")

    tracker = OutcomeTracker(store=store, holding_days=5)
    resolved = tracker.resolve_due(today=date(2026, 6, 18))

    assert resolved == []
    assert not list(store.outcomes_dir.glob("*.json"))


def test_already_resolved_decision_is_not_reprocessed(store, mock_prices):
    """An existing outcome file makes the job skip on the next pass."""
    job_id = _write_done_decision(store, "AAPL", "2026-01-01")
    tracker = OutcomeTracker(store=store, holding_days=5)

    assert tracker.resolve_due(today=date(2026, 6, 18)) == [job_id]
    # Second pass: nothing new to resolve.
    assert tracker.resolve_due(today=date(2026, 6, 18)) == []


def test_unavailable_price_data_is_retried(store, monkeypatch):
    """When price history is too short, the job is left for a later pass."""
    _write_done_decision(store, "AAPL", "2026-01-01")

    class _EmptyTicker:
        def __init__(self, symbol):
            pass

        def history(self, *args, **kwargs):
            return _hist([100.0])  # < 2 rows => unresolved

    monkeypatch.setattr("tradingagents.dataflows.returns.yf.Ticker", _EmptyTicker)

    tracker = OutcomeTracker(store=store, holding_days=5)
    assert tracker.resolve_due(today=date(2026, 6, 18)) == []
    assert not list(store.outcomes_dir.glob("*.json"))


def test_outcomes_path_imports_no_llm_client():
    """The outcomes module must not pull in any LLM client transitively.

    Run in a clean subprocess so the assertion is independent of whatever
    other tests have already imported into this interpreter.
    """
    import subprocess

    code = (
        "import sys, app.outcomes\n"
        "assert 'tradingagents.graph.trading_graph' not in sys.modules, "
        "'trading_graph leaked into outcomes path'\n"
        "assert 'tradingagents.llm_clients' not in sys.modules, "
        "'llm_clients leaked into outcomes path'\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
