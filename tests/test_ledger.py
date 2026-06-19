"""Exact-value tests for the portfolio ledger (app/ledger.py).

Covers AC4:
- mid-apply crash leaves ledger unchanged (rollback, no trades-without-ledger split)
- apply buy then sell → correct qty / cash / cost basis
- mark_to_market with mocked prices → exact per-holding weight / value / unrealized P&L
- no LLM import
"""

from __future__ import annotations

import sqlite3

import pytest

from app.ledger import DEFAULT_INITIAL_CASH, Ledger
from app.rebalance import Order
from app.sqlite_store import SqliteStore  # noqa: F401 (used in fixtures)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_path(tmp_path):
    """An isolated temp DB path — never touches ~/.tradingagents/tradingagents.db."""
    return tmp_path / "test_ledger.db"


@pytest.fixture()
def ledger(db_path):
    """A fresh Ledger against a temp DB; closed after each test."""
    store = SqliteStore(db_path=db_path)  # creates schema
    store.close()
    lg = Ledger(db_path=db_path)
    yield lg
    lg.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _order(ticker, qty, price, cost_bps=10.0):
    """Build a minimal Order for testing."""
    gross = qty * price
    cost = abs(gross) * cost_bps / 10_000
    net = gross - cost if gross >= 0 else gross + cost
    return Order(
        ticker=ticker,
        qty=qty,
        price=price,
        gross_value=gross,
        cost=cost,
        net_value=net,
    )


def _count_trades(db_path):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    n = conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]
    conn.close()
    return n


def _get_cash(db_path):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT cash FROM ledger_meta WHERE id=1").fetchone()
    conn.close()
    return float(row["cash"]) if row else None


def _get_position(db_path, ticker):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT qty, cost_basis FROM positions WHERE ticker=?", (ticker,)
    ).fetchone()
    conn.close()
    return (float(row["qty"]), float(row["cost_basis"])) if row else None


# ---------------------------------------------------------------------------
# Initialisation
# ---------------------------------------------------------------------------


class TestInit:
    def test_default_cash_seeded(self, db_path):
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path)
        snap = lg.snapshot()
        lg.close()
        assert snap.cash == pytest.approx(DEFAULT_INITIAL_CASH)

    def test_custom_initial_cash(self, db_path):
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=50_000.0)
        snap = lg.snapshot()
        lg.close()
        assert snap.cash == pytest.approx(50_000.0)

    def test_reopen_does_not_reset_cash(self, db_path):
        """Opening an existing DB a second time must not overwrite cash."""
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)
        # Drain some cash by applying a buy order
        order = _order("AAPL", 10.0, 100.0)
        lg.apply_orders([order])
        cash_after = lg.snapshot().cash
        lg.close()

        # Reopen — cash must not be reset to 100k
        lg2 = Ledger(db_path=db_path, initial_cash=100_000.0)
        assert lg2.snapshot().cash == pytest.approx(cash_after)
        lg2.close()


# ---------------------------------------------------------------------------
# AC4a — atomicity / rollback
# ---------------------------------------------------------------------------


class TestAtomicity:
    def test_mid_apply_crash_rollback_positions(self, db_path):
        """An exception mid-apply leaves positions unchanged (full rollback)."""
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)

        cash_before = lg.snapshot().cash
        trades_before = _count_trades(db_path)

        # A bogus order with a None price field raises inside _do, forcing rollback.
        bad_orders = [
            Order(
                ticker="AAPL",
                qty=10.0,
                price=None,      # will cause TypeError inside the INSERT
                gross_value=1500.0,
                cost=1.5,
                net_value=1498.5,
            ),
        ]
        with pytest.raises((TypeError, sqlite3.InterfaceError, sqlite3.IntegrityError)):
            lg.apply_orders(bad_orders)

        # Cash unchanged
        assert lg.snapshot().cash == pytest.approx(cash_before)
        # No trade rows inserted
        assert _count_trades(db_path) == trades_before
        # No position rows inserted
        assert _get_position(db_path, "AAPL") is None

        lg.close()

    def test_partial_batch_crash_rollback(self, db_path):
        """A crash after the first order in a multi-order batch rolls back all."""
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=200_000.0)

        good_order = _order("AAPL", 10.0, 150.0)
        bad_order = Order(
            ticker="MSFT",
            qty=5.0,
            price=None,  # will raise
            gross_value=1500.0,
            cost=1.5,
            net_value=1498.5,
        )

        cash_before = lg.snapshot().cash

        with pytest.raises((TypeError, sqlite3.InterfaceError, sqlite3.IntegrityError)):
            lg.apply_orders([good_order, bad_order])

        # AAPL position must not exist (entire txn rolled back)
        assert _get_position(db_path, "AAPL") is None
        assert _count_trades(db_path) == 0
        assert lg.snapshot().cash == pytest.approx(cash_before)

        lg.close()

    def test_no_trades_without_ledger_update(self, db_path):
        """Successful apply: trades and ledger_meta updated in the same txn.

        This verifies the 'no trades-without-ledger split' invariant: after a
        successful apply there is a trade row AND the cash balance has moved.
        """
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)

        order = _order("AAPL", 10.0, 150.0)
        lg.apply_orders([order])

        # Trade row exists
        assert _count_trades(db_path) == 1
        # Cash has moved
        assert lg.snapshot().cash < 100_000.0

        lg.close()


# ---------------------------------------------------------------------------
# AC4b — buy then sell → correct qty / cash / cost_basis
# ---------------------------------------------------------------------------


class TestBuySell:
    def test_buy_increases_qty_decreases_cash(self, db_path):
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)

        # Buy 10 shares @ 150.0; gross = 1500, cost = 1.5
        order = _order("AAPL", 10.0, 150.0, cost_bps=10.0)
        lg.apply_orders([order])

        pos = _get_position(db_path, "AAPL")
        assert pos is not None
        qty, cb = pos
        assert qty == pytest.approx(10.0)
        assert cb == pytest.approx(1500.0)  # gross_value paid for shares

        # cash = 100000 - (1500 + 1.5) = 98498.5
        assert lg.snapshot().cash == pytest.approx(98_498.5)

        lg.close()

    def test_sell_decreases_qty_increases_cash(self, db_path):
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)

        # Buy 10 @ 150 first
        buy = _order("AAPL", 10.0, 150.0, cost_bps=0.0)
        lg.apply_orders([buy])
        cash_after_buy = lg.snapshot().cash

        # Sell 5 @ 160; gross = -800, cost = 0.8
        sell = _order("AAPL", -5.0, 160.0, cost_bps=10.0)
        lg.apply_orders([sell])

        pos = _get_position(db_path, "AAPL")
        assert pos is not None
        qty, cb = pos
        assert qty == pytest.approx(5.0)

        # cash increased by |gross| - cost = 800 - 0.8 = 799.2
        assert lg.snapshot().cash == pytest.approx(cash_after_buy + 799.2)

        lg.close()

    def test_buy_then_sell_all_zeroes_cost_basis(self, db_path):
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)

        buy = _order("AAPL", 10.0, 150.0, cost_bps=0.0)
        lg.apply_orders([buy])

        sell = _order("AAPL", -10.0, 160.0, cost_bps=0.0)
        lg.apply_orders([sell])

        pos = _get_position(db_path, "AAPL")
        assert pos is not None
        qty, cb = pos
        assert qty == pytest.approx(0.0)
        assert cb == pytest.approx(0.0)

        lg.close()

    def test_cost_basis_proportional_on_partial_sell(self, db_path):
        """Selling half the shares reduces cost_basis by half."""
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=200_000.0)

        buy = _order("AAPL", 20.0, 100.0, cost_bps=0.0)  # cost_basis = 2000
        lg.apply_orders([buy])

        sell = _order("AAPL", -10.0, 120.0, cost_bps=0.0)  # sell half
        lg.apply_orders([sell])

        _, cb = _get_position(db_path, "AAPL")
        assert cb == pytest.approx(1000.0)  # 2000 * (1 - 10/20)

        lg.close()

    def test_multiple_tickers_independent(self, db_path):
        """Buying two tickers in one batch updates each independently."""
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=500_000.0)

        orders = [
            _order("AAPL", 10.0, 150.0, cost_bps=0.0),
            _order("MSFT", 5.0, 300.0, cost_bps=0.0),
        ]
        lg.apply_orders(orders)

        aapl = _get_position(db_path, "AAPL")
        msft = _get_position(db_path, "MSFT")
        assert aapl == pytest.approx((10.0, 1500.0))
        assert msft == pytest.approx((5.0, 1500.0))

        # cash = 500000 - 1500 - 1500 = 497000
        assert lg.snapshot().cash == pytest.approx(497_000.0)

        lg.close()


# ---------------------------------------------------------------------------
# AC4c — mark_to_market with mocked prices
# ---------------------------------------------------------------------------


class TestMarkToMarket:
    def _setup(self, db_path):
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)
        # Buy 10 AAPL @ 150 (cost 0 for simplicity)
        lg.apply_orders([_order("AAPL", 10.0, 150.0, cost_bps=0.0)])
        # Buy 5 MSFT @ 300
        lg.apply_orders([_order("MSFT", 5.0, 300.0, cost_bps=0.0)])
        return lg

    def _fetcher(self, prices: dict[str, float]):
        def fetch(ticker, as_of):
            return prices.get(ticker)

        return fetch

    def test_exact_value_and_weight(self, db_path):
        """Exact value, weight, unrealized_pnl for each holding."""
        lg = self._setup(db_path)

        # Mark: AAPL @ 200, MSFT @ 350
        mtm = lg.mark_to_market(price_fetcher=self._fetcher({"AAPL": 200.0, "MSFT": 350.0}))

        # cash = 100000 - 1500 - 1500 = 97000
        expected_cash = 100_000.0 - 1500.0 - 1500.0
        # AAPL value = 10 * 200 = 2000
        # MSFT value = 5 * 350 = 1750
        # total = 2000 + 1750 + 97000 = 100750
        total = 2000.0 + 1750.0 + expected_cash

        by_ticker = {h.ticker: h for h in mtm.holdings}
        aapl = by_ticker["AAPL"]
        msft = by_ticker["MSFT"]

        assert aapl.value == pytest.approx(2000.0)
        assert msft.value == pytest.approx(1750.0)
        assert mtm.cash == pytest.approx(expected_cash)
        assert mtm.total_value == pytest.approx(total)

        assert aapl.weight == pytest.approx(2000.0 / total)
        assert msft.weight == pytest.approx(1750.0 / total)
        assert mtm.cash_weight == pytest.approx(expected_cash / total)

        # unrealized P&L: AAPL cost_basis=1500, value=2000 → +500
        assert aapl.unrealized_pnl == pytest.approx(500.0)
        # MSFT cost_basis=1500, value=1750 → +250
        assert msft.unrealized_pnl == pytest.approx(250.0)

        lg.close()

    def test_missing_price_excluded(self, db_path):
        """A position with no price entry is excluded from total_value."""
        lg = self._setup(db_path)

        # Only provide AAPL price; MSFT gets None → excluded
        mtm = lg.mark_to_market(price_fetcher=self._fetcher({"AAPL": 200.0}))

        tickers = [h.ticker for h in mtm.holdings]
        assert "AAPL" in tickers
        assert "MSFT" not in tickers

        lg.close()

    def test_weights_dict_matches_holdings(self, db_path):
        """mark_to_market.weights mirrors each holding's weight."""
        lg = self._setup(db_path)
        mtm = lg.mark_to_market(price_fetcher=self._fetcher({"AAPL": 200.0, "MSFT": 350.0}))

        for h in mtm.holdings:
            assert mtm.weights[h.ticker] == pytest.approx(h.weight)

        lg.close()

    def test_weights_method(self, db_path):
        """Ledger.weights() returns correct fractions via supplied prices."""
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)
        lg.apply_orders([_order("AAPL", 10.0, 100.0, cost_bps=0.0)])

        # AAPL value = 10*100=1000; cash = 100000-1000=99000; total = 100000
        w = lg.weights({"AAPL": 100.0})
        assert w["AAPL"] == pytest.approx(1000.0 / 100_000.0)

        lg.close()

    def test_all_cash_portfolio(self, db_path):
        """A portfolio with no positions reports cash_weight=1."""
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)

        mtm = lg.mark_to_market(price_fetcher=self._fetcher({}))

        assert mtm.holdings == []
        assert mtm.cash_weight == pytest.approx(1.0)
        assert mtm.total_value == pytest.approx(100_000.0)

        lg.close()


# ---------------------------------------------------------------------------
# AC4d — no LLM import
# ---------------------------------------------------------------------------


class TestNoLLMImport:
    def test_ledger_module_does_not_import_llm(self):
        """app.ledger must not pull in any LLM client."""
        import importlib
        import sys

        # Remove cached module so we get a clean import trace
        for key in list(sys.modules.keys()):
            if "ledger" in key and "app" in key:
                del sys.modules[key]

        before = set(sys.modules.keys())
        importlib.import_module("app.ledger")
        after = set(sys.modules.keys())
        new_modules = after - before

        llm_markers = {
            "anthropic", "openai", "langchain", "langgraph",
            "google.generativeai", "genai", "cohere", "ollama",
        }
        found = [m for m in new_modules if any(lm in m for lm in llm_markers)]
        assert found == [], f"LLM modules imported by app.ledger: {found}"


# ---------------------------------------------------------------------------
# Trade list
# ---------------------------------------------------------------------------


class TestTradeList:
    def test_list_trades_ordered_by_id(self, db_path):
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)

        lg.apply_orders([_order("AAPL", 10.0, 150.0)])
        lg.apply_orders([_order("MSFT", 5.0, 300.0)])

        trades = lg.list_trades()
        assert len(trades) == 2
        assert trades[0]["ticker"] == "AAPL"
        assert trades[1]["ticker"] == "MSFT"
        assert trades[0]["side"] == "buy"
        assert trades[1]["side"] == "buy"

        lg.close()

    def test_sell_trade_recorded_correctly(self, db_path):
        store = SqliteStore(db_path=db_path)
        store.close()
        lg = Ledger(db_path=db_path, initial_cash=100_000.0)

        lg.apply_orders([_order("AAPL", 10.0, 150.0, cost_bps=0.0)])
        lg.apply_orders([_order("AAPL", -5.0, 160.0, cost_bps=10.0)])

        trades = lg.list_trades()
        assert len(trades) == 2
        sell = trades[1]
        assert sell["side"] == "sell"
        assert sell["qty"] == pytest.approx(5.0)
        assert sell["price"] == pytest.approx(160.0)

        lg.close()
