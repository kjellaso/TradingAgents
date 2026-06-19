"""Walk-forward backtest harness — no-lookahead, Alpha-Vantage-gated.

Replays the rebalancer over history: starting from ``start_date`` it advances an
as-of date by ``step_days`` (default 2), and at each step:

1. sets ``config["backtest_as_of"]`` so every data fetch is hard-clamped to the
   as-of date (the no-lookahead guarantee lives in
   :func:`tradingagents.dataflows.interface.route_to_vendor`);
2. asks ``decision_fn(ticker, as_of, strategy)`` for a rating per universe ticker
   — the real 12-agent debate in production, a stub/rule in tests;
3. turns ratings into target weights/orders (:mod:`app.rebalance`) and applies
   them to the paper ledger at as-of prices (:mod:`app.ledger`);
4. marks the portfolio to as-of prices and records an equity point.

**Trust gate:** a backtest is only meaningful on point-in-time data, so the
harness REFUSES to run unless the data vendor is Alpha Vantage (whose path
filters fundamentals to ``fiscalDateEnding <= curr_date`` and bounds news/prices
by the as-of date). yfinance returns *latest* fundamentals → lookahead → barred.

No LLM is imported here; the LLM (if any) lives behind the injected ``decision_fn``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.ledger import Ledger
from app.rebalance import compute_orders, compute_targets
from app.strategy import STRATEGIES, normalize_strategy
from tradingagents.dataflows.config import get_config, set_config

__all__ = [
    "EquityPoint",
    "BacktestResult",
    "BacktestVendorError",
    "STRATEGIES",
    "run_backtest",
    "save_backtest",
    "list_backtests",
    "load_equity",
    "momentum_decision_fn",
]

# A decision function returns a 5-tier rating string ("Buy".."Sell") for one
# ticker as of a date, under a strategy. Production wires the 12-agent debate;
# tests pass a deterministic stub.
DecisionFn = Callable[[str, str, str], str]
# A price fetcher: (ticker, as_of) -> close price or None.
PriceFetcher = Callable[[str, str], "float | None"]


class BacktestVendorError(RuntimeError):
    """Raised when a backtest is attempted on a non-point-in-time data vendor."""


@dataclass
class EquityPoint:
    """Portfolio valuation at one as-of date."""

    date: str
    total_value: float
    cash: float
    holdings: dict[str, float]  # ticker -> mark-to-market value


@dataclass
class BacktestResult:
    strategy: str
    start_date: str
    end_date: str
    step_days: int
    universe: list[str]
    equity_curve: list[EquityPoint] = field(default_factory=list)
    # Target weights computed on the final step (ticker -> weight). Persisted by
    # save_backtest as a rebalances audit row so the Portfolio view can show a
    # Target for backtest-seeded holdings (which never go through rebalance_apply).
    final_targets: dict[str, float] = field(default_factory=dict)

    @property
    def start_value(self) -> float:
        return self.equity_curve[0].total_value if self.equity_curve else 0.0

    @property
    def end_value(self) -> float:
        return self.equity_curve[-1].total_value if self.equity_curve else 0.0

    @property
    def total_return(self) -> float:
        """Simple return over the run (end/start - 1); 0.0 if no/zero start."""
        s = self.start_value
        return (self.end_value - s) / s if s else 0.0


_AV_VENDORS = {"alpha_vantage", "alphavantage"}
# Only these categories are both Alpha-Vantage-served AND lookahead-sensitive, so
# only these must be AV for a trustworthy backtest. macro_data (FRED, released by
# date) and prediction_markets (Polymarket, not AV-served) are intentionally not
# gated here.
_AV_GATED_CATEGORIES = (
    "core_stock_apis",
    "technical_indicators",
    "fundamental_data",
    "news_data",
)


def _is_av(vendor) -> bool:
    return bool(vendor) and vendor != "default" and all(
        p.strip() in _AV_VENDORS for p in str(vendor).split(",")
    )


def _assert_alpha_vantage(config: dict) -> None:
    """Refuse to backtest unless the lookahead-sensitive vendors are Alpha Vantage.

    Checks BOTH category-level ``data_vendors`` and per-method ``tool_vendors``
    (which takes precedence in ``get_vendor``), so a method override cannot
    silently route a gated category to yfinance and defeat the gate.
    """
    vendors = config.get("data_vendors", {}) or {}
    bad = {cat: vendors.get(cat) for cat in _AV_GATED_CATEGORIES if not _is_av(vendors.get(cat))}

    # tool_vendors override (method-level): reject any gated-category method
    # pointed at a non-AV vendor.
    from tradingagents.dataflows.interface import get_category_for_method

    for method, vendor in (config.get("tool_vendors", {}) or {}).items():
        try:
            category = get_category_for_method(method)
        except ValueError:
            continue
        if category in _AV_GATED_CATEGORIES and not _is_av(vendor):
            bad[f"tool_vendors.{method}"] = vendor

    if bad:
        raise BacktestVendorError(
            "Backtests require point-in-time data: set these vendor settings to "
            f"'alpha_vantage': {sorted(bad)}. Current: {bad!r}. yfinance returns "
            "latest fundamentals (lookahead) and is barred."
        )


def _date_range(start_date: str, end_date: str, step_days: int) -> list[str]:
    d = datetime.strptime(start_date, "%Y-%m-%d").date()
    end = datetime.strptime(end_date, "%Y-%m-%d").date()
    out: list[str] = []
    while d <= end:
        out.append(d.isoformat())
        d += timedelta(days=step_days)
    return out


def run_backtest(
    *,
    start_date: str,
    end_date: str,
    universe: list[str],
    decision_fn: DecisionFn,
    db_path,
    strategy: str = "value",
    step_days: int = 2,
    price_fetcher: PriceFetcher | None = None,
    initial_cash: float = 100_000.0,
    cash_buffer: float = 0.05,
    max_position_weight: float = 0.25,
    min_trade_pct: float = 0.02,
    cost_bps: float = 10.0,
    require_alpha_vantage: bool = True,
) -> BacktestResult:
    """Replay the rebalancer over [start_date, end_date] every ``step_days``.

    ``decision_fn(ticker, as_of, strategy)`` supplies each rating (real agents in
    production, a stub in tests). ``price_fetcher`` is injectable for offline
    tests; in production it defaults to the as-of-clamped vendor price. Returns
    the equity curve. The global ``backtest_as_of`` config is set per step and
    restored on exit so the live system is unaffected.
    """
    strategy = normalize_strategy(strategy)

    base_cfg = dict(get_config())
    if require_alpha_vantage:
        _assert_alpha_vantage(base_cfg)

    universe = sorted({t.strip().upper() for t in universe if t.strip()})
    # Ensure the DB schema exists before opening the ledger: SqliteStore owns
    # schema creation, and Ledger assumes the tables are already there. On a
    # brand-new DB (e.g. the CLI) nothing has created them yet, so do it now.
    from app.sqlite_store import SqliteStore

    SqliteStore(db_path=db_path).close()
    ledger = Ledger(db_path=db_path, initial_cash=initial_cash)
    result = BacktestResult(
        strategy=strategy,
        start_date=start_date,
        end_date=end_date,
        step_days=step_days,
        universe=universe,
    )

    fetch = price_fetcher or _default_as_of_fetcher()
    try:
        for as_of in _date_range(start_date, end_date, step_days):
            # Clamp ALL data reads to the as-of date for this step.
            set_config({**base_cfg, "backtest_as_of": as_of})
            step_prices = _as_of_price(fetch, as_of)  # pinned fetcher, no loop-var capture

            ratings = {t: decision_fn(t, as_of, strategy) for t in universe}

            mtm = ledger.mark_to_market(price_fetcher=step_prices)
            current_weights = dict(mtm.weights)
            prices = {h.ticker: h.price for h in mtm.holdings}
            for t in universe:
                if t not in prices:
                    p = fetch(t, as_of)
                    if p:
                        prices[t] = float(p)

            targets = compute_targets(
                ratings, universe, cash_buffer=cash_buffer,
                max_position_weight=max_position_weight,
            )
            result.final_targets = dict(targets)  # last step wins → final targets
            plan = compute_orders(
                current_weights, targets, prices, mtm.total_value,
                min_trade_pct=min_trade_pct, cost_bps=cost_bps,
            )
            if plan.orders:
                ledger.apply_orders(plan.orders)

            snap = ledger.mark_to_market(price_fetcher=step_prices)
            result.equity_curve.append(
                EquityPoint(
                    date=as_of,
                    total_value=snap.total_value,
                    cash=snap.cash,
                    holdings={h.ticker: h.value for h in snap.holdings},
                )
            )
    finally:
        # Restore the live config. set_config MERGES (and get_config returns a
        # copy), so it cannot delete the backtest_as_of key the loop added —
        # explicitly set it falsy so route_to_vendor's `if as_of:` stops
        # clamping. The live system is never left pinned to a past date.
        set_config(base_cfg)
        set_config({"backtest_as_of": None})
        ledger.close()

    return result


def _as_of_price(fetch: PriceFetcher, as_of: str) -> Callable[[str, str | None], float | None]:
    """Return a ``(ticker, _date) -> price`` fetcher pinned to ``as_of``.

    Defined at module scope (not inside the backtest loop) so ``as_of`` is bound
    as a parameter, not captured as a loop variable.
    """
    def f(ticker: str, _date: str | None = None) -> float | None:
        return fetch(ticker, as_of)

    return f


def _default_as_of_fetcher() -> PriceFetcher:
    """Default mark price fetcher (lazy, no LLM).

    Uses ``app.triggers.default_price_fetcher`` (yfinance ``load_ohlcv``), which is
    itself point-in-time — it filters out rows after the requested date — so
    valuations don't leak the future even though it isn't the AV data vendor. Note
    this means equity marks come from yfinance regardless of the AV data-gate;
    inject ``price_fetcher`` to value with a different source.
    """
    from app.triggers import default_price_fetcher

    return default_price_fetcher


# ---------------------------------------------------------------------------
# Persistence (equity curve → SQLite, for the UI)
# ---------------------------------------------------------------------------


def save_backtest(result: BacktestResult, db_path=None, run_id: str | None = None) -> str:
    """Persist a backtest run (summary + per-step equity points). Returns run_id.

    Writes through ``SqliteStore._write`` so it shares the store's write lock and
    bounded ``SQLITE_BUSY`` retry — a save can't be lost to a transient lock if
    another writer (API/loop) is active. Atomic + idempotent: re-saving a
    ``run_id`` replaces its summary and equity rows in one transaction.
    """
    from datetime import timezone

    from app.sqlite_store import SqliteStore

    rid = run_id or uuid.uuid4().hex
    rows = [
        (rid, i, p.date, p.total_value, p.cash, json.dumps(p.holdings))
        for i, p in enumerate(result.equity_curve)
    ]

    def _do(conn):
        conn.execute(
            """
            INSERT OR REPLACE INTO backtest_runs
                (run_id, strategy, start_date, end_date, step_days, universe,
                 start_value, end_value, total_return, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rid, result.strategy, result.start_date, result.end_date,
                result.step_days, json.dumps(result.universe),
                result.start_value, result.end_value, result.total_return,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.execute("DELETE FROM backtest_equity WHERE run_id=?", (rid,))
        conn.executemany(
            "INSERT INTO backtest_equity (run_id, seq, date, total_value, cash, holdings) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        # Persist the final-step target weights as a rebalances audit row so the
        # live Portfolio view can show a Target for backtest-seeded holdings
        # (they never pass through rebalance_apply, which is the only other
        # writer of this table). Mirrors that record's `detail` shape; the API's
        # _latest_targets reads `detail.targets`.
        if result.final_targets:
            conn.execute(
                """
                INSERT OR REPLACE INTO rebalances
                    (batch_id, trade_date, status, n_universe, n_done, n_failed,
                     n_orders, reason, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"backtest-{rid}",
                    result.end_date,
                    "applied",
                    len(result.universe),
                    len(result.universe),
                    0,
                    0,
                    "backtest",
                    json.dumps({"targets": result.final_targets}, sort_keys=True),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    store = SqliteStore(db_path=db_path)  # ensures schema
    try:
        store._write(_do)
    finally:
        store.close()
    return rid


def list_backtests(db_path=None) -> list[dict]:
    """Return saved backtest run summaries, newest first."""
    from app.sqlite_store import connect

    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM backtest_runs ORDER BY created_at DESC, run_id DESC"
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["universe"] = json.loads(d["universe"]) if d.get("universe") else []
        out.append(d)
    return out


def load_equity(run_id: str, db_path=None) -> list[dict]:
    """Return the ordered equity points for a saved run."""
    from app.sqlite_store import connect

    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT date, total_value, cash, holdings FROM backtest_equity "
            "WHERE run_id=? ORDER BY seq",
            (run_id,),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["holdings"] = json.loads(d["holdings"]) if d.get("holdings") else {}
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# A deterministic, no-LLM decision rule (for backtests without the agent quota)
# ---------------------------------------------------------------------------


def momentum_decision_fn(price_fetcher: PriceFetcher, lookback_days: int = 20, band: float = 0.02):
    """Return a no-LLM decision_fn: momentum over ``lookback_days``.

    Buy if the as-of price is up > ``band`` vs ``lookback_days`` earlier, Sell if
    down > band, else Hold. Uses only the injected (point-in-time) price fetcher,
    so a full multi-date backtest runs with zero agent/LLM/AV-quota cost while
    still producing genuinely *varying* ratings → real rebalancing over time.
    """
    def fn(ticker: str, as_of: str, _strategy: str) -> str:
        p_now = price_fetcher(ticker, as_of)
        prior = (datetime.strptime(as_of, "%Y-%m-%d") - timedelta(days=lookback_days)).date().isoformat()
        p_prev = price_fetcher(ticker, prior)
        if not p_now or not p_prev:
            return "Hold"
        chg = (p_now - p_prev) / p_prev
        if chg > band:
            return "Buy"
        if chg < -band:
            return "Sell"
        return "Hold"

    return fn
