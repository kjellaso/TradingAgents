"""Pure rebalance engine — no I/O, no store, no LLM.

This module provides the mathematical core of the portfolio rebalancer:

- ``RATING_WEIGHTS`` — mapping from the 5-tier ``PortfolioRating`` enum to a
  numeric conviction scalar (configurable; defaults to the plan spec values).
- ``compute_targets`` — normalise rating weights to target portfolio fractions,
  honouring a cash buffer and a per-position cap. Special-cases the all-Sell /
  zero-sum situation by returning 100 % cash with no divide-by-zero.
- ``compute_orders`` — compare current weights (from a ledger snapshot) against
  targets, suppress sub-threshold churn, and emit sized orders net of a
  configurable per-trade cost in bps.  Returns a ``RebalancePlan`` that carries
  before/after weights alongside the order list for full auditability.

All functions are pure (no side effects); callers own I/O and persistence.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from tradingagents.agents.schemas import PortfolioRating

# ---------------------------------------------------------------------------
# Rating → conviction weight map
# ---------------------------------------------------------------------------

#: Default conviction weights for the 5-tier rating scale.
#: Buy is the most bullish; Sell contributes zero weight (position → 0).
#: This is a NEW mapping table over the existing ``PortfolioRating`` enum —
#: not a rename of any field on ``PortfolioDecision``.
RATING_WEIGHTS: dict[PortfolioRating, float] = {
    PortfolioRating.BUY: 2.0,
    PortfolioRating.OVERWEIGHT: 1.5,
    PortfolioRating.HOLD: 1.0,
    PortfolioRating.UNDERWEIGHT: 0.5,
    PortfolioRating.SELL: 0.0,
}

# ---------------------------------------------------------------------------
# Data shapes
# ---------------------------------------------------------------------------


@dataclass
class Order:
    """A single rebalance order for one ticker.

    ``qty`` is signed: positive = buy shares, negative = sell shares.
    ``net_value`` is the dollar value of the order after deducting the
    modelled per-trade cost (``cost_bps`` basis points on gross notional).
    A negative ``net_value`` on a sell means cash received minus cost.
    """

    ticker: str
    qty: float           # signed share count (+buy, -sell)
    price: float         # execution price used for sizing
    gross_value: float   # qty * price (signed)
    cost: float          # absolute cost in dollars (always >= 0)
    net_value: float     # gross_value minus cost (signed, net of cost)


@dataclass
class RebalancePlan:
    """Full output of one rebalance computation.

    ``before`` and ``after`` are weight dicts keyed by ticker (0–1 fractions).
    ``cash_before`` and ``cash_after`` are the residual cash fractions.
    ``orders`` is the list of trades to execute (may be empty).
    The weights in ``after`` are computed from ``targets`` minus orders that
    were suppressed by the min-trade threshold — they reflect the actual
    expected state, not just the ideal target.
    """

    before: dict[str, float]       # current weights by ticker
    after: dict[str, float]        # expected weights after orders
    cash_before: float             # current cash fraction
    cash_after: float              # expected cash fraction after orders
    targets: dict[str, float]      # ideal target weights (pre-threshold)
    orders: list[Order] = field(default_factory=list)

# ---------------------------------------------------------------------------
# compute_targets
# ---------------------------------------------------------------------------


def compute_targets(
    ratings: dict[str, PortfolioRating],
    universe: Sequence[str],
    *,
    cash_buffer: float = 0.05,
    max_position_weight: float = 0.25,
    rating_weights: dict[PortfolioRating, float] | None = None,
) -> dict[str, float]:
    """Compute normalised target portfolio weights for each ticker in *universe*.

    Steps
    -----
    1. Look up the conviction weight for each ticker's rating (using
       ``rating_weights`` if supplied, else ``RATING_WEIGHTS``).
    2. Sum the raw weights across the universe.
    3. **Special case:** if the sum is zero (all ratings are Sell, or the
       universe is empty) return a dict of zeros — the portfolio should be
       100 % cash.  This avoids a divide-by-zero and makes the caller's
       cash position explicit.
    4. Normalise to ``(1 - cash_buffer)`` so the invested fraction never
       exceeds the non-cash budget.
    5. Apply ``max_position_weight`` cap per ticker.  After capping, the
       freed weight is *not* redistributed (keeping the function a single
       pass); the remainder implicitly becomes additional cash.

    Parameters
    ----------
    ratings:
        Mapping from ticker → ``PortfolioRating``.  Tickers not present in
        *universe* are ignored; universe tickers missing from *ratings*
        default to Hold.
    universe:
        Ordered list of tickers to include.  May be a superset of *ratings*.
    cash_buffer:
        Fraction of portfolio to keep as cash (default 0.05 = 5 %).
    max_position_weight:
        Hard cap on any single position's weight (default 0.25 = 25 %).
    rating_weights:
        Optional override for the conviction weight map.  Defaults to the
        module-level ``RATING_WEIGHTS``.

    Returns
    -------
    dict[str, float]
        Target weight per ticker (0–1).  Sum ≤ (1 − cash_buffer).
        Returns all-zeros on the all-Sell / empty special case.
    """
    weights = rating_weights if rating_weights is not None else RATING_WEIGHTS
    investable = 1.0 - cash_buffer

    # Step 1: raw conviction per ticker
    raw: dict[str, float] = {}
    for ticker in universe:
        rating = ratings.get(ticker, PortfolioRating.HOLD)
        raw[ticker] = weights.get(rating, 0.0)

    # Step 2/3: sum and special-case zero
    total = sum(raw.values())
    if total == 0.0:
        return dict.fromkeys(universe, 0.0)

    # Step 4: normalise to investable budget
    normalised = {ticker: (w / total) * investable for ticker, w in raw.items()}

    # Step 5: cap each position
    targets: dict[str, float] = {}
    for ticker, w in normalised.items():
        targets[ticker] = min(w, max_position_weight)

    return targets


# ---------------------------------------------------------------------------
# compute_orders
# ---------------------------------------------------------------------------


def compute_orders(
    ledger_snapshot: dict[str, float],
    targets: dict[str, float],
    prices: dict[str, float],
    total_value: float,
    *,
    min_trade_pct: float = 0.02,
    cost_bps: float = 10.0,
) -> RebalancePlan:
    """Compute rebalance orders from a ledger snapshot and target weights.

    Parameters
    ----------
    ledger_snapshot:
        Current portfolio weights by ticker (0–1 fractions, sum + cash = 1).
        Tickers not present are assumed to have weight 0.
    targets:
        Ideal target weights by ticker, as produced by ``compute_targets``.
    prices:
        Current market price per share for each ticker.
    total_value:
        Total portfolio value in dollars (positions + cash), used to convert
        weight-changes into share quantities.
    min_trade_pct:
        Minimum drift (|target − current|) required to emit an order
        (anti-churn threshold, default 0.02 = 2 %).  Smaller drifts are
        silently suppressed; the "after" weight for those tickers stays at
        the *current* weight, not the target.
    cost_bps:
        Per-trade cost in basis points applied to gross notional.
        ``cost = |gross_value| * cost_bps / 10_000``.  The ``net_value``
        on ``Order`` reflects this deduction so paper P&L is not optimistic.

    Returns
    -------
    RebalancePlan
        ``before`` — current weights snapshot.
        ``after``  — expected weights after the emitted orders (suppressed
                     tickers retain their before weight).
        ``targets`` — the ideal target weights passed in.
        ``orders``  — list of ``Order`` objects (may be empty).

    Notes
    -----
    * The union of ``ledger_snapshot`` and ``targets`` keys forms the full
      ticker universe so that positions being *exited* (target = 0) are
      included automatically.
    * ``cash_before`` = 1 − sum(before weights); similarly for ``cash_after``.
    * All arithmetic is done in weight space; qty is derived at the end so
      the rounding to share counts is localised.
    """
    # Build the full ticker universe
    all_tickers = set(ledger_snapshot) | set(targets)

    before: dict[str, float] = {t: ledger_snapshot.get(t, 0.0) for t in all_tickers}
    after: dict[str, float] = dict(before)  # start from current; update per order
    orders: list[Order] = []

    for ticker in sorted(all_tickers):
        current_w = before.get(ticker, 0.0)
        target_w = targets.get(ticker, 0.0)
        drift = target_w - current_w

        if abs(drift) < min_trade_pct:
            # Sub-threshold: suppress the trade; after-weight stays at current
            continue

        price = prices.get(ticker)
        if price is None or price <= 0.0:
            # Cannot size an order without a valid price; skip
            continue

        # Dollar change and share quantity (signed)
        gross_value = drift * total_value          # positive = buy, negative = sell
        qty = gross_value / price                  # signed share count
        cost = abs(gross_value) * cost_bps / 10_000
        net_value = gross_value - cost if gross_value >= 0 else gross_value + cost

        orders.append(Order(
            ticker=ticker,
            qty=qty,
            price=price,
            gross_value=gross_value,
            cost=cost,
            net_value=net_value,
        ))

        # Update the after-weight to reflect this order
        after[ticker] = target_w

    cash_before = max(0.0, 1.0 - sum(before.values()))
    cash_after = max(0.0, 1.0 - sum(after.values()))

    return RebalancePlan(
        before=before,
        after=after,
        cash_before=cash_before,
        cash_after=cash_after,
        targets=dict(targets),
        orders=orders,
    )
