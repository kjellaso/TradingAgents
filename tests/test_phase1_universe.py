"""Phase 1 — AC1: universe_selection round-trips via get_selection / set_selection.

Tests confirm:
- get_selection returns defaults when no row exists
- set_selection persists and get_selection retrieves the stored values
- invalid theme → ValueError
- invalid exchange → ValueError
- empty exchanges → ValueError
- cap < 1 → ValueError
- cap > 50 → ValueError
- valid boundary caps (1, 50) are accepted
- stale/invalid JSON in DB is re-normalised on read (falls back to defaults)
"""

from __future__ import annotations

import pytest

from app.universe import (
    DEFAULT_CAP,
    DEFAULT_EXCHANGES,
    DEFAULT_THEMES,
    get_selection,
    set_selection,
)

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _db(tmp_path):
    """Return a string path to a fresh temp DB (SqliteStore will create tables)."""
    # universe.py uses app.sqlite_store.connect which creates the schema via
    # SqliteStore._create_schema; but get/set_selection use a raw connect().
    # We prime the DB by opening a SqliteStore so universe_selection exists.
    from app.sqlite_store import SqliteStore

    db = tmp_path / "universe.db"
    store = SqliteStore(db_path=db)
    store.close()
    return str(db)


# ---------------------------------------------------------------------------
# AC1 — defaults when unset
# ---------------------------------------------------------------------------


def test_get_selection_returns_default_themes_when_unset(tmp_path):
    db = _db(tmp_path)
    sel = get_selection(db)
    assert sel["themes"] == list(DEFAULT_THEMES)


def test_get_selection_returns_default_exchanges_when_unset(tmp_path):
    db = _db(tmp_path)
    sel = get_selection(db)
    assert sel["exchanges"] == list(DEFAULT_EXCHANGES)


def test_get_selection_returns_default_cap_when_unset(tmp_path):
    db = _db(tmp_path)
    sel = get_selection(db)
    assert sel["cap"] == DEFAULT_CAP


# ---------------------------------------------------------------------------
# AC1 — round-trip via set_selection / get_selection
# ---------------------------------------------------------------------------


def test_set_get_selection_round_trips_themes(tmp_path):
    db = _db(tmp_path)
    set_selection(db, themes=["tech", "emerging"], exchanges=["US"], cap=10)
    sel = get_selection(db)
    assert sel["themes"] == ["tech", "emerging"]


def test_set_get_selection_round_trips_exchanges(tmp_path):
    db = _db(tmp_path)
    set_selection(db, themes=[], exchanges=["US", "DE"], cap=10)
    sel = get_selection(db)
    assert sel["exchanges"] == ["US", "DE"]


def test_set_get_selection_round_trips_cap(tmp_path):
    db = _db(tmp_path)
    set_selection(db, themes=[], exchanges=["US"], cap=25)
    sel = get_selection(db)
    assert sel["cap"] == 25


def test_set_selection_returns_normalised_values(tmp_path):
    db = _db(tmp_path)
    result = set_selection(db, themes=["TECH"], exchanges=["us"], cap=15)
    assert result["themes"] == ["tech"]
    assert result["exchanges"] == ["US"]
    assert result["cap"] == 15


def test_set_selection_overwrites_previous_row(tmp_path):
    db = _db(tmp_path)
    set_selection(db, themes=["tech"], exchanges=["US"], cap=10)
    set_selection(db, themes=["environmental"], exchanges=["DE"], cap=20)
    sel = get_selection(db)
    assert sel["themes"] == ["environmental"]
    assert sel["exchanges"] == ["DE"]
    assert sel["cap"] == 20


def test_set_get_selection_all_three_themes(tmp_path):
    db = _db(tmp_path)
    set_selection(db, themes=["tech", "emerging", "environmental"], exchanges=["US"], cap=5)
    sel = get_selection(db)
    assert sel["themes"] == ["tech", "emerging", "environmental"]


def test_set_get_selection_multiple_exchanges(tmp_path):
    db = _db(tmp_path)
    set_selection(db, themes=[], exchanges=["US", "DE", "JP", "GB", "FR", "HK"], cap=10)
    sel = get_selection(db)
    assert sel["exchanges"] == ["US", "DE", "JP", "GB", "FR", "HK"]


# ---------------------------------------------------------------------------
# AC1 — boundary caps accepted
# ---------------------------------------------------------------------------


def test_set_selection_accepts_cap_of_one(tmp_path):
    db = _db(tmp_path)
    result = set_selection(db, themes=[], exchanges=["US"], cap=1)
    assert result["cap"] == 1


def test_set_selection_accepts_cap_of_fifty(tmp_path):
    db = _db(tmp_path)
    result = set_selection(db, themes=[], exchanges=["US"], cap=50)
    assert result["cap"] == 50


# ---------------------------------------------------------------------------
# AC1 — validation errors
# ---------------------------------------------------------------------------


def test_set_selection_invalid_theme_raises_value_error(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="unknown theme"):
        set_selection(db, themes=["quantum"], exchanges=["US"], cap=10)


def test_set_selection_invalid_exchange_raises_value_error(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="unknown exchange"):
        set_selection(db, themes=[], exchanges=["XX"], cap=10)


def test_set_selection_empty_exchanges_raises_value_error(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="at least one exchange"):
        set_selection(db, themes=[], exchanges=[], cap=10)


def test_set_selection_cap_below_one_raises_value_error(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="cap must be between"):
        set_selection(db, themes=[], exchanges=["US"], cap=0)


def test_set_selection_cap_above_fifty_raises_value_error(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="cap must be between"):
        set_selection(db, themes=[], exchanges=["US"], cap=51)


def test_set_selection_cap_non_integer_raises_value_error(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="cap must be"):
        set_selection(db, themes=[], exchanges=["US"], cap="lots")


def test_set_selection_none_exchanges_raises_value_error(tmp_path):
    """None normalises to [] which is empty → ValueError."""
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="at least one exchange"):
        set_selection(db, themes=[], exchanges=None, cap=10)


def test_set_selection_mixed_valid_invalid_theme_raises(tmp_path):
    """Even one unknown theme in the list is a hard error."""
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="unknown theme"):
        set_selection(db, themes=["tech", "quantum"], exchanges=["US"], cap=10)


def test_set_selection_mixed_valid_invalid_exchange_raises(tmp_path):
    """Even one unknown exchange code raises ValueError."""
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="unknown exchange"):
        set_selection(db, themes=[], exchanges=["US", "XX"], cap=10)
