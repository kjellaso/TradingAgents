"""Strategy selection: the pure module + its plumbing through the API/batch."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.sqlite_store import SqliteStore, connect
from app.strategy import (
    DEFAULT_STRATEGY,
    STRATEGIES,
    normalize_strategy,
    strategy_brief,
)


def test_normalize_strategy():
    assert normalize_strategy("value") == "value"
    assert normalize_strategy("FAST") == "fast"  # case-insensitive
    assert normalize_strategy("  signal ") == "signal"
    assert normalize_strategy("nonsense") == DEFAULT_STRATEGY  # unknown → default
    assert normalize_strategy(None) == DEFAULT_STRATEGY
    assert normalize_strategy("") == DEFAULT_STRATEGY


def test_strategy_brief_distinct_and_safe():
    briefs = {s: strategy_brief(s) for s in STRATEGIES}
    assert len({*briefs.values()}) == len(STRATEGIES)  # each strategy differs
    assert "VALUE" in briefs["value"].upper()
    assert "SIGNAL" in briefs["signal"].upper()
    # 'fast' must honestly disclaim intraday given the daily engine.
    assert "DAILY" in briefs["fast"].upper()
    assert strategy_brief("garbage") == briefs[DEFAULT_STRATEGY]  # unknown → default brief


def _fetch(ticker, _as_of):
    return {"AAPL": 200.0, "MSFT": 400.0, "NVDA": 100.0}.get(ticker.upper())


@pytest.fixture
def ctx(tmp_path):
    db = tmp_path / "strat.db"
    store = SqliteStore(db_path=db)
    app = create_app(db_path=db, store=store, price_fetcher=_fetch, watchlist=["AAPL", "MSFT"])
    yield TestClient(app), db
    store.close()


def test_strategy_column_migrated_onto_old_db(tmp_path):
    """A pre-strategy batches table is migrated (strategy + defer_count added)."""
    import sqlite3

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    # Old schema: batches without strategy/defer_count.
    conn.executescript(
        "CREATE TABLE batches (batch_id TEXT PRIMARY KEY, trade_date TEXT NOT NULL, "
        "status TEXT, created_at TEXT);"
    )
    conn.commit()
    conn.close()

    store = SqliteStore(db_path=db)  # _create_schema → _migrate must add columns
    try:
        cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(batches)")}
    finally:
        store.close()
    assert "strategy" in cols
    assert "defer_count" in cols


def test_strategies_endpoint(ctx):
    client, _ = ctx
    body = client.get("/strategies").json()
    assert body["strategies"] == list(STRATEGIES)
    assert body["default"] == DEFAULT_STRATEGY


def test_analyze_records_chosen_strategy(ctx):
    client, db = ctx
    body = client.post("/analyze?strategy=signal").json()
    assert body["strategy"] == "signal"
    batch_id = body["batch_id"]
    conn = connect(db)
    try:
        row = conn.execute(
            "SELECT strategy FROM batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row["strategy"] == "signal"  # persisted on the batch for the agents to read


def test_analyze_defaults_strategy_when_omitted(ctx):
    client, _ = ctx
    body = client.post("/analyze").json()
    assert body["strategy"] == DEFAULT_STRATEGY


def test_strategy_brief_for_job(tmp_path):
    """A job in a rebalance batch gets that batch's strategy brief; ad-hoc → none."""
    from app.orchestrate_support import strategy_brief_for_job

    db = tmp_path / "job.db"
    store = SqliteStore(db_path=db)
    # Ad-hoc single job (no batch_id) → no strategy bias.
    assert strategy_brief_for_job({"ticker": "AAPL"}, db_path=db) == ""
    # Job belonging to a batch with strategy=signal → the signal brief.
    store._write(
        lambda c: c.execute(
            "INSERT INTO batches (batch_id, trade_date, status, strategy, defer_count, created_at) "
            "VALUES ('B', '2026-06-19', 'open', 'signal', 0, 't')"
        )
    )
    store.close()
    brief = strategy_brief_for_job({"ticker": "AAPL", "batch_id": "B"}, db_path=db)
    assert "SIGNAL" in brief.upper()
