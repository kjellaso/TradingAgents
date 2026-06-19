"""Exact-value tests for app/performance.py (portfolio-level aggregation).

Verifies:
- portfolio_value_series: total = position_value + cash, exact for seeded holdings
- portfolio_return_series: 0.0 at baseline, correct pct-change thereafter
- benchmark_return_series: baseline=0.0, correct pct-change, None on missing price
- portfolio_alpha: last portfolio return − last benchmark return
- compute_performance: end-to-end, series matches hand-computation, benchmark
  resolved via benchmark_config
- Edge cases: empty dates, zero baseline, missing prices
- No LLM import
"""

from __future__ import annotations

import pytest

from app.performance import (
    PerformanceResult,
    ValuePoint,
    benchmark_return_series,
    compute_performance,
    portfolio_alpha,
    portfolio_return_series,
    portfolio_value_series,
    portfolio_value_series_from_trades,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fetcher(prices: dict[tuple[str, str], float]):
    """Return a price fetcher backed by a (ticker, date) → price dict."""

    def fetch(ticker: str, date: str) -> float | None:
        return prices.get((ticker, date))

    return fetch


# ---------------------------------------------------------------------------
# portfolio_value_series
# ---------------------------------------------------------------------------


class TestPortfolioValueSeries:
    HOLDINGS = {"AAPL": 10.0, "MSFT": 5.0}
    CASH = 50_000.0
    DATES = ["2026-01-01", "2026-01-02", "2026-01-03"]

    def _prices(self):
        return {
            ("AAPL", "2026-01-01"): 150.0,
            ("MSFT", "2026-01-01"): 300.0,
            ("AAPL", "2026-01-02"): 160.0,
            ("MSFT", "2026-01-02"): 310.0,
            ("AAPL", "2026-01-03"): 155.0,
            ("MSFT", "2026-01-03"): 305.0,
        }

    def test_exact_values_day_1(self):
        """Day 1: AAPL 10*150=1500, MSFT 5*300=1500, cash=50000, total=53000."""
        series = portfolio_value_series(
            self.DATES[:1], self.HOLDINGS, self.CASH, _fetcher(self._prices())
        )
        assert len(series) == 1
        vp = series[0]
        assert vp.date == "2026-01-01"
        assert vp.position_value == pytest.approx(3_000.0)   # 1500 + 1500
        assert vp.cash == pytest.approx(50_000.0)
        assert vp.total == pytest.approx(53_000.0)

    def test_exact_values_multi_day(self):
        """All three days compute correctly."""
        series = portfolio_value_series(
            self.DATES, self.HOLDINGS, self.CASH, _fetcher(self._prices())
        )
        assert len(series) == 3
        # Day 2: 10*160 + 5*310 + 50000 = 1600+1550+50000 = 53150
        assert series[1].total == pytest.approx(53_150.0)
        # Day 3: 10*155 + 5*305 + 50000 = 1550+1525+50000 = 53075
        assert series[2].total == pytest.approx(53_075.0)

    def test_missing_price_excluded(self):
        """A ticker with no price for that date contributes 0 to position_value."""
        prices = {("AAPL", "2026-01-01"): 150.0}  # MSFT missing
        series = portfolio_value_series(
            ["2026-01-01"], self.HOLDINGS, self.CASH, _fetcher(prices)
        )
        # Only AAPL: 10*150 = 1500; total = 51500
        assert series[0].position_value == pytest.approx(1_500.0)
        assert series[0].total == pytest.approx(51_500.0)

    def test_empty_dates_returns_empty(self):
        series = portfolio_value_series([], self.HOLDINGS, self.CASH, _fetcher({}))
        assert series == []

    def test_no_holdings_returns_cash_only(self):
        series = portfolio_value_series(
            ["2026-01-01"], {}, self.CASH, _fetcher({})
        )
        assert series[0].position_value == pytest.approx(0.0)
        assert series[0].total == pytest.approx(self.CASH)

    def test_value_point_is_dataclass(self):
        series = portfolio_value_series(
            ["2026-01-01"], self.HOLDINGS, self.CASH, _fetcher(self._prices())
        )
        assert isinstance(series[0], ValuePoint)


# ---------------------------------------------------------------------------
# portfolio_return_series
# ---------------------------------------------------------------------------


class TestPortfolioReturnSeries:
    def _series(self, totals: list[float], cash: float = 0.0) -> list[ValuePoint]:
        return [
            ValuePoint(date=f"2026-01-0{i+1}", position_value=t - cash, cash=cash, total=t)
            for i, t in enumerate(totals)
        ]

    def test_first_return_is_zero(self):
        rets = portfolio_return_series(self._series([100.0, 110.0, 105.0]))
        assert rets[0] == pytest.approx(0.0)

    def test_exact_return_values(self):
        rets = portfolio_return_series(self._series([100.0, 110.0, 95.0]))
        assert rets[1] == pytest.approx(0.10)    # +10%
        assert rets[2] == pytest.approx(-0.05)   # -5%

    def test_length_matches_input(self):
        series = self._series([100.0, 110.0, 120.0, 130.0])
        rets = portfolio_return_series(series)
        assert len(rets) == 4

    def test_empty_series_returns_empty(self):
        assert portfolio_return_series([]) == []

    def test_zero_baseline_no_divide_by_zero(self):
        rets = portfolio_return_series(self._series([0.0, 100.0, 200.0]))
        assert rets == [0.0, 0.0, 0.0]

    def test_independent_hand_computation(self):
        """Cross-check with a separate computation."""
        totals = [53_000.0, 53_150.0, 53_075.0]
        series = self._series(totals)
        rets = portfolio_return_series(series)

        expected = [
            0.0,
            (53_150.0 - 53_000.0) / 53_000.0,
            (53_075.0 - 53_000.0) / 53_000.0,
        ]
        for r, e in zip(rets, expected, strict=True):
            assert r == pytest.approx(e)


# ---------------------------------------------------------------------------
# benchmark_return_series
# ---------------------------------------------------------------------------


class TestBenchmarkReturnSeries:
    DATES = ["2026-01-01", "2026-01-02", "2026-01-03"]

    def _spy_fetcher(self, prices: dict[str, float]):
        """Fetcher that only handles SPY."""
        def fetch(ticker: str, date: str) -> float | None:
            if ticker == "SPY":
                return prices.get(date)
            return None
        return fetch

    def test_first_return_is_zero(self):
        rets = benchmark_return_series(
            self.DATES[:2],
            "SPY",
            self._spy_fetcher({"2026-01-01": 400.0, "2026-01-02": 408.0}),
        )
        assert rets[0] == pytest.approx(0.0)

    def test_exact_benchmark_returns(self):
        rets = benchmark_return_series(
            self.DATES,
            "SPY",
            self._spy_fetcher({
                "2026-01-01": 400.0,
                "2026-01-02": 408.0,
                "2026-01-03": 396.0,
            }),
        )
        assert rets[1] == pytest.approx(0.02)       # +2%
        assert rets[2] == pytest.approx(-0.01)      # -1%

    def test_missing_baseline_returns_all_none(self):
        rets = benchmark_return_series(
            self.DATES[:2], "SPY", self._spy_fetcher({})
        )
        assert all(r is None for r in rets)

    def test_missing_mid_date_returns_none(self):
        rets = benchmark_return_series(
            self.DATES,
            "SPY",
            self._spy_fetcher({
                "2026-01-01": 400.0,
                # 2026-01-02 missing
                "2026-01-03": 404.0,
            }),
        )
        assert rets[0] == pytest.approx(0.0)
        assert rets[1] is None
        assert rets[2] == pytest.approx(0.01)

    def test_empty_dates_returns_empty(self):
        assert benchmark_return_series([], "SPY", self._spy_fetcher({})) == []

    def test_length_matches_dates(self):
        rets = benchmark_return_series(
            self.DATES,
            "SPY",
            self._spy_fetcher({"2026-01-01": 400.0, "2026-01-02": 404.0, "2026-01-03": 408.0}),
        )
        assert len(rets) == 3


# ---------------------------------------------------------------------------
# portfolio_alpha
# ---------------------------------------------------------------------------


class TestPortfolioAlpha:
    def test_positive_alpha(self):
        # Portfolio +10%, benchmark +5% → alpha = 0.05
        alpha = portfolio_alpha([0.0, 0.05, 0.10], [0.0, 0.02, 0.05])
        assert alpha == pytest.approx(0.05)

    def test_negative_alpha(self):
        alpha = portfolio_alpha([0.0, 0.03], [0.0, 0.08])
        assert alpha == pytest.approx(-0.05)

    def test_zero_alpha(self):
        alpha = portfolio_alpha([0.0, 0.05], [0.0, 0.05])
        assert alpha == pytest.approx(0.0)

    def test_none_when_benchmark_last_is_none(self):
        alpha = portfolio_alpha([0.0, 0.05], [0.0, None])
        assert alpha is None

    def test_none_when_empty_series(self):
        assert portfolio_alpha([], []) is None
        assert portfolio_alpha([0.0], []) is None
        assert portfolio_alpha([], [0.0]) is None


# ---------------------------------------------------------------------------
# compute_performance (end-to-end)
# ---------------------------------------------------------------------------


class TestComputePerformance:
    """End-to-end: value series matches independent hand-computation."""

    HOLDINGS = {"AAPL": 10.0, "MSFT": 5.0}
    CASH = 50_000.0
    DATES = ["2026-01-01", "2026-01-02", "2026-01-03"]

    # Seeded price map: holdings + SPY (benchmark)
    _PRICE_MAP = {
        ("AAPL", "2026-01-01"): 150.0,
        ("MSFT", "2026-01-01"): 300.0,
        ("SPY", "2026-01-01"): 400.0,
        ("AAPL", "2026-01-02"): 160.0,
        ("MSFT", "2026-01-02"): 310.0,
        ("SPY", "2026-01-02"): 404.0,
        ("AAPL", "2026-01-03"): 155.0,
        ("MSFT", "2026-01-03"): 305.0,
        ("SPY", "2026-01-03"): 398.0,
    }

    def _fetcher(self):
        return _fetcher(self._PRICE_MAP)

    # Hand-computed expected values
    # Day 1: AAPL 10*150=1500, MSFT 5*300=1500 → pos=3000, total=53000
    # Day 2: AAPL 10*160=1600, MSFT 5*310=1550 → pos=3150, total=53150
    # Day 3: AAPL 10*155=1550, MSFT 5*305=1525 → pos=3075, total=53075
    _EXPECTED_TOTALS = [53_000.0, 53_150.0, 53_075.0]
    # Returns vs day 1:
    _EXPECTED_P_RETS = [
        0.0,
        (53_150.0 - 53_000.0) / 53_000.0,
        (53_075.0 - 53_000.0) / 53_000.0,
    ]
    # SPY: 400, 404, 398
    _EXPECTED_B_RETS = [
        0.0,
        (404.0 - 400.0) / 400.0,
        (398.0 - 400.0) / 400.0,
    ]
    _EXPECTED_ALPHA = _EXPECTED_P_RETS[-1] - _EXPECTED_B_RETS[-1]

    def test_value_series_matches_hand_computation(self):
        result = compute_performance(
            self.DATES, self.HOLDINGS, self.CASH, self._fetcher(),
            benchmark_config={"benchmark_ticker": "SPY"},
        )
        assert isinstance(result, PerformanceResult)
        assert len(result.value_series) == 3
        for vp, expected in zip(result.value_series, self._EXPECTED_TOTALS, strict=True):
            assert vp.total == pytest.approx(expected)

    def test_portfolio_return_series_matches_hand_computation(self):
        result = compute_performance(
            self.DATES, self.HOLDINGS, self.CASH, self._fetcher(),
            benchmark_config={"benchmark_ticker": "SPY"},
        )
        assert len(result.portfolio_returns) == 3
        for r, e in zip(result.portfolio_returns, self._EXPECTED_P_RETS, strict=True):
            assert r == pytest.approx(e)

    def test_benchmark_return_series_matches_hand_computation(self):
        result = compute_performance(
            self.DATES, self.HOLDINGS, self.CASH, self._fetcher(),
            benchmark_config={"benchmark_ticker": "SPY"},
        )
        assert len(result.benchmark_returns) == 3
        for r, e in zip(result.benchmark_returns, self._EXPECTED_B_RETS, strict=True):
            assert r == pytest.approx(e)

    def test_alpha_matches_hand_computation(self):
        result = compute_performance(
            self.DATES, self.HOLDINGS, self.CASH, self._fetcher(),
            benchmark_config={"benchmark_ticker": "SPY"},
        )
        assert result.alpha == pytest.approx(self._EXPECTED_ALPHA)

    def test_benchmark_ticker_resolved(self):
        result = compute_performance(
            self.DATES, self.HOLDINGS, self.CASH, self._fetcher(),
            benchmark_config={"benchmark_ticker": "SPY"},
        )
        assert result.benchmark_ticker == "SPY"

    def test_benchmark_map_resolution(self):
        """benchmark_map without explicit override falls back to SPY for US tickers."""
        result = compute_performance(
            self.DATES[:1], {"AAPL": 1.0}, self.CASH,
            _fetcher({("AAPL", "2026-01-01"): 150.0, ("SPY", "2026-01-01"): 400.0}),
            benchmark_config={"benchmark_map": {"": "SPY"}},
            representative_ticker="AAPL",
        )
        assert result.benchmark_ticker == "SPY"

    def test_separate_benchmark_fetcher(self):
        """benchmark_fetcher kwarg overrides price_fetcher for benchmark prices."""
        price_prices = {("AAPL", "2026-01-01"): 150.0, ("AAPL", "2026-01-02"): 160.0}
        bench_prices = {("SPY", "2026-01-01"): 400.0, ("SPY", "2026-01-02"): 408.0}

        result = compute_performance(
            ["2026-01-01", "2026-01-02"],
            {"AAPL": 10.0},
            0.0,
            _fetcher(price_prices),
            benchmark_fetcher=_fetcher(bench_prices),
            benchmark_config={"benchmark_ticker": "SPY"},
        )
        # benchmark returns: 0.0 and (408-400)/400 = 0.02
        assert result.benchmark_returns[0] == pytest.approx(0.0)
        assert result.benchmark_returns[1] == pytest.approx(0.02)

    def test_empty_dates_returns_empty_result(self):
        result = compute_performance([], {}, 0.0, _fetcher({}))
        assert result.value_series == []
        assert result.portfolio_returns == []
        assert result.benchmark_returns == []
        assert result.alpha is None


# ---------------------------------------------------------------------------
# No LLM import
# ---------------------------------------------------------------------------


class TestNoLLMImport:
    def test_performance_module_does_not_import_llm(self):
        """app.performance must not pull in any LLM client at module load time."""
        import importlib
        import sys

        for key in list(sys.modules):
            if "performance" in key and "app" in key:
                del sys.modules[key]

        before = set(sys.modules.keys())
        importlib.import_module("app.performance")
        after = set(sys.modules.keys())

        new_modules = after - before
        llm_markers = {
            "anthropic", "openai", "langchain", "langgraph",
            "google.generativeai", "genai", "cohere", "ollama",
        }
        found = [m for m in new_modules if any(lm in m for lm in llm_markers)]
        assert found == [], f"LLM modules imported by app.performance: {found}"


# ---------------------------------------------------------------------------
# portfolio_value_series_from_trades  (Task 2 & 3)
# ---------------------------------------------------------------------------


def _make_trade(ts: str, ticker: str, side: str, qty: float, price: float, cost: float = 0.0) -> dict:
    """Build a minimal trade dict matching Ledger.list_trades() output."""
    return {"ts": ts, "ticker": ticker, "side": side, "qty": qty, "price": price, "cost": cost}


class TestPortfolioValueSeriesFromTrades:
    """Unit tests for the realized-path reconstruction function."""

    DATES = ["2026-01-01", "2026-01-02", "2026-01-03"]

    def _const_fetcher(self, prices: dict[str, float]):
        """Price fetcher returning a constant price per ticker regardless of date."""
        def fetch(ticker: str, date: str) -> float | None:
            return prices.get(ticker.upper())
        return fetch

    def test_empty_trades_returns_all_cash_only_points(self):
        """With no trades, position_value is 0 and cash equals current_cash on every date."""
        current_cash = 10_000.0
        series = portfolio_value_series_from_trades(
            self.DATES, [], current_cash, self._const_fetcher({})
        )
        assert len(series) == 3
        for vp in series:
            assert vp.position_value == pytest.approx(0.0)
            assert vp.cash == pytest.approx(current_cash)
            assert vp.total == pytest.approx(current_cash)

    def test_flat_baseline_before_first_trade(self):
        """Dates before the first trade show position_value 0 and starting_cash."""
        # Single trade on 2026-01-03: buy 10 AAPL @ 200 (cashflow = −2000)
        # starting_cash = 12000 − (−2000) = 14000
        # Before 2026-01-03 → no positions → position_value 0, cash = 14000
        trade = _make_trade("2026-01-03T00:00:00+00:00", "AAPL", "buy", 10, 200)
        series = portfolio_value_series_from_trades(
            self.DATES, [trade], 12_000.0, self._const_fetcher({"AAPL": 200.0})
        )
        # Days 0 and 1 are before the trade date
        assert series[0].position_value == pytest.approx(0.0)
        assert series[0].cash == pytest.approx(14_000.0)
        assert series[0].total == pytest.approx(14_000.0)
        assert series[1].position_value == pytest.approx(0.0)
        assert series[1].cash == pytest.approx(14_000.0)

    def test_cash_reconciles_to_current_cash_at_last_point(self):
        """The cash on the last date must equal current_cash exactly."""
        # buy 10 AAPL @ 200 (cashflow −2000) before all dates
        trade = _make_trade("2020-01-01T00:00:00+00:00", "AAPL", "buy", 10, 200)
        current_cash = 8_000.0
        series = portfolio_value_series_from_trades(
            self.DATES, [trade], current_cash, self._const_fetcher({"AAPL": 200.0})
        )
        assert series[-1].cash == pytest.approx(current_cash)

    def test_buy_then_price_move_reflects_new_value(self):
        """After a buy, position_value uses the per-date price from the fetcher."""
        trade = _make_trade("2020-01-01T00:00:00+00:00", "AAPL", "buy", 5, 100)
        # Price on each date differs
        price_map = {
            ("AAPL", "2026-01-01"): 100.0,
            ("AAPL", "2026-01-02"): 120.0,
            ("AAPL", "2026-01-03"): 90.0,
        }
        series = portfolio_value_series_from_trades(
            self.DATES, [trade], 5_000.0, _fetcher(price_map)
        )
        assert series[0].position_value == pytest.approx(500.0)   # 5 * 100
        assert series[1].position_value == pytest.approx(600.0)   # 5 * 120
        assert series[2].position_value == pytest.approx(450.0)   # 5 *  90

    def test_sell_reduces_position(self):
        """A sell trade reduces the holding; subsequent dates reflect the smaller qty."""
        buy = _make_trade("2026-01-01T00:00:00+00:00", "AAPL", "buy", 10, 200)
        sell = _make_trade("2026-01-02T00:00:00+00:00", "AAPL", "sell", 4, 200)
        # cashflow: buy −2000, sell +800 → Σ = −1200
        # starting_cash = current_cash − (−1200)
        current_cash = 9_000.0  # after both trades
        series = portfolio_value_series_from_trades(
            self.DATES, [buy, sell], current_cash, self._const_fetcher({"AAPL": 200.0})
        )
        # Day 1 (2026-01-01): buy applied → 10 shares
        assert series[0].position_value == pytest.approx(2_000.0)   # 10 * 200
        # Day 2 (2026-01-02): sell applied → 6 shares
        assert series[1].position_value == pytest.approx(1_200.0)   # 6 * 200
        # Day 3: same 6 shares (no further trades)
        assert series[2].position_value == pytest.approx(1_200.0)

    def test_none_price_excluded_from_position_value(self):
        """A ticker whose price is None contributes 0 to position_value."""
        trade = _make_trade("2020-01-01T00:00:00+00:00", "AAPL", "buy", 10, 200)
        series = portfolio_value_series_from_trades(
            ["2026-01-01"], [trade], 8_000.0, _fetcher({})  # no prices at all
        )
        assert series[0].position_value == pytest.approx(0.0)
        assert series[0].cash == pytest.approx(8_000.0)

    def test_two_tickers_constant_prices_returns_stable_series(self):
        """Two buys before the window: series is flat at constant prices."""
        buy_aapl = _make_trade("2020-01-01T00:00:00+00:00", "AAPL", "buy", 10, 150)
        buy_msft = _make_trade("2020-01-01T00:00:00+00:00", "MSFT", "buy", 5, 400)
        # cashflow AAPL: −1500, MSFT: −2000 → Σ = −3500
        # starting_cash = 50000 − (−3500) = 53500
        # After trades: cash = 53500 − 1500 − 2000 = 50000
        series = portfolio_value_series_from_trades(
            self.DATES, [buy_aapl, buy_msft], 50_000.0,
            self._const_fetcher({"AAPL": 200.0, "MSFT": 400.0})
        )
        for vp in series:
            assert vp.position_value == pytest.approx(4_000.0)   # 10*200 + 5*400
            assert vp.cash == pytest.approx(50_000.0)
            assert vp.total == pytest.approx(54_000.0)

    def test_empty_dates_returns_empty_list(self):
        """An empty date list always returns an empty list regardless of trades."""
        trade = _make_trade("2020-01-01T00:00:00+00:00", "AAPL", "buy", 10, 200)
        series = portfolio_value_series_from_trades([], [trade], 5_000.0, _fetcher({}))
        assert series == []


# ---------------------------------------------------------------------------
# Task 3 — Regression: realized path differs from old anachronism
# ---------------------------------------------------------------------------


class TestRealizedPathDiffersFromAnachronism:
    """The old constant-holdings projection fabricated a past path.

    This regression test proves that a portfolio whose only trade is recent
    produces a flat baseline on earlier dates (realized path), NOT the
    back-projected holdings value that the old code would have returned.
    """

    def test_early_dates_show_flat_baseline_not_backprojected_holdings(self):
        """Trade on day 3 → days 1 and 2 must have position_value 0 (realized)."""
        dates = ["2026-01-01", "2026-01-02", "2026-01-03"]
        # Only trade: buy 10 AAPL on the last date.
        trade = _make_trade("2026-01-03T00:00:00+00:00", "AAPL", "buy", 10, 200)
        current_cash = 12_000.0  # after the buy: starting_cash = 12000 + 2000 = 14000
        fetcher = _fetcher({
            ("AAPL", "2026-01-01"): 200.0,
            ("AAPL", "2026-01-02"): 200.0,
            ("AAPL", "2026-01-03"): 200.0,
        })

        realized = portfolio_value_series_from_trades(dates, [trade], current_cash, fetcher)
        anachronism = portfolio_value_series(dates, {"AAPL": 10}, current_cash, fetcher)

        # Realized path: first two days have no position (trade not yet happened).
        assert realized[0].position_value == pytest.approx(0.0)
        assert realized[1].position_value == pytest.approx(0.0)
        assert realized[2].position_value == pytest.approx(2_000.0)  # 10 * 200

        # Old anachronism: all three days show 10 * 200 = 2000 (fabricated).
        for vp in anachronism:
            assert vp.position_value == pytest.approx(2_000.0)

        # The two paths differ in composition on the early dates — proving the bug was real.
        # Realized: position_value=0, cash=starting_cash (14000)
        # Anachronism: position_value=2000, cash=current_cash (12000) — fabricated holding
        assert realized[0].position_value != pytest.approx(anachronism[0].position_value)
        assert realized[1].position_value != pytest.approx(anachronism[1].position_value)
        assert realized[0].cash != pytest.approx(anachronism[0].cash)
        # On the last date both paths agree on position_value (trade has occurred).
        assert realized[2].position_value == pytest.approx(anachronism[2].position_value)


# ---------------------------------------------------------------------------
# Test B — Trade dated after the performance window is excluded (point-in-time)
# ---------------------------------------------------------------------------


class TestPostWindowTradeExcluded:
    """A trade dated after the window end must not affect any window point.

    Point-in-time correctness: the reconstruction loop applies only trades whose
    trade_date <= the date being evaluated. A future trade (ts > window end)
    falls outside every window date, so it contributes 0 cashflow and 0
    signed_qty to every point in the window. The as-of-window cash on the last
    point therefore reflects the portfolio state AS OF the window end, not the
    live ledger cash which includes the post-window cashflow.
    """

    DATES = ["2026-06-17", "2026-06-18", "2026-06-19"]

    def test_post_window_trade_excluded_from_all_window_points(self):
        """Trade on 2026-06-20 (after window end 2026-06-19) must not appear."""
        # In-window buy: 5 AAPL @ 200 on 2026-06-17 → cashflow = −1000
        in_window = _make_trade("2026-06-17T09:00:00+00:00", "AAPL", "buy", 5, 200)
        # Post-window buy: 10 MSFT @ 300 on 2026-06-20 → cashflow = −3000
        # If included, starting_cash = current_cash + 1000 + 3000 = current + 4000
        # If excluded,  starting_cash = current_cash + 1000         = current + 1000
        post_window = _make_trade("2026-06-20T09:00:00+00:00", "MSFT", "buy", 10, 300)

        # current_cash is the live balance AFTER both trades have settled.
        # After in-window buy:  cash -= 1000
        # After post-window buy: cash -= 3000
        # Seed current_cash so it is consistent: say starting_cash = 20000
        # → current_cash = 20000 − 1000 − 3000 = 16000
        current_cash = 16_000.0
        # starting_cash when ALL trades included: 16000 + 1000 + 3000 = 20000
        # starting_cash when only in-window:      16000 + 1000        = 17000
        # The post-window trade must be excluded → window points use 17000 as base.

        fetcher = _fetcher({
            ("AAPL", "2026-06-17"): 200.0,
            ("AAPL", "2026-06-18"): 200.0,
            ("AAPL", "2026-06-19"): 200.0,
        })
        series = portfolio_value_series_from_trades(
            self.DATES, [in_window, post_window], current_cash, fetcher
        )

        # All three window dates must show only the in-window AAPL position.
        # MSFT (post-window) must never appear in any point.
        for vp in series:
            # Only AAPL (5 shares @ 200 = 1000) contributes after 2026-06-17.
            assert vp.position_value == pytest.approx(1_000.0), (
                f"Post-window MSFT trade must not add to position_value on {vp.date}"
            )

        # The last window point's cash must be the as-of-window cash (after
        # the in-window buy only), NOT the live cash which also reflects the
        # post-window buy.
        # as-of-window cash at 2026-06-19 = starting_cash (all trades backed out)
        #   + in-window cashflow only
        # = (current_cash − Σ all cashflows) + in-window cashflow
        # = (16000 − (−1000 + −3000)) + (−1000)
        # = (16000 + 4000) − 1000 = 19000
        assert series[-1].cash == pytest.approx(19_000.0), (
            "Last window point cash must be as-of-window cash (19000), "
            "not live ledger cash (16000) which includes the post-window trade"
        )

        # Cross-check: the post-window trade IS reflected in current_cash but
        # must NOT be reconstructed at any window date.
        assert series[-1].cash != pytest.approx(current_cash), (
            "as-of-window cash must differ from live current_cash "
            "when a post-window trade exists"
        )
