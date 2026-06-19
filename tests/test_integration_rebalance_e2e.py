"""End-to-end rebalance integration (RB-I, AC7/AC11) with the LLM step MOCKED.

Exercises the whole app-half flow against a TEMP DB, no network, no LLM:

    POST /analyze            (api → scheduler.enqueue_rebalance_batch)
      → N `single` jobs + 1 `rebalance-apply` job
    [loop simulated]         claim/write a Buy decision per single job
    apply_batch(batch_id)    (deterministic: targets → orders → ledger txn)
      → ledger mutated, rebalance record written
    GET /portfolio           reflects the new holdings

Ratings are written directly (standing in for the interactive loop) and prices
come from an injected fetcher, so nothing here touches an LLM or the network.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.api import create_app
from app.ledger import Ledger
from app.rebalance_apply import apply_batch
from app.sqlite_store import SqliteStore

PRICES = {"AAA": 100.0, "BBB": 50.0}


def _fetch(ticker: str, _as_of: str):
    return PRICES.get(ticker.upper())


def test_analyze_to_ledger_end_to_end(tmp_path):
    db = tmp_path / "e2e.db"
    store = SqliteStore(db_path=db)
    # Seed an all-cash paper book so each Buy produces a real order.
    Ledger(db_path=db, initial_cash=100_000.0).close()

    app = create_app(db_path=db, store=store, price_fetcher=_fetch, watchlist=["AAA", "BBB"])
    client = TestClient(app)

    # 1. Analyze → enqueue the batch (no holdings yet → universe is the watchlist).
    resp = client.post("/analyze").json()
    batch_id = resp["batch_id"]
    assert resp["status"] == "queued"
    assert resp["n_universe"] == 2
    trade_date = batch_id.rsplit("_", 1)[0]

    # 2. Simulate the interactive loop: write a Buy decision for each single job.
    single_rows = store._conn.execute(
        "SELECT id, ticker FROM jobs WHERE batch_id=? AND kind='single'", (batch_id,)
    ).fetchall()
    assert {r["ticker"] for r in single_rows} == {"AAA", "BBB"}
    for row in single_rows:
        store.write_decision(
            row["id"],
            {"rating": "Buy", "ticker": row["ticker"], "trade_date": trade_date},
        )

    # 3. Deterministic apply (the rebalance-apply job, run in-process here).
    result = apply_batch(
        batch_id,
        db_path=db,
        store=store,
        price_fetcher=_fetch,
        cost_bps=0.0,
        cash_buffer=0.0,
        max_position_weight=1.0,
        min_trade_pct=0.001,
    )
    assert result.status == "applied"
    assert result.n_done == 2 and result.n_failed == 0
    assert {o.ticker for o in result.orders} == {"AAA", "BBB"}

    # 4. The API now reflects the new holdings (cash spent into positions).
    body = client.get("/portfolio").json()
    held = {h["ticker"] for h in body["holdings"]}
    assert {"AAA", "BBB"} <= held
    assert body["cash"] < 100_000.0
    assert body["total_value"] > 0

    store.close()


def test_legacy_langgraph_path_still_imports():
    """The original API-key LangGraph engine must remain importable (AC11)."""
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    assert isinstance(TradingAgentsGraph, type)
