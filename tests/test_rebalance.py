"""Exact-value tests for the pure rebalance engine (app/rebalance.py).

Covers:
- AC5: compute_targets — cap+buffer interaction, Sell→0, all-Sell→100% cash,
        no divide-by-zero.
- AC6: compute_orders — sub-threshold drift suppressed, above-threshold order
        is correctly signed/sized net of cost, before/after weight consistency.
"""

from __future__ import annotations

import pytest

from app.rebalance import (
    RATING_WEIGHTS,
    RebalancePlan,
    compute_orders,
    compute_targets,
)
from tradingagents.agents.schemas import PortfolioRating as PR

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def approx(v: float, rel: float = 1e-9) -> pytest.ApproxBase:
    return pytest.approx(v, rel=rel)


# ---------------------------------------------------------------------------
# AC5 — compute_targets
# ---------------------------------------------------------------------------


class TestComputeTargets:
    """AC5: normalisation, cap, buffer, Sell→0, all-Sell→cash, no zero-div."""

    def test_sell_ticker_gets_zero_weight(self):
        """A Sell-rated ticker contributes 0 weight and is excluded from allocation."""
        ratings = {
            "AAPL": PR.BUY,
            "MSFT": PR.SELL,
        }
        universe = ["AAPL", "MSFT"]
        targets = compute_targets(ratings, universe, cash_buffer=0.0, max_position_weight=1.0)

        assert targets["MSFT"] == 0.0
        # All investable weight goes to AAPL
        assert targets["AAPL"] == approx(1.0)

    def test_cash_buffer_reduces_total_invested(self):
        """Total invested weight must be ≤ (1 − cash_buffer)."""
        ratings = {"AAPL": PR.BUY, "MSFT": PR.BUY, "GOOG": PR.BUY}
        universe = list(ratings)
        targets = compute_targets(ratings, universe, cash_buffer=0.05, max_position_weight=1.0)

        assert sum(targets.values()) == approx(0.95)

    def test_max_position_weight_cap(self):
        """No single ticker weight exceeds max_position_weight."""
        ratings = {"AAPL": PR.BUY}
        universe = ["AAPL"]
        targets = compute_targets(
            ratings, universe, cash_buffer=0.0, max_position_weight=0.25
        )

        assert targets["AAPL"] <= 0.25 + 1e-12

    def test_cap_and_buffer_together(self):
        """Cap and buffer must both be honoured simultaneously.

        Setup: 1 ticker rated Buy, cash_buffer=0.10, max_position_weight=0.20.
        Raw normalised weight would be 0.90 (after buffer), but cap clips it to 0.20.
        The uncapped remainder (0.70) becomes additional cash, not redistributed.
        """
        ratings = {"AAPL": PR.BUY}
        universe = ["AAPL"]
        targets = compute_targets(
            ratings, universe, cash_buffer=0.10, max_position_weight=0.20
        )

        # Cap enforced at 0.20 (not 0.90)
        assert targets["AAPL"] == approx(0.20)
        # Buffer also enforced: weight <= (1 - 0.10)
        assert targets["AAPL"] <= (1.0 - 0.10) + 1e-12

    def test_cap_and_buffer_multi_ticker(self):
        """With 3 tickers (Buy, Hold, Sell), cap and buffer both bind.

        Buy weight=2.0, Hold=1.0, Sell=0.0; total raw=3.0; investable=0.95.
        Normalised: Buy=2/3*0.95≈0.6333, Hold=1/3*0.95≈0.3167, Sell=0.
        Cap=0.25 clips Buy to 0.25; Hold (0.3167) is also clipped to 0.25.
        Sell stays 0.
        """
        ratings = {"AAPL": PR.BUY, "MSFT": PR.HOLD, "GOOG": PR.SELL}
        universe = ["AAPL", "MSFT", "GOOG"]
        targets = compute_targets(
            ratings, universe, cash_buffer=0.05, max_position_weight=0.25
        )

        assert targets["GOOG"] == 0.0
        assert targets["AAPL"] == approx(0.25)
        assert targets["MSFT"] == approx(0.25)
        # Both weights are capped; total is 0.50 (well within the 0.95 investable budget)
        assert sum(targets.values()) == approx(0.50)

    def test_all_sell_returns_all_zeros_no_divide_by_zero(self):
        """all-Sell universe → all zero weights (100% cash), no ZeroDivisionError."""
        ratings = {"AAPL": PR.SELL, "MSFT": PR.SELL, "GOOG": PR.SELL}
        universe = list(ratings)
        targets = compute_targets(ratings, universe)

        assert all(w == 0.0 for w in targets.values())
        assert set(targets.keys()) == set(universe)

    def test_empty_universe_no_divide_by_zero(self):
        """Empty universe → empty dict, no ZeroDivisionError."""
        targets = compute_targets({}, [])
        assert targets == {}

    def test_missing_rating_defaults_to_hold(self):
        """Tickers absent from ratings default to Hold conviction."""
        universe = ["AAPL", "UNKNOWN"]
        ratings = {"AAPL": PR.HOLD}
        # Both default to Hold (weight 1.0) → equal split
        targets = compute_targets(
            ratings, universe, cash_buffer=0.0, max_position_weight=1.0
        )
        assert targets["AAPL"] == approx(0.5)
        assert targets["UNKNOWN"] == approx(0.5)

    def test_custom_rating_weights_override(self):
        """custom rating_weights kwarg overrides the module-level RATING_WEIGHTS."""
        custom = {PR.BUY: 10.0, PR.OVERWEIGHT: 0.0, PR.HOLD: 0.0,
                  PR.UNDERWEIGHT: 0.0, PR.SELL: 0.0}
        ratings = {"AAPL": PR.BUY, "MSFT": PR.HOLD}
        universe = ["AAPL", "MSFT"]
        targets = compute_targets(
            ratings, universe, cash_buffer=0.0, max_position_weight=1.0,
            rating_weights=custom,
        )
        # MSFT gets weight 0 (Hold→0 in custom map), all weight goes to AAPL
        assert targets["AAPL"] == approx(1.0)
        assert targets["MSFT"] == approx(0.0)

    def test_sum_never_exceeds_investable(self):
        """Regardless of cap redistribution, sum(targets) ≤ (1 − cash_buffer)."""
        ratings = {
            "A": PR.BUY,
            "B": PR.OVERWEIGHT,
            "C": PR.HOLD,
            "D": PR.UNDERWEIGHT,
            "E": PR.SELL,
        }
        universe = list(ratings)
        cash_buffer = 0.07
        targets = compute_targets(
            ratings, universe, cash_buffer=cash_buffer, max_position_weight=0.20
        )
        assert sum(targets.values()) <= (1.0 - cash_buffer) + 1e-12


# ---------------------------------------------------------------------------
# AC6 — compute_orders
# ---------------------------------------------------------------------------


class TestComputeOrders:
    """AC6: sub-threshold suppression, signed/sized orders net of cost, consistency."""

    # Shared fixture values
    TOTAL = 100_000.0
    PRICES = {"AAPL": 150.0, "MSFT": 300.0, "GOOG": 100.0}

    def _plan(
        self,
        ledger: dict[str, float],
        targets: dict[str, float],
        prices: dict[str, float] | None = None,
        total: float | None = None,
        min_trade_pct: float = 0.02,
        cost_bps: float = 10.0,
    ) -> RebalancePlan:
        return compute_orders(
            ledger,
            targets,
            prices if prices is not None else self.PRICES,
            total if total is not None else self.TOTAL,
            min_trade_pct=min_trade_pct,
            cost_bps=cost_bps,
        )

    # --- sub-threshold suppression ---

    def test_sub_threshold_drift_produces_no_order(self):
        """Drift below min_trade_pct does not produce an order."""
        ledger = {"AAPL": 0.30}
        targets = {"AAPL": 0.31}  # drift = 0.01, below default 0.02

        plan = self._plan(ledger, targets)

        assert plan.orders == []
        # After-weight stays at current (not moved to target)
        assert plan.after["AAPL"] == approx(0.30)

    def test_exactly_at_threshold_produces_order(self):
        """Drift equal to min_trade_pct does produce an order (skip only when strictly less)."""
        ledger = {"AAPL": 0.30}
        targets = {"AAPL": 0.32}  # drift = 0.02 exactly equals threshold

        plan = self._plan(ledger, targets, min_trade_pct=0.02)

        # The skip condition is abs(drift) < min_trade_pct; equal-to-threshold is not skipped.
        assert len(plan.orders) == 1
        assert plan.orders[0].ticker == "AAPL"

    def test_above_threshold_produces_order(self):
        """Drift strictly above min_trade_pct produces an order."""
        ledger = {"AAPL": 0.30}
        targets = {"AAPL": 0.33}  # drift = 0.03 > 0.02

        plan = self._plan(ledger, targets)

        assert len(plan.orders) == 1
        order = plan.orders[0]
        assert order.ticker == "AAPL"

    # --- sign and sizing ---

    def test_buy_order_is_positive_qty(self):
        """Increasing a position produces a positive (buy) order."""
        ledger = {"AAPL": 0.20}
        targets = {"AAPL": 0.30}  # drift +0.10

        plan = self._plan(ledger, targets)

        order = plan.orders[0]
        assert order.qty > 0
        assert order.gross_value > 0

    def test_sell_order_is_negative_qty(self):
        """Reducing a position produces a negative (sell) order."""
        ledger = {"AAPL": 0.30}
        targets = {"AAPL": 0.20}  # drift −0.10

        plan = self._plan(ledger, targets)

        order = plan.orders[0]
        assert order.qty < 0
        assert order.gross_value < 0

    def test_order_size_exact_value(self):
        """qty and gross_value are computed exactly from drift * total / price."""
        ledger = {"AAPL": 0.20}
        targets = {"AAPL": 0.30}  # drift = 0.10
        total = 100_000.0
        price = 150.0

        plan = self._plan(ledger, targets, prices={"AAPL": price}, total=total)

        order = plan.orders[0]
        expected_gross = 0.10 * total          # 10 000.0
        expected_qty = expected_gross / price  # 66.666...
        assert order.gross_value == approx(expected_gross)
        assert order.qty == approx(expected_qty)

    # --- cost deduction ---

    def test_buy_net_value_deducts_cost(self):
        """net_value on a buy = gross_value − cost (cost_bps on gross notional)."""
        ledger = {"AAPL": 0.20}
        targets = {"AAPL": 0.30}
        total = 100_000.0
        cost_bps = 10.0

        plan = self._plan(ledger, targets, total=total, cost_bps=cost_bps)

        order = plan.orders[0]
        expected_gross = 0.10 * total          # 10 000.0
        expected_cost = expected_gross * cost_bps / 10_000  # 10.0
        expected_net = expected_gross - expected_cost

        assert order.cost == approx(expected_cost)
        assert order.net_value == approx(expected_net)

    def test_sell_net_value_deducts_cost(self):
        """net_value on a sell = gross_value + cost (cost is subtracted from proceeds)."""
        ledger = {"AAPL": 0.30}
        targets = {"AAPL": 0.20}  # drift −0.10 → sell
        total = 100_000.0
        cost_bps = 10.0

        plan = self._plan(ledger, targets, total=total, cost_bps=cost_bps)

        order = plan.orders[0]
        expected_gross = -0.10 * total         # −10 000.0
        expected_cost = abs(expected_gross) * cost_bps / 10_000  # 10.0
        expected_net = expected_gross + expected_cost  # less proceeds due to cost

        assert order.cost == approx(expected_cost)
        assert order.cost >= 0
        assert order.net_value == approx(expected_net)

    def test_zero_cost_bps_net_equals_gross(self):
        """With cost_bps=0, net_value == gross_value exactly."""
        ledger = {"AAPL": 0.20}
        targets = {"AAPL": 0.30}

        plan = self._plan(ledger, targets, cost_bps=0.0)

        order = plan.orders[0]
        assert order.net_value == approx(order.gross_value)
        assert order.cost == approx(0.0)

    # --- before/after consistency ---

    def test_before_reflects_ledger_snapshot(self):
        """plan.before exactly mirrors the ledger_snapshot input."""
        ledger = {"AAPL": 0.25, "MSFT": 0.15}
        targets = {"AAPL": 0.35, "MSFT": 0.20}  # both above threshold

        plan = self._plan(ledger, targets)

        assert plan.before["AAPL"] == approx(0.25)
        assert plan.before["MSFT"] == approx(0.15)

    def test_after_moves_to_target_for_executed_orders(self):
        """Tickers with executed orders have after-weight == target weight."""
        ledger = {"AAPL": 0.20}
        targets = {"AAPL": 0.30}  # drift 0.10 > threshold

        plan = self._plan(ledger, targets)

        assert plan.after["AAPL"] == approx(0.30)

    def test_after_stays_at_before_for_suppressed_tickers(self):
        """Tickers with suppressed drifts retain before-weight in after."""
        ledger = {"AAPL": 0.30, "MSFT": 0.20}
        targets = {"AAPL": 0.31, "MSFT": 0.40}  # AAPL sub-threshold, MSFT above

        plan = self._plan(ledger, targets)

        assert plan.after["AAPL"] == approx(0.30)   # suppressed: unchanged
        assert plan.after["MSFT"] == approx(0.40)   # executed: moved to target

    def test_cash_before_and_after_computed_correctly(self):
        """cash_before = 1 − sum(before); cash_after = 1 − sum(after)."""
        ledger = {"AAPL": 0.30, "MSFT": 0.20}   # sum=0.50, cash=0.50
        targets = {"AAPL": 0.40, "MSFT": 0.30}  # both above threshold

        plan = self._plan(ledger, targets)

        assert plan.cash_before == approx(0.50)
        assert plan.cash_after == approx(1.0 - 0.40 - 0.30)

    def test_exit_position_ticker_included_via_ledger(self):
        """A ticker in ledger but not in targets is treated as target=0."""
        ledger = {"AAPL": 0.30}
        targets = {}  # exiting AAPL entirely (drift = −0.30 > threshold)

        plan = self._plan(ledger, targets, min_trade_pct=0.02)

        assert len(plan.orders) == 1
        order = plan.orders[0]
        assert order.ticker == "AAPL"
        assert order.qty < 0     # sell

    def test_plan_targets_field_equals_input_targets(self):
        """RebalancePlan.targets stores the input targets unchanged."""
        ledger = {"AAPL": 0.20}
        targets = {"AAPL": 0.30}

        plan = self._plan(ledger, targets)

        assert plan.targets == {"AAPL": approx(0.30)}

    def test_multiple_orders_all_consistent(self):
        """Multi-ticker plan: before + after + orders all internally consistent."""
        ledger = {"AAPL": 0.20, "MSFT": 0.30, "GOOG": 0.10}
        targets = {"AAPL": 0.30, "MSFT": 0.10, "GOOG": 0.15}
        # drifts: AAPL=+0.10, MSFT=−0.20, GOOG=+0.05 (sub-threshold if min=0.06)
        plan = self._plan(ledger, targets, min_trade_pct=0.06)

        executed = {o.ticker for o in plan.orders}
        assert "AAPL" in executed   # drift 0.10 > 0.06
        assert "MSFT" in executed   # drift 0.20 > 0.06
        assert "GOOG" not in executed  # drift 0.05 < 0.06

        # After-weights for executed tickers match targets
        assert plan.after["AAPL"] == approx(0.30)
        assert plan.after["MSFT"] == approx(0.10)
        # After-weight for suppressed ticker stays at before
        assert plan.after["GOOG"] == approx(0.10)

        # Before-weights unchanged from ledger
        assert plan.before == {
            "AAPL": approx(0.20),
            "MSFT": approx(0.30),
            "GOOG": approx(0.10),
        }

    # --- RATING_WEIGHTS map integrity ---

    def test_rating_weights_covers_all_five_tiers(self):
        """RATING_WEIGHTS has an entry for every PortfolioRating member."""
        for rating in PR:
            assert rating in RATING_WEIGHTS, f"Missing entry for {rating}"

    def test_rating_weights_values(self):
        """RATING_WEIGHTS default values match the plan spec exactly."""
        assert RATING_WEIGHTS[PR.BUY] == 2.0
        assert RATING_WEIGHTS[PR.OVERWEIGHT] == 1.5
        assert RATING_WEIGHTS[PR.HOLD] == 1.0
        assert RATING_WEIGHTS[PR.UNDERWEIGHT] == 0.5
        assert RATING_WEIGHTS[PR.SELL] == 0.0

    def test_sell_rating_weight_is_zero(self):
        """Sell conviction weight is 0 — Sell-rated tickers contribute nothing."""
        assert RATING_WEIGHTS[PR.SELL] == 0.0
