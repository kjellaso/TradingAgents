"""Listing-exchange selection — country scoping via ticker suffix.

The universe selection scopes candidate discovery by *listing exchange*. Each
selectable exchange maps to the Yahoo-style ticker suffix the screener must
append (and the validator must require): US-listed names carry no suffix, while
foreign listings carry a dotted suffix (e.g. ``.DE`` for Frankfurt). This mirrors
the suffix convention already used by ``tradingagents/dataflows/returns.py`` for
benchmark resolution.

Kept pure and dependency-free — it imports **zero** LLM clients — so every layer
(no-LLM API, scheduler, store, validator, and the LLM screener) can import it.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "EXCHANGES",
    "Exchange",
    "normalize_exchanges",
    "suffix_for",
    "exchange_of",
]


@dataclass(frozen=True)
class Exchange:
    """A selectable listing exchange and its Yahoo-style ticker suffix."""

    code: str
    display: str
    suffix: str


#: The selectable listing exchanges. Order is display order. ``US`` carries the
#: empty suffix (NYSE/Nasdaq tickers have no dotted exchange suffix) and is the
#: fallback in :func:`exchange_of` when no foreign suffix matches.
EXCHANGES: tuple[Exchange, ...] = (
    Exchange("US", "United States (NYSE/Nasdaq)", ""),
    Exchange("DE", "Germany (Frankfurt)", ".DE"),
    Exchange("JP", "Japan (Tokyo)", ".T"),
    Exchange("GB", "United Kingdom (London)", ".L"),
    Exchange("FR", "France (Paris)", ".PA"),
    Exchange("HK", "Hong Kong", ".HK"),
)

_BY_CODE: dict[str, Exchange] = {e.code: e for e in EXCHANGES}


def normalize_exchanges(value: object) -> list[str]:
    """Return the validated, ordered, de-duplicated exchange codes from ``value``.

    Accepts a list/tuple of strings or a comma-separated string. Each entry is
    upper-cased and stripped; entries that are not a known exchange code are
    dropped. The result preserves first-seen order and contains no duplicates.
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
        code = item.strip().upper()
        if code in _BY_CODE and code not in seen:
            seen.add(code)
            out.append(code)
    return out


def suffix_for(code: str) -> str:
    """Return the ticker suffix for exchange ``code`` (e.g. ``DE`` → ``.DE``).

    Raises ``ValueError`` for an unknown code; ``US`` returns the empty string.
    """
    key = str(code).strip().upper()
    if key not in _BY_CODE:
        raise ValueError(f"unknown exchange code: {code!r}")
    return _BY_CODE[key].suffix


def exchange_of(ticker: str) -> str:
    """Return the exchange code whose suffix ``ticker`` ends with.

    Non-empty suffixes are tested first (longest dotted match wins); a ticker
    matching no foreign suffix falls back to ``US`` (the empty-suffix exchange),
    which is correct for un-suffixed NYSE/Nasdaq tickers.
    """
    t = str(ticker).strip().upper()
    # Test the longest non-empty suffixes first so e.g. ``.PA`` is never shadowed
    # by a shorter accidental match.
    candidates = sorted(
        (e for e in EXCHANGES if e.suffix),
        key=lambda e: len(e.suffix),
        reverse=True,
    )
    for ex in candidates:
        if t.endswith(ex.suffix.upper()):
            return ex.code
    return "US"
