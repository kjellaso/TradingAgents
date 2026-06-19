from .alpha_vantage_common import _make_api_request


def _filter_reports_by_date(result, curr_date: str):
    """Filter annualReports/quarterlyReports to exclude entries after curr_date.

    Prevents look-ahead bias by removing fiscal periods that end after
    the simulation's current date.
    """
    if not curr_date or not isinstance(result, dict):
        return result
    for key in ("annualReports", "quarterlyReports"):
        if key in result:
            result[key] = [
                r for r in result[key]
                if r.get("fiscalDateEnding", "") <= curr_date
            ]
    return result


def get_fundamentals(ticker: str, curr_date: str = None) -> str:
    """
    Retrieve comprehensive fundamental data for a given ticker symbol using Alpha Vantage.

    Args:
        ticker (str): Ticker symbol of the company
        curr_date (str): Current date you are trading at, yyyy-mm-dd

    Returns:
        str: Company overview data including financial ratios and key metrics

    Note: Alpha Vantage's OVERVIEW endpoint returns *latest* metrics (market cap,
    trailing P/E, margins, analyst targets) with no historical/as-of variant. In
    backtest mode that would be look-ahead, so OVERVIEW is withheld and the caller
    is pointed at the date-filtered statements (balance sheet / income / cash
    flow), which ARE point-in-time.
    """
    from tradingagents.dataflows.config import get_config

    if get_config().get("backtest_as_of"):
        return (
            "[get_fundamentals] Company OVERVIEW (market cap, trailing P/E, margins, "
            "analyst targets) is latest-only with no as-of variant, so it is withheld "
            "during a backtest to avoid look-ahead bias. Use get_balance_sheet / "
            "get_income_statement / get_cashflow, which are filtered to fiscal periods "
            f"ending on or before {curr_date or 'the as-of date'}."
        )

    return _make_api_request("OVERVIEW", {"symbol": ticker})


def get_balance_sheet(ticker: str, freq: str = "quarterly", curr_date: str = None):
    """Retrieve balance sheet data for a given ticker symbol using Alpha Vantage."""
    result = _make_api_request("BALANCE_SHEET", {"symbol": ticker})
    return _filter_reports_by_date(result, curr_date)


def get_cashflow(ticker: str, freq: str = "quarterly", curr_date: str = None):
    """Retrieve cash flow statement data for a given ticker symbol using Alpha Vantage."""
    result = _make_api_request("CASH_FLOW", {"symbol": ticker})
    return _filter_reports_by_date(result, curr_date)


def get_income_statement(ticker: str, freq: str = "quarterly", curr_date: str = None):
    """Retrieve income statement data for a given ticker symbol using Alpha Vantage."""
    result = _make_api_request("INCOME_STATEMENT", {"symbol": ticker})
    return _filter_reports_by_date(result, curr_date)

