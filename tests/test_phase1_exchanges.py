"""Phase 1 — AC10 (exchanges): normalize_exchanges, suffix_for, exchange_of.

Tests confirm:
- suffix_for round-trips for every known exchange code
- exchange_of recovers the correct code from a suffixed ticker
- exchange_of falls back to "US" for un-suffixed tickers
- normalize_exchanges drops unknowns, deduplicates, preserves first-seen order
- suffix_for raises ValueError for an unknown code
"""

from __future__ import annotations

import pytest

from app.exchanges import EXCHANGES, exchange_of, normalize_exchanges, suffix_for

# ---------------------------------------------------------------------------
# suffix_for
# ---------------------------------------------------------------------------


def test_suffix_for_us_returns_empty_string():
    assert suffix_for("US") == ""


def test_suffix_for_de_returns_dot_de():
    assert suffix_for("DE") == ".DE"


def test_suffix_for_jp_returns_dot_t():
    assert suffix_for("JP") == ".T"


def test_suffix_for_gb_returns_dot_l():
    assert suffix_for("GB") == ".L"


def test_suffix_for_fr_returns_dot_pa():
    assert suffix_for("FR") == ".PA"


def test_suffix_for_hk_returns_dot_hk():
    assert suffix_for("HK") == ".HK"


def test_suffix_for_is_case_insensitive():
    assert suffix_for("de") == ".DE"
    assert suffix_for("De") == ".DE"


def test_suffix_for_strips_whitespace():
    assert suffix_for("  DE  ") == ".DE"


def test_suffix_for_raises_for_unknown_code():
    with pytest.raises(ValueError, match="unknown exchange code"):
        suffix_for("XX")


def test_suffix_for_all_exchanges_round_trip():
    """Every Exchange entry can be looked up by its own code."""
    for ex in EXCHANGES:
        assert suffix_for(ex.code) == ex.suffix


# ---------------------------------------------------------------------------
# exchange_of
# ---------------------------------------------------------------------------


def test_exchange_of_aapl_returns_us():
    assert exchange_of("AAPL") == "US"


def test_exchange_of_sap_de_returns_de():
    assert exchange_of("SAP.DE") == "DE"


def test_exchange_of_7203_t_returns_jp():
    assert exchange_of("7203.T") == "JP"


def test_exchange_of_hsba_l_returns_gb():
    assert exchange_of("HSBA.L") == "GB"


def test_exchange_of_mc_pa_returns_fr():
    assert exchange_of("MC.PA") == "FR"


def test_exchange_of_0700_hk_returns_hk():
    assert exchange_of("0700.HK") == "HK"


def test_exchange_of_is_case_insensitive():
    assert exchange_of("sap.de") == "DE"


def test_exchange_of_strips_whitespace():
    assert exchange_of("  SAP.DE  ") == "DE"


def test_exchange_of_unknown_suffix_falls_back_to_us():
    assert exchange_of("FOO.ZZ") == "US"


def test_exchange_of_empty_string_returns_us():
    assert exchange_of("") == "US"


def test_exchange_of_all_exchanges_round_trip():
    """suffix_for(code) appended to a base ticker round-trips back to that code."""
    for ex in EXCHANGES:
        base = "TEST"
        ticker = base + ex.suffix  # e.g. "TEST.DE" or "TEST" for US
        assert exchange_of(ticker) == ex.code


# ---------------------------------------------------------------------------
# normalize_exchanges
# ---------------------------------------------------------------------------


def test_normalize_exchanges_returns_known_code():
    assert normalize_exchanges(["US"]) == ["US"]


def test_normalize_exchanges_drops_unknown_codes():
    result = normalize_exchanges(["US", "XX", "DE"])
    assert result == ["US", "DE"]
    assert "XX" not in result


def test_normalize_exchanges_deduplicates():
    result = normalize_exchanges(["US", "US", "DE"])
    assert result == ["US", "DE"]
    assert result.count("US") == 1


def test_normalize_exchanges_preserves_first_seen_order():
    result = normalize_exchanges(["DE", "US"])
    assert result == ["DE", "US"]


def test_normalize_exchanges_case_insensitive():
    result = normalize_exchanges(["us", "de"])
    assert result == ["US", "DE"]


def test_normalize_exchanges_strips_whitespace():
    result = normalize_exchanges(["  US  ", " DE "])
    assert result == ["US", "DE"]


def test_normalize_exchanges_accepts_comma_separated_string():
    result = normalize_exchanges("US,DE")
    assert result == ["US", "DE"]


def test_normalize_exchanges_returns_empty_for_none():
    assert normalize_exchanges(None) == []


def test_normalize_exchanges_returns_empty_for_all_unknowns():
    assert normalize_exchanges(["XX", "YY"]) == []


def test_normalize_exchanges_ignores_non_string_items_in_list():
    result = normalize_exchanges(["US", 42, None, "DE"])
    assert result == ["US", "DE"]


def test_normalize_exchanges_returns_empty_for_non_iterable():
    assert normalize_exchanges(99) == []


def test_normalize_exchanges_accepts_tuple():
    result = normalize_exchanges(("US", "JP"))
    assert result == ["US", "JP"]
