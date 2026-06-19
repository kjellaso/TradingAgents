"""No-lookahead guarantee: route_to_vendor clamps every date arg to the as-of date.

The backtest's trustworthiness rests on agents being physically unable to read
data from after the simulated decision date. These tests prove the clamp at the
single data chokepoint (route_to_vendor), independent of what an agent passes.
"""

from __future__ import annotations

from tradingagents.dataflows import interface
from tradingagents.dataflows.config import set_config
from tradingagents.dataflows.interface import _clamp_dates_to_as_of, route_to_vendor

AS_OF = "2024-06-01"


def test_clamp_unit():
    args, kwargs = _clamp_dates_to_as_of(
        ("AAPL", "2024-01-01", "2025-12-31"),
        {"curr_date": "2030-01-01", "freq": "quarterly", "limit": 5},
        AS_OF,
    )
    assert args == ("AAPL", "2024-01-01", AS_OF)  # future end clamped, past start kept
    assert kwargs["curr_date"] == AS_OF  # future kwarg date clamped
    assert kwargs["freq"] == "quarterly"  # non-date untouched
    assert kwargs["limit"] == 5  # non-string untouched


def test_route_to_vendor_clamps_in_backtest(monkeypatch):
    captured = {}

    def fake_impl(symbol, start_date, end_date):
        captured["args"] = (symbol, start_date, end_date)
        return "ok"

    monkeypatch.setitem(interface.VENDOR_METHODS, "get_stock_data", {"yfinance": fake_impl})
    set_config({"backtest_as_of": AS_OF, "data_vendors": {"core_stock_apis": "yfinance"}})
    try:
        route_to_vendor("get_stock_data", "AAPL", "2024-01-01", "2025-12-31")
    finally:
        set_config({})  # reset global config
    # The agent asked for data through end of 2025; the vendor only ever saw as_of.
    assert captured["args"] == ("AAPL", "2024-01-01", AS_OF)


def test_clamp_prefix_timestamp():
    # A date-prefixed timestamp (not bare YYYY-MM-DD) must still be clamped.
    args, kwargs = _clamp_dates_to_as_of(("AAPL", "2030-01-01T09:30:00"), {}, AS_OF)
    assert args == ("AAPL", AS_OF)
    # A past timestamp is left untouched.
    args2, _ = _clamp_dates_to_as_of(("AAPL", "2024-01-01 09:30"), {}, AS_OF)
    assert args2 == ("AAPL", "2024-01-01 09:30")


def test_fundamentals_overview_withheld_in_backtest():
    """AV get_fundamentals (latest OVERVIEW) is withheld under backtest_as_of."""
    from tradingagents.dataflows.alpha_vantage_fundamentals import get_fundamentals

    set_config({"backtest_as_of": AS_OF})
    try:
        out = get_fundamentals("AAPL", AS_OF)  # must NOT hit the network
    finally:
        set_config({"backtest_as_of": None})
    assert "withheld" in out.lower()
    assert "look-ahead" in out.lower()


def test_route_to_vendor_no_clamp_without_as_of(monkeypatch):
    captured = {}

    def fake_impl(symbol, start_date, end_date):
        captured["args"] = (symbol, start_date, end_date)
        return "ok"

    monkeypatch.setitem(interface.VENDOR_METHODS, "get_stock_data", {"yfinance": fake_impl})
    set_config({"data_vendors": {"core_stock_apis": "yfinance"}})  # no backtest_as_of
    try:
        route_to_vendor("get_stock_data", "AAPL", "2024-01-01", "2025-12-31")
    finally:
        set_config({})
    assert captured["args"] == ("AAPL", "2024-01-01", "2025-12-31")  # untouched
