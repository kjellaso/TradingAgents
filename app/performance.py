"""Portfolio-level performance aggregation — no LLM, no store writes.

This is NEW code, distinct from the single-ticker
``tradingagents/dataflows/returns.py``.  That module computes per-ticker raw /
alpha returns for the outcomes tracker.  This module aggregates *across all
holdings* to produce portfolio-level time series and alpha.

Public surface
--------------
``portfolio_value_series``   — total portfolio value on each date (positions
                               mark-to-market + cash), returns a list of
                               :class:`ValuePoint`.
``portfolio_return_series``  — percent-return series relative to the first
                               date in the window.
``benchmark_return_series``  — benchmark (e.g. SPY) percent-return series over
                               the same dates.
``portfolio_alpha``          — scalar: portfolio cumulative return minus
                               benchmark cumulative return over the window.
``compute_performance``      — convenience wrapper that calls all of the above
                               and returns a :class:`PerformanceResult`.

All price / benchmark fetches go through injectable callables so tests never
touch the network.  ``resolve_benchmark`` from
``tradingagents.dataflows.returns`` is reused for ticker→benchmark mapping
(lazy import to avoid pulling in yfinance at module load time).

No LLM clients are imported.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

__all__ = [
    "ValuePoint",
    "PerformanceResult",
    "portfolio_value_series",
    "portfolio_value_series_from_trades",
    "portfolio_return_series",
    "benchmark_return_series",
    "portfolio_alpha",
    "compute_performance",
]

# A price fetcher accepts (ticker, date_iso) and returns a price or None.
PriceFetcher = Callable[[str, str], "float | None"]

# A benchmark fetcher accepts (benchmark_ticker, date_iso) and returns a price or None.
BenchmarkFetcher = Callable[[str, str], "float | None"]


# ---------------------------------------------------------------------------
# Data shapes
# ---------------------------------------------------------------------------


@dataclass
class ValuePoint:
    """Portfolio total value on one date.

    ``position_value`` is the sum of (qty * price) for every holding whose
    price is available.  ``cash`` is the cash balance on that date (constant
    between rebalances unless explicitly tracked; callers supply it).
    ``total`` = ``position_value`` + ``cash``.
    """

    date: str           # ISO YYYY-MM-DD
    position_value: float
    cash: float
    total: float


@dataclass
class PerformanceResult:
    """Full performance computation output for one date window.

    ``value_series``    — :class:`ValuePoint` per date (oldest first).
    ``portfolio_returns`` — percent return vs the first date in the window
                           (0.0 at index 0), aligned with ``value_series``.
    ``benchmark_returns`` — same shape; None entries where price unavailable.
    ``alpha``           — scalar cumulative alpha (portfolio return minus
                          benchmark return) over the full window.  None if the
                          benchmark has no data.
    ``benchmark_ticker`` — resolved benchmark symbol used.
    """

    value_series: list[ValuePoint] = field(default_factory=list)
    portfolio_returns: list[float] = field(default_factory=list)
    benchmark_returns: list[float | None] = field(default_factory=list)
    alpha: float | None = None
    benchmark_ticker: str = "SPY"


# ---------------------------------------------------------------------------
# Core functions
# ---------------------------------------------------------------------------


def portfolio_value_series(
    dates: list[str],
    holdings: dict[str, float],  # ticker → qty (constant across dates)
    cash: float,
    price_fetcher: PriceFetcher,
) -> list[ValuePoint]:
    """Compute portfolio total value on each date in *dates*.

    Parameters
    ----------
    dates:
        Ordered list of ISO date strings (YYYY-MM-DD), oldest first.
    holdings:
        {ticker: qty} snapshot — share counts are assumed constant across all
        dates (callers supply a snapshot; rebalances create new snapshots).
    cash:
        Cash balance (constant in this snapshot; adjust between rebalances).
    price_fetcher:
        ``(ticker, date) → float | None``.  None prices are treated as 0
        contribution (position excluded from that day's value).

    Returns
    -------
    list[ValuePoint]
        One entry per date, in input order.  ``total`` = position_value + cash.
    """
    result: list[ValuePoint] = []
    for date in dates:
        pos_value = 0.0
        for ticker, qty in holdings.items():
            price = price_fetcher(ticker, date)
            if price is not None and price > 0:
                pos_value += qty * price
        result.append(
            ValuePoint(
                date=date,
                position_value=pos_value,
                cash=cash,
                total=pos_value + cash,
            )
        )
    return result


def portfolio_value_series_from_trades(
    dates: list[str],
    trades: list[dict],
    current_cash: float,
    price_fetcher: PriceFetcher,
) -> list[ValuePoint]:
    """Reconstruct the *realized* portfolio value path from the trade ledger.

    Unlike :func:`portfolio_value_series` (which projects a constant
    current-holdings snapshot back over history — an anachronism: the portfolio
    did not hold today's shares on past dates), this walks the actual trade
    history so each date reflects the positions and cash the portfolio truly
    held *then*.

    Parameters
    ----------
    dates:
        Ordered ISO date strings (YYYY-MM-DD), oldest first.
    trades:
        Trade records as returned by ``Ledger.list_trades`` — each a dict with
        ``ts`` (ISO datetime), ``ticker``, ``side`` ("buy"/"sell"), ``qty``
        (absolute share count), ``price``, and ``cost``.
    current_cash:
        The ledger's *current* cash balance. The pre-trade starting cash is
        derived as ``current_cash − Σ cashflow`` (over *all* trades). Each date
        then shows the point-in-time cash as of that date. When every trade falls
        on or before the last window date (the normal case — trades are stamped
        with wall-clock time and the window ends today), the final point equals
        the live ledger cash. A trade dated *after* the window end is correctly
        excluded from the last point (which shows as-of-window cash, not the
        live balance), so the seed amount is recovered regardless.
    price_fetcher:
        ``(ticker, date) → float | None``. None / non-positive prices contribute
        0 (that holding is excluded from the date's value).

    Returns
    -------
    list[ValuePoint]
        One entry per date, in input order. A date earlier than the first trade
        yields position_value 0 and the derived starting cash — a truthful flat
        baseline rather than a fabricated past.
    """
    # Normalize each trade into (trade_date, ticker, signed_qty, cashflow).
    events: list[tuple[str, str, float, float]] = []
    for t in trades:
        trade_date = str(t.get("ts") or "")[:10]  # YYYY-MM-DD prefix of the ISO ts
        if not trade_date:
            continue
        side = str(t.get("side") or "").lower()
        qty = float(t.get("qty") or 0.0)
        price = float(t.get("price") or 0.0)
        cost = float(t.get("cost") or 0.0)
        gross = qty * price
        if side == "sell":
            signed_qty = -qty
            cashflow = gross - cost  # proceeds, minus the transaction fee
        else:  # treat anything non-sell as a buy
            signed_qty = qty
            cashflow = -(gross + cost)  # pay for shares plus the fee
        events.append((trade_date, t.get("ticker", ""), signed_qty, cashflow))

    # Derive pre-history starting cash so the last point reconciles with the ledger.
    starting_cash = current_cash - sum(e[3] for e in events)

    result: list[ValuePoint] = []
    for date in dates:
        positions: dict[str, float] = {}
        cash = starting_cash
        for trade_date, ticker, signed_qty, cashflow in events:
            if trade_date <= date:
                positions[ticker] = positions.get(ticker, 0.0) + signed_qty
                cash += cashflow
        pos_value = 0.0
        for ticker, qty in positions.items():
            if qty == 0:
                continue
            price = price_fetcher(ticker, date)
            if price is not None and price > 0:
                pos_value += qty * price
        result.append(
            ValuePoint(date=date, position_value=pos_value, cash=cash, total=pos_value + cash)
        )
    return result


def portfolio_return_series(value_series: list[ValuePoint]) -> list[float]:
    """Compute percent-return series relative to the first ValuePoint.

    Returns a list of the same length as *value_series*.  The first element is
    always 0.0.  Returns an empty list when *value_series* is empty.
    If the baseline total is 0, all subsequent returns are 0.0 (no division by
    zero).
    """
    if not value_series:
        return []
    baseline = value_series[0].total
    if baseline == 0.0:
        return [0.0] * len(value_series)
    return [(vp.total - baseline) / baseline for vp in value_series]


def benchmark_return_series(
    dates: list[str],
    benchmark_ticker: str,
    benchmark_fetcher: BenchmarkFetcher,
) -> list[float | None]:
    """Compute percent-return series for *benchmark_ticker* over *dates*.

    The first date is the baseline (return = 0.0 if price is available, None
    if not).  Subsequent dates return a percent change from the baseline price;
    None when the price is unavailable.
    """
    if not dates:
        return []

    prices: list[float | None] = [benchmark_fetcher(benchmark_ticker, d) for d in dates]
    baseline = prices[0]
    if baseline is None or baseline <= 0:
        return [None] * len(dates)

    result: list[float | None] = []
    for p in prices:
        if p is None or p <= 0:
            result.append(None)
        else:
            result.append((p - baseline) / baseline)
    return result


def portfolio_alpha(
    portfolio_rets: list[float],
    benchmark_rets: list[float | None],
) -> float | None:
    """Scalar alpha: last portfolio return minus last benchmark return.

    Both series must be non-empty and the last benchmark entry must be
    non-None; otherwise returns None.
    """
    if not portfolio_rets or not benchmark_rets:
        return None
    bench_final = benchmark_rets[-1]
    if bench_final is None:
        return None
    return portfolio_rets[-1] - bench_final


def compute_performance(
    dates: list[str],
    holdings: dict[str, float],
    cash: float,
    price_fetcher: PriceFetcher,
    *,
    benchmark_fetcher: BenchmarkFetcher | None = None,
    benchmark_config: dict | None = None,
    representative_ticker: str = "",
    trades: list[dict] | None = None,
) -> PerformanceResult:
    """Convenience wrapper: compute value series, returns, and alpha in one call.

    Parameters
    ----------
    dates:
        Ordered ISO date strings, oldest first.
    holdings:
        ``{ticker: qty}`` snapshot.
    cash:
        Cash balance.
    price_fetcher:
        ``(ticker, date) → float | None``.
    benchmark_fetcher:
        ``(benchmark_ticker, date) → float | None``.  When *None* the same
        ``price_fetcher`` is used (works for tests that mock all tickers
        including the benchmark).
    benchmark_config:
        Config dict passed to ``resolve_benchmark`` (supports
        ``"benchmark_ticker"`` override and ``"benchmark_map"``).  When None
        defaults to SPY.
    representative_ticker:
        Used only for ``resolve_benchmark`` suffix matching (e.g. pass any
        portfolio ticker to inherit its exchange's default benchmark).
    trades:
        When supplied, the value series is reconstructed from the actual trade
        history (the *realized* path) via
        :func:`portfolio_value_series_from_trades`, and ``cash`` is interpreted
        as the ledger's *current* cash. When None, the legacy constant-holdings
        projection (:func:`portfolio_value_series`) is used.

    Returns
    -------
    PerformanceResult
    """
    # Lazy import keeps yfinance / LLM deps out of module-load path.
    from tradingagents.dataflows.returns import resolve_benchmark  # noqa: PLC0415

    config = benchmark_config or {}
    bmark = resolve_benchmark(representative_ticker, config)
    fetcher = benchmark_fetcher if benchmark_fetcher is not None else price_fetcher

    if trades is not None:
        v_series = portfolio_value_series_from_trades(dates, trades, cash, price_fetcher)
    else:
        v_series = portfolio_value_series(dates, holdings, cash, price_fetcher)
    p_rets = portfolio_return_series(v_series)
    b_rets = benchmark_return_series(dates, bmark, fetcher)
    alpha = portfolio_alpha(p_rets, b_rets)

    return PerformanceResult(
        value_series=v_series,
        portfolio_returns=p_rets,
        benchmark_returns=b_rets,
        alpha=alpha,
        benchmark_ticker=bmark,
    )
