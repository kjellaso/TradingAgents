"""Tests for the no-LLM JSON API (app/api.py) — AC3 + AC9.

All tests run against a TEMP SQLite DB (never ~/.tradingagents/tradingagents.db)
and inject a deterministic offline price fetcher, so nothing hits the network or
an LLM. AC3: POST /analyze is idempotent and the API imports zero LLM clients.
AC9: the read endpoints return correct shapes/values and /performance matches an
independent computation.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.sqlite_store import SqliteStore, connect

PRICES = {"AAPL": 200.0, "MSFT": 400.0, "NVDA": 100.0}


def _fetch(ticker: str, as_of: str):  # deterministic, offline
    return PRICES.get(ticker.upper())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "api_test.db"


@pytest.fixture
def store(db_path):
    s = SqliteStore(db_path=db_path)  # creates the schema
    yield s
    s.close()


def _seed_portfolio(db_path) -> None:
    """Seed positions, cash, and trades (deterministic, no order-sign assumptions).

    Two trades are inserted with a date well before the 3-day performance window
    so the trade-ledger reconstruction path produces a constant realized path:
      AAPL buy 10 @ 150  → cashflow −1500
      MSFT buy 5  @ 400  → cashflow −2000
    starting_cash = 50000 − (−1500 + −2000) = 53500
    After both trades: cash = 53500 − 1500 − 2000 = 50000 ✓
    Prices constant (AAPL 200, MSFT 400) → position_value 4000 every day.
    """
    conn = connect(db_path)
    # Trades dated well before any test window date; ISO datetime prefix = trade_date.
    trade_ts = "2020-01-01T00:00:00+00:00"
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO ledger_meta (id, cash, updated_at) VALUES (1, 50000, ?) "
            "ON CONFLICT(id) DO UPDATE SET cash=excluded.cash",
            (_now(),),
        )
        conn.execute("INSERT INTO positions (ticker, qty, cost_basis) VALUES ('AAPL', 10, 1500)")
        conn.execute("INSERT INTO positions (ticker, qty, cost_basis) VALUES ('MSFT', 5, 1800)")
        # AAPL: buy 10 @ price=150, cost=0
        conn.execute(
            "INSERT INTO trades (ts, ticker, side, qty, price, cost) "
            "VALUES (?, 'AAPL', 'buy', 10, 150, 0)",
            (trade_ts,),
        )
        # MSFT: buy 5 @ price=400, cost=0
        conn.execute(
            "INSERT INTO trades (ts, ticker, side, qty, price, cost) "
            "VALUES (?, 'MSFT', 'buy', 5, 400, 0)",
            (trade_ts,),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


@pytest.fixture
def client(db_path, store):
    _seed_portfolio(db_path)
    app = create_app(db_path=db_path, store=store, price_fetcher=_fetch, watchlist=["NVDA"])
    return TestClient(app)


# --- AC9: read endpoints ---------------------------------------------------


def test_portfolio_shapes_and_values(client):
    r = client.get("/portfolio")
    assert r.status_code == 200
    body = r.json()
    assert body["paper"] is True
    assert body["cash"] == 50000
    by_ticker = {h["ticker"]: h for h in body["holdings"]}
    # AAPL 10 * 200 = 2000 ; MSFT 5 * 400 = 2000 ; total = 2000+2000+50000
    assert by_ticker["AAPL"]["value"] == pytest.approx(2000)
    assert by_ticker["MSFT"]["value"] == pytest.approx(2000)
    assert body["total_value"] == pytest.approx(54000)
    assert by_ticker["AAPL"]["weight"] == pytest.approx(2000 / 54000)
    # AAPL cost_basis 1500 → unrealized pnl 2000-1500 = 500
    assert by_ticker["AAPL"]["unrealized_pnl"] == pytest.approx(500)
    # no rebalance run yet → target_weight is null
    assert by_ticker["AAPL"]["target_weight"] is None


def test_trades_endpoint(client):
    r = client.get("/trades")
    assert r.status_code == 200
    trades = r.json()["trades"]
    # _seed_portfolio inserts two trades: AAPL buy and MSFT buy (newest-first).
    assert len(trades) == 2
    tickers = {t["ticker"] for t in trades}
    assert tickers == {"AAPL", "MSFT"}
    assert all(t["side"] == "buy" for t in trades)


def test_queue_counts(client, store):
    store.enqueue({"kind": "single", "ticker": "TSLA", "trade_date": "2026-06-19"})
    r = client.get("/queue")
    assert r.status_code == 200
    q = r.json()["queue"]
    # queue_counts mirrors FileStore's directory names (inbox≙pending, etc.).
    assert q["inbox"] >= 1
    for key in ("inbox", "processing", "done", "failed"):
        assert key in q


def test_performance_series_matches_independent_calc(client):
    r = client.get("/performance?days=3")
    assert r.status_code == 200
    body = r.json()
    series = body["value_series"]
    assert len(series) == 3
    # Constant prices → every day's total equals current holdings value + cash.
    for point in series:
        assert point["position_value"] == pytest.approx(4000)  # 2000 + 2000
        assert point["cash"] == pytest.approx(50000)
        assert point["total"] == pytest.approx(54000)
    # Flat portfolio → portfolio returns all ~0.
    assert all(abs(x) < 1e-9 for x in body["portfolio_returns"])
    assert body["benchmark_ticker"]


# --- AC3: POST /analyze idempotency ---------------------------------------


def _rebalance_apply_jobs(db_path, trade_date):
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id FROM jobs WHERE kind='rebalance-apply' AND trade_date=?",
            (trade_date,),
        ).fetchall()
        return [r["id"] for r in rows]
    finally:
        conn.close()


def test_analyze_enqueues_batch(client, db_path):
    r = client.post("/analyze")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "queued"
    # universe = holdings {AAPL, MSFT} ∪ watchlist {NVDA} = 3
    assert body["n_universe"] == 3
    batch_id = body["batch_id"]
    trade_date = batch_id.rsplit("_", 1)[0]
    # exactly one rebalance-apply job for the date
    assert len(_rebalance_apply_jobs(db_path, trade_date)) == 1
    # and the N single jobs tagged with the batch
    conn = connect(db_path)
    try:
        n_single = conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE kind='single' AND batch_id=?", (batch_id,)
        ).fetchone()["c"]
    finally:
        conn.close()
    assert n_single == 3


def test_analyze_is_idempotent_same_day(client, db_path):
    first = client.post("/analyze").json()
    second = client.post("/analyze").json()
    assert first["batch_id"] == second["batch_id"]
    trade_date = first["batch_id"].rsplit("_", 1)[0]
    # A second click must NOT create a second batch / duplicate apply job.
    assert len(_rebalance_apply_jobs(db_path, trade_date)) == 1


def test_analyze_concurrent_requests_single_batch(client, db_path):
    """AC12: N concurrent Analyze clicks (shared store across threads) → one batch.

    Exercises the threaded interleaving the production model actually hits: the
    store's write lock must serialize the batch-row seed (no transaction-nesting
    crash) and the open-batch short-circuit must collapse them to one batch with
    exactly one open rebalance-apply job.
    """
    import concurrent.futures as cf

    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        responses = [f.result() for f in [ex.submit(client.post, "/analyze") for _ in range(8)]]

    assert all(r.status_code == 200 for r in responses)
    batch_ids = {r.json()["batch_id"] for r in responses}
    assert len(batch_ids) == 1
    trade_date = next(iter(batch_ids)).rsplit("_", 1)[0]
    assert len(_rebalance_apply_jobs(db_path, trade_date)) == 1


def test_latest_targets_live_rebalance_shadows_newer_backtest_row(tmp_path):
    """A live rebalance always wins over a newer backtest row in _latest_targets.

    Regression: _latest_targets used to ORDER BY created_at DESC over ALL rows,
    so a backtest row written after the live rebalance would shadow the live
    targets. The fix queries live rows first and only falls back to backtest rows
    when no live rebalance exists.
    """
    import json

    from app.api import _latest_targets

    db = tmp_path / "targets_ordering.db"
    SqliteStore(db_path=db).close()

    conn = connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Older live rebalance row (reason='analyze-button', AAPL target = 0.5).
        conn.execute(
            "INSERT INTO rebalances "
            "(batch_id, trade_date, status, n_universe, n_done, n_failed, n_orders, "
            "reason, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "live-batch-001", "2026-06-17", "applied",
                1, 1, 0, 1,
                "analyze-button",
                json.dumps({"targets": {"AAPL": 0.5}}),
                "2026-06-17T10:00:00+00:00",  # older
            ),
        )
        # Newer backtest row (reason='backtest', AAPL target = 0.99).
        conn.execute(
            "INSERT INTO rebalances "
            "(batch_id, trade_date, status, n_universe, n_done, n_failed, n_orders, "
            "reason, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "backtest-abc123", "2026-06-18", "applied",
                1, 1, 0, 0,
                "backtest",
                json.dumps({"targets": {"AAPL": 0.99}}),
                "2026-06-18T10:00:00+00:00",  # newer — must NOT shadow live
            ),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    # Live row must win despite being older.
    targets = _latest_targets(db)
    assert targets == pytest.approx({"AAPL": 0.5}), (
        "_latest_targets must return the live rebalance targets (0.5), "
        "not the newer backtest targets (0.99)"
    )

    # Delete the live row → must fall back to the backtest row.
    conn = connect(db)
    try:
        conn.execute("DELETE FROM rebalances WHERE batch_id='live-batch-001'")
        conn.commit()
    finally:
        conn.close()

    fallback = _latest_targets(db)
    assert fallback == pytest.approx({"AAPL": 0.99}), (
        "With no live rebalance row, _latest_targets must fall back to the backtest row"
    )


def test_env_overrides_db_and_watchlist(tmp_path, monkeypatch):
    """create_app() with no args picks up TRADINGAGENTS_DB / TRADINGAGENTS_WATCHLIST."""
    env_db = tmp_path / "env.db"
    SqliteStore(db_path=env_db).close()  # create schema
    monkeypatch.setenv("TRADINGAGENTS_DB", str(env_db))
    monkeypatch.setenv("TRADINGAGENTS_WATCHLIST", "NVDA, TSLA")

    app = create_app(price_fetcher=_fetch)  # db_path/watchlist resolved from env
    client = TestClient(app)

    body = client.post("/analyze").json()
    assert body["n_universe"] == 2  # NVDA + TSLA from the env watchlist
    conn = connect(env_db)
    try:
        tickers = {
            r["ticker"]
            for r in conn.execute("SELECT ticker FROM jobs WHERE kind='single'")
        }
    finally:
        conn.close()
    assert tickers == {"NVDA", "TSLA"}  # jobs landed in the env-specified DB


# --- AC3: no-LLM guarantee -------------------------------------------------


def test_api_import_triggers_no_llm_client():
    """Importing app.api must not pull in any LLM client (subprocess delta)."""
    code = (
        "import sys; before=set(sys.modules);"
        "import app.api;"
        "new=set(sys.modules)-before;"
        "bad=[m for m in new if m.split('.')[0] in "
        "{'anthropic','openai','langchain_anthropic','langchain_openai'} "
        "or m.startswith('tradingagents.llm_clients')];"
        "print('BAD:'+','.join(sorted(bad)) if bad else 'OK')"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip().endswith("OK"), out.stdout + out.stderr
