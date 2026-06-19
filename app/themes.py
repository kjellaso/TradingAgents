"""Market-theme selection — the screening lens that scopes candidate discovery.

A theme is a small, named directive threaded from the UI/API → the durable
``universe_selection`` row → the LLM ``trade-screen`` step (injected into the
screener prompt). It does NOT change the per-ticker agent debate or the
deterministic rebalance math; it scopes *which* companies the screener proposes
before the existing 12-agent debate runs.

Themes are multi-select and combinable: a selection of several themes yields one
composed screening directive (one paragraph per selected theme, combined in the
fixed :data:`THEMES` display order so the brief is deterministic).

Kept pure and dependency-free — it imports **zero** LLM clients — so every layer
(no-LLM API, scheduler, store, and the LLM screener) can import it.
"""

from __future__ import annotations

__all__ = [
    "THEMES",
    "normalize_themes",
    "theme_brief",
]

#: The selectable market themes. Order is display order and the deterministic
#: composition order for :func:`theme_brief`.
THEMES: tuple[str, ...] = ("tech", "emerging", "environmental")

# One-paragraph screening directive per theme. Phrased as an instruction to the
# screener describing what kind of companies fit the theme; combined in THEMES
# order to form the composed brief.
_BRIEFS: dict[str, str] = {
    "tech": (
        "THEME: TECHNOLOGY. Surface companies whose core business is software, "
        "semiconductors, cloud/internet infrastructure, hardware, or applied AI. "
        "Favour firms with durable product moats, strong R&D, and scalable, "
        "high-margin revenue. Include established platform leaders as well as "
        "credible challengers; exclude firms with only incidental tech exposure."
    ),
    "emerging": (
        "THEME: EMERGING MARKETS. Surface companies whose growth is driven by "
        "developing economies — domestic consumption, financial inclusion, "
        "infrastructure build-out, or commodity demand in emerging-market "
        "regions. Favour firms with meaningful revenue or operations in those "
        "markets; exclude purely developed-market names with negligible "
        "emerging-market exposure."
    ),
    "environmental": (
        "THEME: ENVIRONMENTAL. Surface companies advancing the energy transition "
        "and resource efficiency — renewable generation, grid/storage, electric "
        "mobility, clean industrials, water, and circular-economy business "
        "models. Favour firms whose revenue is genuinely tied to environmental "
        "solutions; exclude greenwashed names with no material green revenue."
    ),
}


def normalize_themes(value: object) -> list[str]:
    """Return the validated, ordered, de-duplicated themes from ``value``.

    Accepts a list/tuple of strings or a comma-separated string. Each entry is
    lower-cased and stripped; unknown entries are dropped. The result preserves
    first-seen order (deterministic) and contains no duplicates.
    """
    if value is None:
        return []
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        t = item.strip().lower()
        if t in THEMES and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def theme_brief(themes: object) -> str:
    """Return the composed screening directive for ``themes`` (normalised first).

    The selected themes are combined in the fixed :data:`THEMES` order — not the
    caller's input order — so the same selection always yields the same brief.
    An empty/unknown selection yields an empty string.
    """
    selected = set(normalize_themes(themes))
    return "\n\n".join(_BRIEFS[t] for t in THEMES if t in selected)
