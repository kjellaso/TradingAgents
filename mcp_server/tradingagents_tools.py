"""MCP server exposing the TradingAgents data tools.

This is a **thin pass-through adapter**: each MCP tool below forwards directly to
the corresponding function in ``tradingagents.agents.utils.agent_utils``. The data
functions there are provider-agnostic LangChain ``@tool`` objects whose vendor
routing is driven entirely by ``tradingagents.dataflows.config``. We do not
reimplement any fetching, indicator math, or formatting here — we only re-surface
the existing callables over the Model Context Protocol so a Claude Code session
can call them.

Why ``.func``: the source functions are decorated with LangChain's ``@tool``, which
wraps the plain Python callable in a ``StructuredTool``. ``StructuredTool.func`` is
the original undecorated function, so calling it gives byte-identical output to a
direct Python import (the equivalence guarantee in AC2 of the refactor plan).

Run the server:

    python -m mcp_server.tradingagents_tools   # from the repo root
    # or
    python mcp_server/tradingagents_tools.py

It speaks stdio by default, which is what the project ``.mcp.json`` registers.

Configuration: trading config is initialized from ``DEFAULT_CONFIG`` at import time
via ``set_config`` so vendor routing is live before the first tool call. The
standard ``TRADINGAGENTS_*`` environment overrides already baked into
``DEFAULT_CONFIG`` (see ``tradingagents/default_config.py``) are therefore honored
without any extra wiring here.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from tradingagents.agents.utils import agent_utils
from tradingagents.dataflows.config import set_config
from tradingagents.default_config import DEFAULT_CONFIG

# Initialize trading config so the underlying functions' vendor routing works.
# Idempotent and merges over the defaults, matching how TradingAgentsGraph wires
# config at startup (graph/trading_graph.py:69).
set_config(DEFAULT_CONFIG)

mcp = FastMCP("tradingagents-tools")


def _call(tool_name: str, /, **kwargs) -> str:
    """Invoke the underlying LangChain tool's plain callable by name.

    ``getattr(agent_utils, tool_name).func`` is the original undecorated
    function the ``@tool`` decorator wrapped, so output matches a direct Python
    call exactly. Keeping this one indirection means each MCP tool below stays a
    one-line forward with no logic of its own.
    """
    return getattr(agent_utils, tool_name).func(**kwargs)


@mcp.tool()
def get_stock_data(symbol: str, start_date: str, end_date: str) -> str:
    """Retrieve stock price data (OHLCV) for a ticker over a date range.

    Args:
        symbol: Ticker symbol, e.g. AAPL, TSM.
        start_date: Start date in yyyy-mm-dd format.
        end_date: End date in yyyy-mm-dd format.
    """
    return _call("get_stock_data", symbol=symbol, start_date=start_date, end_date=end_date)


@mcp.tool()
def get_indicators(
    symbol: str, indicator: str, curr_date: str, look_back_days: int = 30
) -> str:
    """Retrieve a technical indicator (rsi, macd, ...) for a ticker.

    Args:
        symbol: Ticker symbol, e.g. AAPL, TSM.
        indicator: Indicator name, e.g. 'rsi', 'macd'.
        curr_date: Current trading date, yyyy-mm-dd.
        look_back_days: How many days to look back (default 30).
    """
    return _call(
        "get_indicators",
        symbol=symbol,
        indicator=indicator,
        curr_date=curr_date,
        look_back_days=look_back_days,
    )


@mcp.tool()
def get_verified_market_snapshot(
    symbol: str, curr_date: str, look_back_days: int = 30
) -> str:
    """Deterministic verification snapshot for exact market-data claims.

    Returns the latest OHLCV row on or before curr_date, common technical
    indicators, and recent closes. Treat it as the source of truth before
    making exact claims about price levels, RSI, MACD, bands, or support/resistance.

    Args:
        symbol: Ticker symbol of the company.
        curr_date: Current trading date, yyyy-mm-dd.
        look_back_days: Recent trading rows to include for sanity-checking (default 30).
    """
    return _call(
        "get_verified_market_snapshot",
        symbol=symbol,
        curr_date=curr_date,
        look_back_days=look_back_days,
    )


@mcp.tool()
def get_news(ticker: str, start_date: str, end_date: str) -> str:
    """Retrieve news data for a ticker over a date range.

    Args:
        ticker: Ticker symbol.
        start_date: Start date in yyyy-mm-dd format.
        end_date: End date in yyyy-mm-dd format.
    """
    return _call("get_news", ticker=ticker, start_date=start_date, end_date=end_date)


@mcp.tool()
def get_global_news(
    curr_date: str, look_back_days: int | None = None, limit: int | None = None
) -> str:
    """Retrieve global/macro news headlines.

    Args:
        curr_date: Current date in yyyy-mm-dd format.
        look_back_days: Days to look back; omit to inherit the configured default.
        limit: Max articles to return; omit to inherit the configured default.
    """
    return _call(
        "get_global_news", curr_date=curr_date, look_back_days=look_back_days, limit=limit
    )


@mcp.tool()
def get_insider_transactions(ticker: str) -> str:
    """Retrieve insider transaction information for a company.

    Args:
        ticker: Ticker symbol of the company.
    """
    return _call("get_insider_transactions", ticker=ticker)


@mcp.tool()
def get_macro_indicators(
    indicator: str, curr_date: str, look_back_days: int | None = None
) -> str:
    """Retrieve a macroeconomic indicator time series from FRED.

    Args:
        indicator: Friendly alias ('cpi', 'fed_funds_rate', '10y_treasury', ...)
            or a raw FRED series ID such as 'CPIAUCSL'.
        curr_date: Current date in yyyy-mm-dd format (end of the window).
        look_back_days: Trailing window length in days; omit for a 1-year window.
    """
    return _call(
        "get_macro_indicators",
        indicator=indicator,
        curr_date=curr_date,
        look_back_days=look_back_days,
    )


@mcp.tool()
def get_prediction_markets(topic: str, limit: int | None = None) -> str:
    """Retrieve live market-implied event probabilities from prediction markets.

    Args:
        topic: Event keyword(s), e.g. 'Fed rate cut', 'recession 2026', 'US election'.
        limit: Max markets to return; omit for a default of 6.
    """
    return _call("get_prediction_markets", topic=topic, limit=limit)


@mcp.tool()
def get_fundamentals(ticker: str, curr_date: str) -> str:
    """Retrieve comprehensive fundamental data for a ticker.

    Args:
        ticker: Ticker symbol of the company.
        curr_date: Current date you are trading at, yyyy-mm-dd.
    """
    return _call("get_fundamentals", ticker=ticker, curr_date=curr_date)


@mcp.tool()
def get_balance_sheet(
    ticker: str, freq: str = "quarterly", curr_date: str | None = None
) -> str:
    """Retrieve balance sheet data for a ticker.

    Args:
        ticker: Ticker symbol of the company.
        freq: Reporting frequency: annual/quarterly (default quarterly).
        curr_date: Current date you are trading at, yyyy-mm-dd.
    """
    return _call("get_balance_sheet", ticker=ticker, freq=freq, curr_date=curr_date)


@mcp.tool()
def get_cashflow(
    ticker: str, freq: str = "quarterly", curr_date: str | None = None
) -> str:
    """Retrieve cash flow statement data for a ticker.

    Args:
        ticker: Ticker symbol of the company.
        freq: Reporting frequency: annual/quarterly (default quarterly).
        curr_date: Current date you are trading at, yyyy-mm-dd.
    """
    return _call("get_cashflow", ticker=ticker, freq=freq, curr_date=curr_date)


@mcp.tool()
def get_income_statement(
    ticker: str, freq: str = "quarterly", curr_date: str | None = None
) -> str:
    """Retrieve income statement data for a ticker.

    Args:
        ticker: Ticker symbol of the company.
        freq: Reporting frequency: annual/quarterly (default quarterly).
        curr_date: Current date you are trading at, yyyy-mm-dd.
    """
    return _call("get_income_statement", ticker=ticker, freq=freq, curr_date=curr_date)


def main() -> None:
    """Entrypoint: run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
