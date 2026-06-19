"""Consumer-level tests against SqliteStore (AC14).

The unit suites for scheduler/triggers/outcomes/dashboard already run against
FileStore. This file re-exercises each consumer through a ``SqliteStore`` to
prove the RB-B migration removed all residual ``*_dir``/glob/filename-parsing
coupling: if any consumer still reached into FileStore-private internals it would
raise ``AttributeError`` here (the "migration mirage" failure mode). These pass
purely through the :class:`~app.store.Store` read/query API.
"""

from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.outcomes import OutcomeTracker
from app.scheduler import run_schedule
from app.sqlite_store import SqliteStore
from app.triggers import TriggerConfig, evaluate_ticker, run_triggers
from app.ui.dashboard import create_app


@pytest.fixture()
def store(tmp_path):
    s = SqliteStore(db_path=tmp_path / "store.db")
    yield s
    s.close()


def _decide(store, ticker, trade_date, **decision):
    job_id = store.enqueue({"ticker": ticker, "trade_date": trade_date})
    store.claim()
    store.write_decision(job_id, {"rating": "Hold", **decision})
    return job_id


# -- scheduler -------------------------------------------------------------


def test_scheduler_due_and_idempotent_on_sqlite(store):
    cfg = {"cadence_days": 1, "watchlist": ["NVDA", {"ticker": "AAPL", "priority": 3}]}
    today = date(2026, 6, 18)

    first = run_schedule(cfg, now=today, store=store)
    assert sorted(first) == ["2026-06-18_AAPL", "2026-06-18_NVDA"]

    # Second run same day: jobs already pending -> nothing new.
    assert run_schedule(cfg, now=today, store=store) == []


def test_scheduler_respects_cadence_on_sqlite(store):
    _decide(store, "NVDA", "2026-06-17")
    cfg = {"watchlist": [{"ticker": "NVDA", "cadence_days": 7}]}

    assert run_schedule(cfg, now=date(2026, 6, 18), store=store) == []
    assert run_schedule(cfg, now=date(2026, 6, 25), store=store) == ["2026-06-25_NVDA"]


# -- triggers --------------------------------------------------------------


def test_triggers_stale_fires_on_sqlite(store):
    hit = evaluate_ticker("NVDA", store, now=date(2026, 6, 18))
    assert hit.fired
    assert "stale" in hit.reason


def test_triggers_price_move_on_sqlite(store):
    _decide(store, "NVDA", "2026-06-16", price=100.0)
    cfg = TriggerConfig(max_age_days=999, move_pct=10.0)

    hit = evaluate_ticker(
        "NVDA", store, cfg, now=date(2026, 6, 18), price_fetcher=lambda t, d: 120.0
    )
    assert hit.fired
    assert "price move" in hit.reason


def test_triggers_skip_when_open_job_on_sqlite(store):
    cfg = TriggerConfig(move_pct=None)
    store.enqueue({"ticker": "NVDA", "trade_date": "2026-06-18"})

    hits = run_triggers(["NVDA"], store, cfg, now=date(2026, 6, 18))
    assert hits[0].fired
    assert hits[0].job_id is None  # not re-enqueued
    assert store.queue_counts()["inbox"] == 1


# -- outcomes --------------------------------------------------------------


@pytest.fixture()
def mock_prices(monkeypatch):
    series = {
        "AAPL": [100.0, 101.0, 102.0, 105.0, 108.0, 110.0],
        "SPY": [400.0, 401.0, 402.0, 405.0, 410.0, 416.0],
    }

    class _FakeTicker:
        def __init__(self, symbol):
            self._symbol = symbol

        def history(self, *args, **kwargs):
            return pd.DataFrame({"Close": series[self._symbol]})

    monkeypatch.setattr("tradingagents.dataflows.returns.yf.Ticker", _FakeTicker)
    return series


def test_outcomes_resolve_on_sqlite(store, mock_prices):
    job_id = _decide(store, "AAPL", "2026-01-01", executive_summary="x")

    tracker = OutcomeTracker(store=store, holding_days=5)
    resolved = tracker.resolve_due(today=date(2026, 6, 18))

    assert resolved == [job_id]
    outcomes = store.list_outcomes()
    assert len(outcomes) == 1
    assert outcomes[0]["raw_return"] == pytest.approx(0.10)
    assert outcomes[0]["alpha_return"] == pytest.approx(0.06)


def test_outcomes_skips_rebalance_apply_on_sqlite(store, mock_prices):
    # A rebalance-apply decision must never be picked up for return resolution.
    rb = store.enqueue(
        {"kind": "rebalance-apply", "trade_date": "2026-01-01", "batch_id": "b1"}
    )
    store.claim()
    store.write_decision(rb, {"executive_summary": "applied"})

    tracker = OutcomeTracker(store=store, holding_days=5)
    assert tracker.resolve_due(today=date(2026, 6, 18)) == []
    assert store.list_outcomes() == []


# -- dashboard reads -------------------------------------------------------


def test_dashboard_reads_decisions_and_queue_on_sqlite(store):
    job_id = _decide(
        store,
        "AAPL",
        "2026-06-01",
        executive_summary="Strong upside.",
        price_target=220.0,
    )
    store.write_outcome(job_id, {"raw_return": 0.08, "alpha_return": 0.03, "benchmark": "SPY"})

    client = TestClient(create_app(store=store), follow_redirects=True)

    decisions = client.get("/done/")
    assert decisions.status_code == 200
    assert job_id in decisions.text
    assert "AAPL" in decisions.text

    detail = client.get(f"/done/{job_id}")
    assert detail.status_code == 200
    assert "Strong upside." in detail.text

    outcomes = client.get("/outcomes/")
    assert outcomes.status_code == 200
    assert "8.00%" in outcomes.text

    queue = client.get("/queue/")
    assert queue.status_code == 200
    assert "done" in queue.text


def test_dashboard_decision_detail_404_on_sqlite(store):
    client = TestClient(create_app(store=store), follow_redirects=True)
    assert client.get("/done/2026-06-01_MISSING").status_code == 404


def test_raw_round_trips_through_sqlite(store):
    """The decision ``raw`` blob must survive a JSON round-trip via SQLite."""
    job_id = store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-01"})
    store.claim()
    store.write_decision(job_id, {"rating": "Buy", "raw": {"nested": {"a": [1, 2, 3]}}})

    rec = store.get_decision(job_id)
    assert rec["raw"]["nested"]["a"] == [1, 2, 3]
    # And it is genuinely stored as text, not a Python repr.
    stored = store._conn.execute(
        "SELECT raw FROM decisions WHERE job_id=?", (job_id,)
    ).fetchone()["raw"]
    assert json.loads(stored)["nested"]["a"] == [1, 2, 3]
