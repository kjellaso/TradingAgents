"""CLI: run a no-LLM momentum backtest and save it for the UI.

    python -m app.backtest_cli --universe AAPL,MSFT,NVDA \
        --start 2024-06-01 --end 2025-06-01 --step 2 --strategy value

Uses yfinance daily closes (point-in-time per date — each lookup returns the last
close on/before the as-of date) + a momentum rule. No agents, no Alpha Vantage
quota. This is a MECHANICAL backtest that proves the rebalancing machinery over
history; it is NOT the trustworthy AV-gated/12-agent backtest (so it runs with
``require_alpha_vantage=False``). Prices are fetched once per ticker and served
from memory, so the whole run makes only N network calls.
"""

from __future__ import annotations

import argparse
import bisect
from datetime import datetime, timedelta


def _bulk_price_fetcher(tickers, start: str, end: str, lookback_buffer_days: int = 45):
    """Fetch each ticker's daily closes once; return a point-in-time fetcher."""
    import yfinance as yf

    fetch_start = (datetime.strptime(start, "%Y-%m-%d") - timedelta(days=lookback_buffer_days)).date().isoformat()
    fetch_end = (datetime.strptime(end, "%Y-%m-%d") + timedelta(days=2)).date().isoformat()

    series: dict[str, tuple[list[str], dict[str, float]]] = {}
    for t in tickers:
        df = yf.Ticker(t).history(start=fetch_start, end=fetch_end, auto_adjust=True)
        closes = {d.date().isoformat(): float(c) for d, c in df["Close"].items()}
        series[t] = (sorted(closes), closes)

    def fetch(ticker: str, as_of: str):
        t = ticker.upper()
        if t not in series:
            return None
        dates, closes = series[t]
        i = bisect.bisect_right(dates, as_of) - 1  # last close on/before as_of (point-in-time)
        return closes[dates[i]] if i >= 0 else None

    return fetch


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run a no-LLM momentum backtest and save it.")
    ap.add_argument("--universe", default="AAPL,MSFT,NVDA")
    ap.add_argument("--start", required=True, help="YYYY-MM-DD")
    ap.add_argument("--end", required=True, help="YYYY-MM-DD")
    ap.add_argument("--step", type=int, default=2)
    ap.add_argument("--strategy", default="value")
    ap.add_argument("--lookback", type=int, default=20)
    ap.add_argument("--db", default=None)
    args = ap.parse_args(argv)

    universe = [t.strip().upper() for t in args.universe.split(",") if t.strip()]
    # Buffer enough history before `start` to resolve the momentum lookback even
    # for a large --lookback (calendar days ≈ ~1.5× trading days).
    buffer_days = max(45, args.lookback * 2)
    fetch = _bulk_price_fetcher(universe, args.start, args.end, lookback_buffer_days=buffer_days)

    from app.backtest import momentum_decision_fn, run_backtest, save_backtest

    res = run_backtest(
        start_date=args.start, end_date=args.end, step_days=args.step,
        universe=universe, decision_fn=momentum_decision_fn(fetch, lookback_days=args.lookback),
        db_path=args.db, price_fetcher=fetch, strategy=args.strategy,
        require_alpha_vantage=False, cost_bps=10.0,
    )
    run_id = save_backtest(res, db_path=args.db)
    print(
        f"backtest {run_id}: {res.strategy} {res.start_date}..{res.end_date} "
        f"start=${res.start_value:,.0f} end=${res.end_value:,.0f} "
        f"return={res.total_return * 100:.2f}% points={len(res.equity_curve)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
