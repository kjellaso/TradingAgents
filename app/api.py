"""Read-mostly JSON API over the TradingAgents SQLite store + paper ledger.

This is the backend the TanStack Start (Solid) dashboard talks to. It is part of
the **no-LLM** half of the system: it only reads the store/ledger and, on
``POST /analyze``, *enqueues* a rebalance batch (writes job rows). It MUST NEVER
invoke an LLM or call the agents headlessly — the analysis runs exclusively in
the interactive ``claude`` ``trade-loop`` session that picks the queued jobs up.
Wiring this process to the Agent SDK / ``claude -p`` would route the work onto
the paid programmatic billing pool and break the ToS-clean cost model (plan R1).

Endpoints
---------
- ``GET  /portfolio``    — holdings (current vs target weight), cash, total, P&L.
- ``GET  /trades``       — recent paper trades.
- ``GET  /performance``  — portfolio value series + return vs benchmark (alpha).
- ``GET  /queue``        — queue depth (pending/in_progress/done/failed).
- ``POST /analyze``      — enqueue a rebalance batch; returns ``batch_id``.
                           Idempotent per trade_date (one open rebalance/day).

The app is constructed lazily (``app.api.app`` via ``__getattr__``) so merely
importing this module opens no database — matching ``app.ui.dashboard``.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware

from app.ledger import Ledger
from app.scheduler import enqueue_rebalance_batch
from app.sqlite_store import DEFAULT_DB_PATH, SqliteStore, connect
from app.strategy import STRATEGIES, normalize_strategy

__all__ = ["create_app"]

# A price fetcher takes (ticker, as_of_date) -> close price or None.
PriceFetcher = Callable[[str, str], "float | None"]


def _default_price_fetcher() -> PriceFetcher:
    """Lazily resolve the no-LLM yfinance-backed fetcher (kept off import path)."""
    from app.triggers import default_price_fetcher

    return default_price_fetcher


def _recent_dates(days: int) -> list[str]:
    """Return ``days`` ISO dates ending today (UTC), oldest first.

    Calendar days are fine: the performance aggregation tolerates ``None`` from
    the price fetcher on non-trading days, so weekends/holidays simply carry
    the prior valuation forward in the caller's interpretation.
    """
    today = datetime.now(timezone.utc).date()
    return [(today - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]


def _latest_targets(db_path: Any) -> dict[str, float]:
    """Read the most recent rebalance's per-ticker target weights (or {}).

    Lets ``GET /portfolio`` show current-vs-target without recomputing anything;
    purely a read of the audit record written by ``rebalance_apply``.

    A *live* rebalance always wins: backtest rows (``reason='backtest'``, written
    by ``save_backtest``) are only used as a fallback when no live rebalance
    exists. This way a backtest run never shadows live targets in a shared DB,
    while a backtest-seeded DB (no live rebalance) still surfaces a Target.
    """
    # Prefer the latest live (non-backtest) rebalance; only fall back to a
    # backtest row when no live rebalance has ever run on this DB.
    _live = (
        "SELECT detail FROM rebalances "
        "WHERE detail IS NOT NULL AND (reason IS NULL OR reason != 'backtest') "
        "ORDER BY created_at DESC, batch_id DESC LIMIT 1"
    )
    _any = (
        "SELECT detail FROM rebalances WHERE detail IS NOT NULL "
        "ORDER BY created_at DESC, batch_id DESC LIMIT 1"
    )
    conn = connect(db_path)
    try:
        row = conn.execute(_live).fetchone() or conn.execute(_any).fetchone()
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()
    if row is None or not row["detail"]:
        return {}
    try:
        detail = json.loads(row["detail"])
    except (TypeError, ValueError):
        return {}
    targets = detail.get("targets") or {}
    return {str(k): float(v) for k, v in targets.items()}


def create_app(
    *,
    db_path: Any = None,
    store: SqliteStore | None = None,
    price_fetcher: PriceFetcher | None = None,
    watchlist: list[str] | None = None,
    cors_origins: list[str] | None = None,
) -> FastAPI:
    """Build the JSON API.

    Parameters
    ----------
    db_path: SQLite DB path (defaults to the production DB). ``store``/ledgers
        all open the same file so reads and the enqueue path are consistent.
    store: inject a :class:`SqliteStore` (tests pass a temp-DB one).
    price_fetcher: inject for offline tests; defaults to the lazy yfinance fetcher.
    watchlist: extra tickers always considered for a rebalance (∪ current holdings).
    cors_origins: allowed browser origins for the Solid dev server.
    """
    # Env fallbacks so the real `uvicorn app.api:app` entrypoint is configurable
    # without code: TRADINGAGENTS_DB picks the SQLite file, TRADINGAGENTS_WATCHLIST
    # is a comma-separated ticker list unioned into every rebalance.
    if db_path is None:
        db_path = os.environ.get("TRADINGAGENTS_DB") or None
    if watchlist is None:
        env_wl = os.environ.get("TRADINGAGENTS_WATCHLIST", "")
        watchlist = [t for t in env_wl.split(",") if t.strip()] or None

    _store = store if store is not None else SqliteStore(db_path=db_path)
    _db_path = db_path if db_path is not None else getattr(_store, "db_path", DEFAULT_DB_PATH)
    _watchlist = [str(t).strip().upper() for t in (watchlist or []) if str(t).strip()]
    _default_strategy = normalize_strategy(os.environ.get("TRADINGAGENTS_STRATEGY"))
    _fetch = price_fetcher  # may be None → resolved lazily per request

    app = FastAPI(
        title="TradingAgents Portfolio API",
        description="Read-only portfolio/queue views + an enqueue-only Analyze trigger (no LLM).",
        version="1.0.0",
    )
    # Browser dashboard runs on a different origin in dev; allow it. "*" is fine
    # for a local single-user paper tool; tighten via cors_origins in deployment.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins or ["*"],
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    def _resolve_fetcher() -> PriceFetcher:
        return _fetch if _fetch is not None else _default_price_fetcher()

    @app.get("/portfolio", summary="Current holdings, weights, cash and P&L")
    def portfolio() -> dict[str, Any]:
        ledger = Ledger(db_path=_db_path)
        try:
            mtm = ledger.mark_to_market(price_fetcher=_resolve_fetcher())
        finally:
            ledger.close()
        targets = _latest_targets(_db_path)
        holdings = [
            {
                "ticker": h.ticker,
                "qty": h.qty,
                "cost_basis": h.cost_basis,
                "price": h.price,
                "value": h.value,
                "weight": h.weight,
                "target_weight": targets.get(h.ticker),
                "unrealized_pnl": h.unrealized_pnl,
            }
            for h in mtm.holdings
        ]
        return {
            "paper": True,  # never real orders — surfaced for the UI label
            "holdings": holdings,
            "cash": mtm.cash,
            "cash_weight": mtm.cash_weight,
            "total_value": mtm.total_value,
        }

    @app.get("/trades", summary="Recent paper trades")
    def trades(limit: int = Query(100, ge=1, le=1000)) -> dict[str, Any]:
        ledger = Ledger(db_path=_db_path)
        try:
            rows = ledger.list_trades()
        finally:
            ledger.close()
        # Newest first, capped.
        rows = sorted(rows, key=lambda r: (r.get("ts") or "", r.get("id") or 0), reverse=True)
        return {"trades": rows[:limit]}

    @app.get("/performance", summary="Portfolio value series + alpha vs benchmark")
    def performance(days: int = Query(30, ge=2, le=365)) -> dict[str, Any]:
        from app.performance import compute_performance

        ledger = Ledger(db_path=_db_path)
        try:
            snap = ledger.snapshot()
            trades = ledger.list_trades()
        finally:
            ledger.close()
        holdings = {t: qty for t, (qty, _cost) in snap.positions.items()}
        representative = next(iter(holdings), "SPY")
        # Reconstruct the *realized* value path from the trade ledger (pass
        # `trades`) rather than projecting today's holdings back over history —
        # the latter fabricates a past the portfolio never held.
        result = compute_performance(
            _recent_dates(days),
            holdings,
            snap.cash,
            _resolve_fetcher(),
            benchmark_config={"benchmark_ticker": "SPY"},
            representative_ticker=representative,
            trades=trades,
        )
        return {
            "value_series": [
                {"date": p.date, "position_value": p.position_value, "cash": p.cash, "total": p.total}
                for p in result.value_series
            ],
            "portfolio_returns": result.portfolio_returns,
            "benchmark_returns": result.benchmark_returns,
            "alpha": result.alpha,
            "benchmark_ticker": result.benchmark_ticker,
        }

    @app.get("/queue", summary="Queue depth by status")
    def queue() -> dict[str, Any]:
        return {"queue": _store.queue_counts()}

    @app.get("/strategies", summary="Selectable strategies + the current default")
    def strategies() -> dict[str, Any]:
        return {"strategies": list(STRATEGIES), "default": _default_strategy}

    @app.get("/backtests", summary="Saved backtest run summaries (newest first)")
    def backtests() -> dict[str, Any]:
        from app.backtest import list_backtests

        return {"runs": list_backtests(db_path=_db_path)}

    @app.get("/backtests/{run_id}/equity", summary="Equity curve for one backtest run")
    def backtest_equity(run_id: str) -> dict[str, Any]:
        from app.backtest import load_equity

        return {"run_id": run_id, "equity": load_equity(run_id, db_path=_db_path)}

    @app.post("/analyze", summary="Enqueue a rebalance batch (no LLM)")
    def analyze(strategy: str = Query(None, description="value | signal | fast")) -> dict[str, Any]:
        # Universe = current holdings ∪ configured watchlist. The actual analysis
        # is done later by the interactive loop; here we only write job rows.
        chosen = normalize_strategy(strategy) if strategy else _default_strategy
        ledger = Ledger(db_path=_db_path)
        try:
            held = list(ledger.snapshot().positions.keys())
        finally:
            ledger.close()
        universe = sorted({*held, *_watchlist})
        batch_id = enqueue_rebalance_batch(
            universe, store=_store, reason="analyze-button", strategy=chosen
        )
        return {
            "status": "queued",
            "batch_id": batch_id,
            "n_universe": len(universe),
            "strategy": chosen,
        }

    return app


# Lazy module-level ``app`` so `uvicorn app.api:app` works without opening the DB
# at import time (mirrors app.ui.dashboard). Tests call create_app() directly.
def __getattr__(name: str) -> Any:
    if name == "app":
        return create_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
