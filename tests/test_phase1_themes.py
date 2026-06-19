"""Phase 1 — AC10 (themes): normalize_themes, theme_brief.

Tests confirm:
- normalize_themes drops unknowns, deduplicates, preserves THEMES order
- theme_brief composes in fixed THEMES order regardless of input order
- edge cases: None, empty, non-string items, comma-separated strings
"""

from __future__ import annotations

from app.themes import normalize_themes, theme_brief

# ---------------------------------------------------------------------------
# normalize_themes
# ---------------------------------------------------------------------------


def test_normalize_themes_returns_known_theme():
    assert normalize_themes(["tech"]) == ["tech"]


def test_normalize_themes_drops_unknown_entries():
    result = normalize_themes(["tech", "quantum", "emerging"])
    assert result == ["tech", "emerging"]
    assert "quantum" not in result


def test_normalize_themes_deduplicates():
    result = normalize_themes(["tech", "tech", "emerging"])
    assert result == ["tech", "emerging"]
    assert result.count("tech") == 1


def test_normalize_themes_preserves_first_seen_order():
    # normalize_themes preserves first-seen order (NOT THEMES canonical order).
    # THEMES canonical order is enforced only by theme_brief, not normalize_themes.
    result = normalize_themes(["environmental", "emerging", "tech"])
    assert result == ["environmental", "emerging", "tech"]


def test_normalize_themes_case_insensitive():
    result = normalize_themes(["TECH", "Emerging"])
    assert result == ["tech", "emerging"]


def test_normalize_themes_strips_whitespace():
    result = normalize_themes(["  tech  ", " emerging "])
    assert result == ["tech", "emerging"]


def test_normalize_themes_accepts_comma_separated_string():
    result = normalize_themes("tech,emerging")
    assert result == ["tech", "emerging"]


def test_normalize_themes_comma_string_preserves_first_seen_order():
    # Comma-string also preserves first-seen order; canonical reorder is theme_brief's job.
    result = normalize_themes("environmental,tech")
    assert result == ["environmental", "tech"]


def test_normalize_themes_returns_empty_for_none():
    assert normalize_themes(None) == []


def test_normalize_themes_returns_empty_for_all_unknowns():
    assert normalize_themes(["nonsense", "garbage"]) == []


def test_normalize_themes_ignores_non_string_items_in_list():
    result = normalize_themes(["tech", 42, None, "emerging"])
    assert result == ["tech", "emerging"]


def test_normalize_themes_returns_empty_for_non_iterable():
    assert normalize_themes(12345) == []


def test_normalize_themes_accepts_tuple():
    result = normalize_themes(("tech", "environmental"))
    assert result == ["tech", "environmental"]


# ---------------------------------------------------------------------------
# theme_brief
# ---------------------------------------------------------------------------


def test_theme_brief_returns_empty_string_for_no_themes():
    assert theme_brief([]) == ""


def test_theme_brief_returns_empty_string_for_unknown_themes():
    assert theme_brief(["quantum"]) == ""


def test_theme_brief_single_theme_contains_theme_keyword():
    brief = theme_brief(["tech"])
    assert "TECHNOLOGY" in brief.upper()


def test_theme_brief_all_three_themes_contains_all_keywords():
    brief = theme_brief(["tech", "emerging", "environmental"])
    assert "TECHNOLOGY" in brief.upper()
    assert "EMERGING" in brief.upper()
    assert "ENVIRONMENTAL" in brief.upper()


def test_theme_brief_composed_in_themes_display_order():
    """Brief produced from reversed input must match canonical order."""
    brief_forward = theme_brief(["tech", "emerging", "environmental"])
    brief_reversed = theme_brief(["environmental", "emerging", "tech"])
    assert brief_forward == brief_reversed


def test_theme_brief_multi_theme_sections_separated_by_double_newline():
    brief = theme_brief(["tech", "emerging"])
    assert "\n\n" in brief


def test_theme_brief_deterministic_for_same_selection():
    assert theme_brief(["tech", "environmental"]) == theme_brief(["tech", "environmental"])


def test_theme_brief_subset_order_matches_themes_tuple():
    """tech appears before environmental in THEMES, so tech paragraph is first."""
    brief = theme_brief(["environmental", "tech"])
    tech_pos = brief.index("TECHNOLOGY")
    env_pos = brief.index("ENVIRONMENTAL")
    assert tech_pos < env_pos
