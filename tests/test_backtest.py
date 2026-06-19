"""Backtest harness: AV-gating, equity curve, and the per-step as-of clamp.

All offline: a stub decision_fn (no agents/LLM) and a fixed price_fetcher (no
network/AV calls), against a temp DB. Verifies the harness refuses non-PIT
vendors, builds an equity curve, sets the no-lookahead clamp per step, and
always restores the live config.
"""

from __future__ import annotations

import pytest

from app.backtest import BacktestVendorError, run_backtest, save_backtest
from app.sqlite_store import SqliteStore
from tradingagents.dataflows.config import get_config, set_config

AV_CFG = {
    "data_vendors": {
        "core_stock_apis": "alpha_vantage",
        "technical_indicators": "alpha_vantage",
        "fundamental_data": "alpha_vantage",
        "news_data": "alpha_vantage",
    }
}
PRICES = {"AAPL": 200.0, "MSFT": 400.0}


def _fetch(ticker, _as_of):
    return PRICES.get(ticker.upper())


@pytest.fixture
def db_path(tmp_path):
    p = tmp_path / "bt.db"
    SqliteStore(db_path=p).close()  # schema
    return p


def test_refuses_non_alpha_vantage(db_path):
    set_config({"data_vendors": {"core_stock_apis": "yfinance"}})
    try:
        with pytest.raises(BacktestVendorError):
            run_backtest(
                start_date="2024-01-01", end_date="2024-01-05",
                universe=["AAPL"], decision_fn=lambda t, d, s: "Buy",
                db_path=db_path, price_fetcher=_fetch,
            )
    finally:
        set_config({})


def test_runs_on_fresh_db_without_pre_created_store(tmp_path):
    """run_backtest must create the schema itself on a brand-new DB (CLI path)."""
    set_config(dict(AV_CFG))
    try:
        res = run_backtest(
            start_date="2024-01-01", end_date="2024-01-03",
            universe=["AAPL"], decision_fn=lambda t, d, s: "Buy",
            db_path=tmp_path / "never_created.db",  # no SqliteStore pre-creation
            price_fetcher=_fetch,
        )
    finally:
        set_config({})
    assert res.equity_curve  # ran without "no such table: ledger_meta"


def test_tool_vendors_override_rejected(db_path):
    """A tool_vendors override routing a gated method to yfinance must be barred."""
    set_config({**AV_CFG, "tool_vendors": {"get_fundamentals": "yfinance"}})
    try:
        with pytest.raises(BacktestVendorError):
            run_backtest(
                start_date="2024-01-01", end_date="2024-01-03",
                universe=["AAPL"], decision_fn=lambda t, d, s: "Buy",
                db_path=db_path, price_fetcher=_fetch,
            )
    finally:
        set_config({"tool_vendors": {}})  # reset so it doesn't leak to other tests


def test_runs_and_builds_equity_curve(db_path):
    set_config(dict(AV_CFG))
    try:
        res = run_backtest(
            start_date="2024-01-01", end_date="2024-01-07", step_days=2,
            universe=["AAPL", "MSFT"], decision_fn=lambda t, d, s: "Buy",
            db_path=db_path, price_fetcher=_fetch, strategy="value", cost_bps=0.0,
        )
    finally:
        set_config({})
    # 2024-01-01,03,05,07 → 4 steps.
    assert [p.date for p in res.equity_curve] == ["2024-01-01", "2024-01-03", "2024-01-05", "2024-01-07"]
    # Bought into AAPL+MSFT on step 1; total value stays ~100k at constant prices.
    assert res.start_value == pytest.approx(100_000.0)
    assert res.end_value == pytest.approx(100_000.0, rel=1e-6)
    assert set(res.equity_curve[-1].holdings) == {"AAPL", "MSFT"}
    # Live config must be restored — no leaked backtest_as_of.
    assert not get_config().get("backtest_as_of")


def test_clamp_active_per_step(db_path):
    seen_as_of = []

    def spy_decision(ticker, as_of, strategy):
        # During the decision the global clamp must equal this step's date.
        assert get_config().get("backtest_as_of") == as_of
        seen_as_of.append(as_of)
        return "Buy"

    set_config(dict(AV_CFG))
    try:
        run_backtest(
            start_date="2024-03-01", end_date="2024-03-05", step_days=2,
            universe=["AAPL"], decision_fn=spy_decision, db_path=db_path,
            price_fetcher=_fetch,
        )
    finally:
        set_config({})
    # One ticker → one decision per step, at 2024-03-01 / 03 / 05.
    assert seen_as_of == ["2024-03-01", "2024-03-03", "2024-03-05"]
    assert not get_config().get("backtest_as_of")


# ---------------------------------------------------------------------------
# Task 4 — Fix 2: save_backtest writes rebalances row; _latest_targets reads it
# ---------------------------------------------------------------------------


# Prices for the Fix-2 tests: two tickers with a slight momentum shift so
# momentum_decision_fn produces at least one Buy and the portfolio rebalances.
_PRICES_FIX2: dict[str, float] = {"AAPL": 200.0, "MSFT": 400.0}
# Earlier price (used by momentum lookback): identical → momentum = 0 → Hold.
# We just need the run to complete; targets are set even on Hold.


def _fetch_fix2(ticker: str, _as_of: str) -> float | None:
    return _PRICES_FIX2.get(ticker.upper())


def test_final_targets_populated_on_backtest_result(tmp_path):
    """run_backtest sets final_targets on the BacktestResult after the run loop."""
    db = tmp_path / "bt_fix2.db"
    SqliteStore(db_path=db).close()
    res = run_backtest(
        start_date="2024-01-01",
        end_date="2024-01-05",
        universe=["AAPL", "MSFT"],
        decision_fn=lambda t, d, s: "Buy",
        db_path=db,
        price_fetcher=_fetch_fix2,
        require_alpha_vantage=False,
    )
    assert isinstance(res.final_targets, dict)
    assert len(res.final_targets) > 0
    # All tickers in final_targets should be from the universe.
    for ticker in res.final_targets:
        assert ticker in {"AAPL", "MSFT"}
    # Weights must be non-negative and sum to ≤ 1.
    total_weight = sum(res.final_targets.values())
    assert total_weight <= 1.0 + 1e-9


def test_save_backtest_writes_rebalances_row(tmp_path):
    """save_backtest persists a rebalances row when final_targets is non-empty."""
    from app.sqlite_store import connect

    db = tmp_path / "bt_fix2b.db"
    SqliteStore(db_path=db).close()
    res = run_backtest(
        start_date="2024-01-01",
        end_date="2024-01-03",
        universe=["AAPL", "MSFT"],
        decision_fn=lambda t, d, s: "Buy",
        db_path=db,
        price_fetcher=_fetch_fix2,
        require_alpha_vantage=False,
    )
    run_id = save_backtest(res, db_path=db)

    conn = connect(db)
    try:
        row = conn.execute(
            "SELECT batch_id, status, reason, detail FROM rebalances WHERE batch_id=?",
            (f"backtest-{run_id}",),
        ).fetchone()
    finally:
        conn.close()

    assert row is not None, "save_backtest must write a rebalances row when final_targets is set"
    assert row["status"] == "applied"
    assert row["reason"] == "backtest"
    import json
    detail = json.loads(row["detail"])
    assert "targets" in detail
    assert detail["targets"] == res.final_targets


def test_latest_targets_reads_backtest_rebalances_row(tmp_path):
    """_latest_targets returns the final_targets dict written by save_backtest."""
    from app.api import _latest_targets

    db = tmp_path / "bt_fix2c.db"
    SqliteStore(db_path=db).close()
    res = run_backtest(
        start_date="2024-01-01",
        end_date="2024-01-03",
        universe=["AAPL", "MSFT"],
        decision_fn=lambda t, d, s: "Buy",
        db_path=db,
        price_fetcher=_fetch_fix2,
        require_alpha_vantage=False,
    )
    save_backtest(res, db_path=db)

    targets = _latest_targets(db)
    assert isinstance(targets, dict)
    assert len(targets) > 0
    assert targets == {k: pytest.approx(v) for k, v in res.final_targets.items()}


def test_portfolio_endpoint_shows_target_weight_after_backtest_save(tmp_path):
    """GET /portfolio shows non-null target_weight for a held ticker after save_backtest."""
    from fastapi.testclient import TestClient

    from app.api import create_app
    from app.sqlite_store import connect

    db = tmp_path / "bt_fix2d.db"
    SqliteStore(db_path=db).close()

    # Run and save a backtest so the rebalances row exists.
    res = run_backtest(
        start_date="2024-01-01",
        end_date="2024-01-03",
        universe=["AAPL", "MSFT"],
        decision_fn=lambda t, d, s: "Buy",
        db_path=db,
        price_fetcher=_fetch_fix2,
        require_alpha_vantage=False,
    )
    save_backtest(res, db_path=db)

    # Seed a position in AAPL so it shows up in /portfolio holdings.
    ts = "2020-01-01T00:00:00+00:00"
    conn = connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO ledger_meta (id, cash, updated_at) VALUES (1, 50000, ?) "
            "ON CONFLICT(id) DO UPDATE SET cash=excluded.cash",
            (ts,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO positions (ticker, qty, cost_basis) VALUES ('AAPL', 5, 900)"
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    app = create_app(db_path=db, price_fetcher=_fetch_fix2)
    client = TestClient(app)

    r = client.get("/portfolio")
    assert r.status_code == 200
    body = r.json()
    by_ticker = {h["ticker"]: h for h in body["holdings"]}
    assert "AAPL" in by_ticker, "AAPL must appear in holdings"
    # After save_backtest the target_weight must be populated (not null).
    assert by_ticker["AAPL"]["target_weight"] is not None, (
        "target_weight must be non-null after save_backtest wrote a rebalances row"
    )
    assert by_ticker["AAPL"]["target_weight"] == pytest.approx(
        res.final_targets.get("AAPL", 0.0)
    )
