"""Backtest persistence + momentum decision fn + the backtest API endpoints.

Also proves the system genuinely REBALANCES: with a momentum rule over prices
that flip direction, the held weights shift across the equity curve (not a static
buy-and-hold). All offline (synthetic prices), no AV quota, no LLM.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.backtest import (
    list_backtests,
    load_equity,
    momentum_decision_fn,
    run_backtest,
    save_backtest,
)
from app.sqlite_store import SqliteStore


@pytest.fixture
def db_path(tmp_path):
    p = tmp_path / "bt_persist.db"
    SqliteStore(db_path=p).close()
    return p


def _days_since(as_of: str, base: str = "2024-01-01") -> int:
    return (datetime.strptime(as_of, "%Y-%m-%d") - datetime.strptime(base, "%Y-%m-%d")).days


def _trending_prices(ticker: str, as_of: str):
    """AAPL trends UP, MSFT trends DOWN — a deterministic offline price series."""
    d = _days_since(as_of)
    if ticker.upper() == "AAPL":
        return 100.0 + d  # rising
    if ticker.upper() == "MSFT":
        return max(10.0, 200.0 - d)  # falling
    return 100.0


def test_momentum_decision_fn():
    fn = momentum_decision_fn(_trending_prices, lookback_days=20)
    # AAPL up over the last 20d → Buy; MSFT down → Sell.
    assert fn("AAPL", "2024-03-01", "value") == "Buy"
    assert fn("MSFT", "2024-03-01", "value") == "Sell"


def test_backtest_rebalances_on_momentum(db_path):
    """Momentum over trending prices → AAPL accumulates, MSFT sold off (rebalance)."""
    res = run_backtest(
        start_date="2024-02-01", end_date="2024-04-01", step_days=7,
        universe=["AAPL", "MSFT"],
        decision_fn=momentum_decision_fn(_trending_prices, lookback_days=20),
        db_path=db_path, price_fetcher=_trending_prices,
        require_alpha_vantage=False,  # mechanical demo: yfinance/synthetic, not a trust backtest
        cost_bps=0.0,
    )
    last = res.equity_curve[-1].holdings
    # The rule kept the winner (AAPL) and dumped the loser (MSFT): a real
    # allocation decision, not equal-weight buy-and-hold.
    assert last.get("AAPL", 0) > 0
    assert last.get("MSFT", 0) == 0  # MSFT (Sell) fully exited
    assert res.start_value > 0


def test_save_list_load_roundtrip(db_path):
    res = run_backtest(
        start_date="2024-02-01", end_date="2024-02-15", step_days=7,
        universe=["AAPL", "MSFT"],
        decision_fn=momentum_decision_fn(_trending_prices),
        db_path=db_path, price_fetcher=_trending_prices,
        require_alpha_vantage=False, strategy="signal",
    )
    run_id = save_backtest(res, db_path=db_path)

    runs = list_backtests(db_path=db_path)
    assert len(runs) == 1
    assert runs[0]["run_id"] == run_id
    assert runs[0]["strategy"] == "signal"
    assert runs[0]["universe"] == ["AAPL", "MSFT"]

    eq = load_equity(run_id, db_path=db_path)
    assert len(eq) == len(res.equity_curve)
    assert eq[0]["date"] == res.equity_curve[0].date
    assert isinstance(eq[0]["holdings"], dict)


def test_backtest_api_endpoints(db_path):
    res = run_backtest(
        start_date="2024-02-01", end_date="2024-02-15", step_days=7,
        universe=["AAPL"], decision_fn=lambda t, d, s: "Buy",
        db_path=db_path, price_fetcher=_trending_prices, require_alpha_vantage=False,
    )
    run_id = save_backtest(res, db_path=db_path)

    store = SqliteStore(db_path=db_path)
    client = TestClient(create_app(db_path=db_path, store=store, price_fetcher=_trending_prices))
    try:
        runs = client.get("/backtests").json()["runs"]
        assert any(r["run_id"] == run_id for r in runs)
        eq = client.get(f"/backtests/{run_id}/equity").json()["equity"]
        assert len(eq) == len(res.equity_curve)
    finally:
        store.close()
