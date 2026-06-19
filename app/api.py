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
- ``GET  /universe``     — the persisted theme/exchange/cap selection + the
                           full lists of selectable themes and exchanges.
- ``PUT  /universe``     — validate + persist a theme/exchange/cap selection.
- ``GET  /screen/{id}``  — committed screen universe + audit rows + derived status.
- ``POST /analyze``      — enqueue a batch; returns ``batch_id``. With a theme
                           selection it enqueues ONE ``screen`` job (discovery
                           runs later in the loop); with no themes it falls back
                           to the held∪watchlist rebalance. Idempotent per
                           trade_date (one open screen/rebalance per day).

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

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.exchanges import EXCHANGES
from app.ledger import Ledger
from app.scheduler import enqueue_rebalance_batch, rebalance_batch_id
from app.sqlite_store import DEFAULT_DB_PATH, SqliteStore, connect
from app.store import make_job_id
from app.strategy import STRATEGIES, normalize_strategy
from app.themes import THEMES, normalize_themes
from app.universe import get_selection, set_selection

__all__ = ["create_app"]

# A price fetcher takes (ticker, as_of_date) -> close price or None.
PriceFetcher = Callable[[str, str], "float | None"]


class UniverseSelection(BaseModel):
    """Request body for ``PUT /universe`` — the screening scope to persist.

    Field-level validation (subset/cap bounds) is delegated to
    :func:`app.universe.set_selection`, which raises ``ValueError`` on any
    violation; the endpoint maps that to a 422 with the message.
    """

    themes: list[str] = Field(default_factory=list)
    exchanges: list[str] = Field(default_factory=list)
    cap: int = 10


class AnalyzeRequest(BaseModel):
    """Optional request body for ``POST /analyze``.

    ``themes`` overrides the stored ``universe_selection`` themes for this run
    (an empty/unknown list cleanly falls back to the no-theme rebalance path).
    """

    themes: list[str] | None = None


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


def _enqueue_screen_job(
    store: SqliteStore,
    screen_job_id: str,
    trade_date: str,
    batch_id: str,
    strategy: str,
) -> None:
    """Idempotently enqueue ONE ``screen`` job + ensure its ``batches`` row.

    Runs as ONE ``store._write`` (one ``BEGIN IMMEDIATE``…commit, holding the
    store's write lock) so it is safe under the shared-store-across-threads
    model the API uses. Both writes use ``ON CONFLICT … DO NOTHING`` — NOT the
    resurrecting ``DO UPDATE SET status='pending'`` of :meth:`SqliteStore.enqueue`
    — so a second same-day ``POST /analyze`` never resets an ``in_progress``
    screen job back to ``pending`` (plan S5 / MEDIUM-2). The deterministic id
    (``{batch_id}_screen``) is the authoritative double-click guard; the
    ``ux_open_screen`` partial-unique index is a structural backstop.

    The ``batches`` row mirrors ``scheduler._ensure_batch_row``'s INSERT shape
    but DO NOTHING on conflict so it never clobbers an ``n_universe`` the screen
    fan-out may have already committed.
    """
    now = datetime.now(timezone.utc).isoformat()

    def _do(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            INSERT INTO batches
                (batch_id, trade_date, status, strategy, defer_count, created_at)
            VALUES (?, ?, 'open', ?, 0, ?)
            ON CONFLICT(batch_id) DO NOTHING
            """,
            (batch_id, trade_date, strategy, now),
        )
        conn.execute(
            """
            INSERT INTO jobs
                (id, kind, ticker, trade_date, batch_id, asset_type,
                 priority, reason, created_at, status, claimed_at, finished_at)
            VALUES
                (?, 'screen', NULL, ?, ?, NULL, 0, 'analyze-button', ?,
                 'pending', NULL, NULL)
            ON CONFLICT(id) DO NOTHING
            """,
            (screen_job_id, trade_date, batch_id, now),
        )

    store._write(_do)


def _derive_screen_status(
    *,
    job_status: str | None,
    has_universe: bool,
    batch_status: str | None,
    rebalance_status: str | None,
) -> str:
    """Derive the UI-facing batch status from the screen state machine (S5).

    Inputs: the ``screen`` job status, whether a ``screen_universe`` row is
    committed, the ``batches`` terminal status, and any ``rebalances`` record
    status. Precedence:

    - ``complete``  — the rebalance-apply for the batch finished (a rebalances
      record exists, or the batch reached a terminal apply/noop state).
    - ``failed``    — the screen LLM step failed and no universe was committed.
    - ``stalled``   — a universe is committed but the batch was aborted
      (``batches.status='failed'`` from the defer bound, R9 / LOW-2), distinct
      from a genuine screen ``failed``.
    - ``analyzing`` — a universe is committed and the singles are in flight.
    - ``pending`` / ``screening`` — the screen job exists but no universe yet.
    - ``unknown``   — no screen job and no committed universe for this batch.
    """
    # INVARIANT: a batch's terminal apply state is mutually exclusive — a
    # rebalance/batch is EITHER applied/noop (success) OR failed (abort,
    # rebalance_apply.py), never both. So checking applied/noop first cannot mask
    # a failed/stalled batch (the failed paths are caught by the has_universe
    # branch below, → 'stalled'). If that invariant ever breaks, revisit ordering.
    # Apply finished (or short-circuited to a noop) → the batch is complete.
    if rebalance_status in ("applied", "noop") or batch_status in ("applied", "noop"):
        return "complete"
    # Screen step failed before committing anything → terminal failure.
    if job_status == "failed" and not has_universe:
        return "failed"
    if has_universe:
        # Universe committed but the batch was aborted (fan-out never landed or
        # the apply barrier tripped its defer bound) OR the screen job itself
        # failed after a partial commit → stalled, not a live analysis.
        if batch_status == "failed" or rebalance_status == "failed" or job_status == "failed":
            return "stalled"
        # Universe committed and singles fanned out / in flight.
        return "analyzing"
    if job_status in ("pending", "in_progress"):
        return "screening" if job_status == "in_progress" else "pending"
    # Any other non-terminal screen-job state (e.g. a bare 'done' with no
    # committed universe) is not in the UI vocabulary → report 'unknown'.
    return "unknown"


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
    # The dashboard runs on a different origin in dev, so CORS must allow it —
    # but PUT /universe and POST /analyze are state-mutating, so we do NOT default
    # to wildcard. Precedence: explicit cors_origins arg > TRADINGAGENTS_CORS env
    # (comma-separated; "*" allowed as an explicit opt-in) > localhost dev origins.
    if cors_origins is None:
        env_cors = os.environ.get("TRADINGAGENTS_CORS", "").strip()
        if env_cors:
            cors_origins = [o.strip() for o in env_cors.split(",") if o.strip()]
        else:
            cors_origins = [
                "http://localhost:3000",
                "http://127.0.0.1:3000",
            ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["GET", "POST", "PUT"],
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

    @app.get("/universe", summary="Persisted screening scope + selectable options")
    def universe() -> dict[str, Any]:
        # Reads the singleton selection (re-normalised by the universe layer) and
        # exposes the full option lists so the UI can render the toggles without
        # hard-coding theme/exchange knowledge.
        selection = get_selection(_db_path)
        return {
            **selection,
            "available_themes": list(THEMES),
            "available_exchanges": [
                {"code": e.code, "display": e.display} for e in EXCHANGES
            ],
        }

    @app.put("/universe", summary="Validate + persist the screening scope")
    def put_universe(selection: UniverseSelection) -> dict[str, Any]:
        # Validation (subset + cap bounds) lives in set_selection; a ValueError
        # there is a client error → 422 with the message. On success we echo the
        # persisted (normalised) selection by re-reading it.
        try:
            set_selection(_db_path, selection.themes, selection.exchanges, selection.cap)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return get_selection(_db_path)

    @app.get("/screen/{batch_id}", summary="Committed screen universe + derived status")
    def screen(batch_id: str) -> dict[str, Any]:
        # Pure read: committed universe (screen_universe), audit rows
        # (screen_results) and a status derived from the screen job + the
        # committed universe + the batch/rebalance terminal state (plan S5).
        conn = connect(_db_path)
        try:
            uni_row = conn.execute(
                "SELECT tickers FROM screen_universe WHERE batch_id=?", (batch_id,)
            ).fetchone()
            result_rows = conn.execute(
                "SELECT ticker, theme, exchange, rationale "
                "FROM screen_results WHERE batch_id=? ORDER BY id",
                (batch_id,),
            ).fetchall()
            job_row = conn.execute(
                "SELECT status FROM jobs WHERE id=?", (f"{batch_id}_screen",)
            ).fetchone()
            batch_row = conn.execute(
                "SELECT status FROM batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            reb_row = conn.execute(
                "SELECT status FROM rebalances WHERE batch_id=?", (batch_id,)
            ).fetchone()
        finally:
            conn.close()

        universe: list[str] = []
        if uni_row is not None and uni_row["tickers"]:
            try:
                parsed = json.loads(uni_row["tickers"])
            except (TypeError, ValueError):
                parsed = []
            if isinstance(parsed, list):
                universe = [str(t) for t in parsed]
        has_universe = uni_row is not None

        results = [
            {
                "ticker": r["ticker"],
                "theme": r["theme"],
                "exchange": r["exchange"],
                "rationale": r["rationale"],
            }
            for r in result_rows
        ]

        status = _derive_screen_status(
            job_status=job_row["status"] if job_row is not None else None,
            has_universe=has_universe,
            batch_status=batch_row["status"] if batch_row is not None else None,
            rebalance_status=reb_row["status"] if reb_row is not None else None,
        )
        return {
            "batch_id": batch_id,
            "status": status,
            "universe": universe,
            "results": results,
        }

    @app.post("/analyze", summary="Enqueue a screen or rebalance batch (no LLM)")
    def analyze(
        strategy: str = Query(None, description="value | signal | fast"),
        body: AnalyzeRequest | None = None,
    ) -> dict[str, Any]:
        # The actual analysis (and, in screen mode, the LLM discovery) is done
        # later by the interactive loop; here we only write job rows — no LLM.
        chosen = normalize_strategy(strategy) if strategy else _default_strategy
        selection = get_selection(_db_path)
        # A themes override in the request body wins over the stored selection;
        # both are normalised so an empty/unknown list cleanly falls back.
        override = body.themes if body is not None else None
        sel_themes = normalize_themes(override) if override is not None else selection["themes"]

        if sel_themes:
            # Screen mode: enqueue ONE deterministic ``screen`` job. The loop's
            # trade-screen step reads themes/exchanges/cap from the persisted
            # ``universe_selection`` row (scoped to this batch by the shared
            # batch_id) and commits the discovered universe before fanning out.
            trade_date = datetime.now(timezone.utc).date().isoformat()
            batch_id = rebalance_batch_id(trade_date)
            screen_job_id = make_job_id(None, trade_date, kind="screen", batch_id=batch_id)
            _enqueue_screen_job(_store, screen_job_id, trade_date, batch_id, chosen)
            return {
                "status": "queued",
                "batch_id": batch_id,
                "mode": "screen",
                "strategy": chosen,
                "themes": sel_themes,
                "exchanges": selection["exchanges"],
                "cap": selection["cap"],
            }

        # No themes → preserve the existing behaviour exactly: universe =
        # current holdings ∪ configured watchlist, fanned out immediately.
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
