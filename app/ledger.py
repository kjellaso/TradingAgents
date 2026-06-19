"""Paper portfolio ledger over the shared SQLite DB.

Responsibility: read positions/cash and mutate them.  This is the
*single ledger-mutator* — only ``apply_orders`` (called by
``rebalance_apply``) writes to ``positions``, ``trades``, and
``ledger_meta``.  Every mutation happens inside one ``BEGIN IMMEDIATE``
transaction so a mid-apply crash leaves the ledger unchanged (AC4).

Public surface
--------------
``Ledger(db_path)``       — open/create the DB, initialise cash if empty.
``Ledger.snapshot()``     — current positions, cash, total value (read-only).
``Ledger.mark_to_market`` — compute per-holding value/weight/P&L from prices.
``Ledger.apply_orders``   — atomically apply a list of
                            :class:`~app.rebalance.Order` objects.
``Ledger.weights``        — current position weights (helper for
                            ``compute_orders``).

No LLM clients are imported — this module is on the no-LLM side of the
system and must stay there.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.rebalance import Order
from app.sqlite_store import DEFAULT_DB_PATH, connect

__all__ = [
    "Ledger",
    "LedgerSnapshot",
    "Holding",
    "MarkToMarketResult",
]

#: Default paper portfolio cash balance (100 000 USD).
DEFAULT_INITIAL_CASH: float = 100_000.0

# A price fetcher takes (ticker, as_of_date) and returns the close price or None.
PriceFetcher = Callable[[str, str], "float | None"]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_iso() -> str:
    return datetime.now(timezone.utc).date().isoformat()


# ---------------------------------------------------------------------------
# Data shapes (read-only views)
# ---------------------------------------------------------------------------


@dataclass
class Holding:
    """One position as of the last mark-to-market."""

    ticker: str
    qty: float          # share count
    cost_basis: float   # total cost paid (dollars)
    price: float        # current mark price
    value: float        # qty * price
    weight: float       # value / total_value (0–1)
    unrealized_pnl: float  # value − cost_basis


@dataclass
class LedgerSnapshot:
    """Point-in-time view of positions + cash, without current prices."""

    positions: dict[str, tuple[float, float]]  # ticker → (qty, cost_basis)
    cash: float
    total_value: float  # sum of (qty * cost_basis per share) + cash; updated by apply_orders


@dataclass
class MarkToMarketResult:
    """Full portfolio view after marking every position to current prices."""

    holdings: list[Holding]
    cash: float
    total_value: float          # sum(holding.value) + cash
    weights: dict[str, float]   # ticker → weight (0–1)
    cash_weight: float          # cash / total_value


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


class Ledger:
    """Paper portfolio ledger backed by the shared SQLite DB.

    Parameters
    ----------
    db_path:
        Path to the SQLite DB (default :data:`~app.sqlite_store.DEFAULT_DB_PATH`).
    initial_cash:
        Seed cash balance written on first open when ``ledger_meta`` is empty
        (default :data:`DEFAULT_INITIAL_CASH`).
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        initial_cash: float = DEFAULT_INITIAL_CASH,
    ) -> None:
        self._path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self._conn = connect(self._path)
        self._ensure_cash(initial_cash)

    # -- helpers ---------------------------------------------------------------

    def close(self) -> None:
        """Close the underlying DB connection."""
        self._conn.close()

    def _ensure_cash(self, initial_cash: float) -> None:
        """Seed ledger_meta with initial_cash if no row exists yet."""
        existing = self._conn.execute(
            "SELECT id FROM ledger_meta WHERE id=1"
        ).fetchone()
        if existing is None:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT OR IGNORE INTO ledger_meta (id, cash, updated_at) VALUES (1, ?, ?)",
                    (initial_cash, _utcnow_iso()),
                )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    # -- read helpers ----------------------------------------------------------

    def _cash(self) -> float:
        row = self._conn.execute(
            "SELECT cash FROM ledger_meta WHERE id=1"
        ).fetchone()
        return float(row["cash"]) if row else 0.0

    def _positions(self) -> dict[str, tuple[float, float]]:
        """Return {ticker: (qty, cost_basis)} for all non-zero positions."""
        rows = self._conn.execute(
            "SELECT ticker, qty, cost_basis FROM positions WHERE qty != 0"
        ).fetchall()
        return {r["ticker"]: (float(r["qty"]), float(r["cost_basis"])) for r in rows}

    # -- public API ------------------------------------------------------------

    def snapshot(self) -> LedgerSnapshot:
        """Return a point-in-time view of positions and cash.

        ``total_value`` is the book-value total (cost_basis * qty for each
        position + cash).  Use :meth:`mark_to_market` for market-price-based
        totals.
        """
        positions = self._positions()
        cash = self._cash()
        # cost_basis is the total dollar cost, not per-share; just sum it.
        book_value = sum(cb for _, cb in positions.values())
        total_value = book_value + cash
        return LedgerSnapshot(
            positions=positions,
            cash=cash,
            total_value=total_value,
        )

    def weights(self, prices: dict[str, float]) -> dict[str, float]:
        """Return current position weights using supplied prices.

        Weight = (qty * price) / total_portfolio_value.  Positions with no
        price entry are excluded from the weight calculation (treated as 0).
        """
        positions = self._positions()
        cash = self._cash()
        values = {
            ticker: qty * prices[ticker]
            for ticker, (qty, _) in positions.items()
            if ticker in prices and prices[ticker] > 0
        }
        total = sum(values.values()) + cash
        if total <= 0:
            return {}
        return {ticker: v / total for ticker, v in values.items()}

    def mark_to_market(
        self,
        price_fetcher: PriceFetcher | None = None,
        as_of: str | None = None,
    ) -> MarkToMarketResult:
        """Compute per-holding value, weight, and unrealized P&L.

        ``price_fetcher`` must accept ``(ticker, as_of_date) → float | None``.
        When *None* the module-level :func:`~app.triggers.default_price_fetcher`
        is used — a lazy yfinance wrapper that is fully offline-mockable in tests.

        Positions whose price cannot be fetched are excluded from
        ``total_value`` so the weight denominator is always well-defined.
        """
        if price_fetcher is None:
            from app.triggers import default_price_fetcher as _pf  # lazy import

            price_fetcher = _pf

        today = as_of or _today_iso()
        positions = self._positions()
        cash = self._cash()

        holdings: list[Holding] = []
        total_position_value = 0.0

        for ticker, (qty, cost_basis) in positions.items():
            price = price_fetcher(ticker, today)
            if price is None or price <= 0:
                continue
            value = qty * price
            total_position_value += value
            holdings.append(
                Holding(
                    ticker=ticker,
                    qty=qty,
                    cost_basis=cost_basis,
                    price=price,
                    value=value,
                    weight=0.0,  # filled after we know total
                    unrealized_pnl=value - cost_basis,
                )
            )

        total_value = total_position_value + cash
        if total_value > 0:
            for h in holdings:
                h.weight = h.value / total_value
            cash_weight = cash / total_value
        else:
            cash_weight = 1.0

        return MarkToMarketResult(
            holdings=holdings,
            cash=cash,
            total_value=total_value,
            weights={h.ticker: h.weight for h in holdings},
            cash_weight=cash_weight,
        )

    def apply_orders(self, orders: list[Order]) -> None:
        """Apply a list of :class:`~app.rebalance.Order` objects atomically.

        All position updates, cash adjustments, and trade records are written
        inside a single ``BEGIN IMMEDIATE`` transaction.  A crash or exception
        at any point causes a full rollback — the ledger is left exactly as it
        was before the call (AC4).

        **Single-writer invariant:** this method is the *only* place in the
        system that mutates ``positions``, ``trades``, and ``ledger_meta``.
        It must only be called from ``rebalance_apply``.

        Cost accounting
        ---------------
        * Buy: cash decreases by ``order.gross_value + order.cost``
          (we pay the shares + pay the transaction fee).
        * Sell: cash increases by ``|order.gross_value| − order.cost``
          (we receive proceeds minus transaction fee).
        * ``cost_basis`` for a position is the running total dollars paid for
          currently-held shares (FIFO average for simplicity):
          - Buy: cost_basis += gross_value (the price paid for the new shares)
          - Sell: cost_basis -= (sold_qty / total_qty_before) * cost_basis_before
        """
        if not orders:
            return

        ts = _utcnow_iso()

        def _do(conn: sqlite3.Connection) -> None:
            for order in orders:
                # Fetch current position (may not exist yet).
                row = conn.execute(
                    "SELECT qty, cost_basis FROM positions WHERE ticker=?",
                    (order.ticker,),
                ).fetchone()
                cur_qty: float = float(row["qty"]) if row else 0.0
                cur_cb: float = float(row["cost_basis"]) if row else 0.0

                side = "buy" if order.qty >= 0 else "sell"
                abs_qty = abs(order.qty)

                if side == "buy":
                    new_qty = cur_qty + abs_qty
                    # cost_basis grows by gross_value (dollars paid for shares)
                    new_cb = cur_cb + abs(order.gross_value)
                    # Cash decreases by gross_value + transaction cost
                    cash_delta = -(abs(order.gross_value) + order.cost)
                else:
                    new_qty = cur_qty - abs_qty
                    # Proportional reduction of cost_basis
                    if cur_qty > 0:
                        sold_fraction = abs_qty / cur_qty
                        new_cb = cur_cb * (1.0 - sold_fraction)
                    else:
                        new_cb = 0.0
                    # Cash increases by |gross_value| minus transaction cost
                    cash_delta = abs(order.gross_value) - order.cost

                # Upsert position row
                conn.execute(
                    """
                    INSERT INTO positions (ticker, qty, cost_basis)
                    VALUES (?, ?, ?)
                    ON CONFLICT(ticker) DO UPDATE SET
                        qty        = excluded.qty,
                        cost_basis = excluded.cost_basis
                    """,
                    (order.ticker, new_qty, max(0.0, new_cb)),
                )

                # Append trade record
                conn.execute(
                    """
                    INSERT INTO trades (ts, ticker, side, qty, price, cost)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (ts, order.ticker, side, abs_qty, order.price, order.cost),
                )

                # Update cash
                conn.execute(
                    """
                    UPDATE ledger_meta
                    SET cash = cash + ?, updated_at = ?
                    WHERE id = 1
                    """,
                    (cash_delta, ts),
                )

        # Run everything inside one transaction.
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            _do(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def list_trades(self) -> list[dict[str, Any]]:
        """Return all trade records, oldest first."""
        rows = self._conn.execute(
            "SELECT id, ts, ticker, side, qty, price, cost FROM trades ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
