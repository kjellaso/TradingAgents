"""Durable universe selection — the UI-driven screening scope, stored in SQLite.

The user picks market themes, listing exchanges, and a per-run candidate cap in
the UI; that choice is persisted to the ``universe_selection`` singleton row
(``id=1``) in the shared SQLite DB. The LLM ``trade-screen`` step later reads
this row to scope candidate discovery before the per-ticker debate runs.

Reads use a plain :func:`~app.sqlite_store.connect` connection; the write takes a
short ``BEGIN IMMEDIATE``…commit (mirroring ``Ledger._ensure_cash``) so the
singleton upsert is atomic against the concurrent loop/API writers.

Kept dependency-free of LLM clients — it imports only the deterministic
``themes``/``exchanges`` validators and the stdlib SQLite ``connect`` helper.
"""

from __future__ import annotations

import json
import os

from app.exchanges import normalize_exchanges
from app.sqlite_store import connect
from app.store import _utcnow_iso
from app.themes import normalize_themes

__all__ = [
    "get_selection",
    "set_selection",
    "DEFAULT_THEMES",
    "DEFAULT_EXCHANGES",
    "DEFAULT_CAP",
    "MAX_CAP",
]

#: Sane defaults served when the singleton row is unset (or partially unset).
DEFAULT_THEMES: list[str] = []
DEFAULT_EXCHANGES: list[str] = ["US"]
DEFAULT_CAP = 10
#: Inclusive bounds on the per-run candidate cap.
MIN_CAP = 1
MAX_CAP = 50


def get_selection(db_path: str | os.PathLike[str] | None = None) -> dict[str, object]:
    """Return the persisted ``{themes, exchanges, cap}`` selection.

    When no row exists (or a field is unset) sane defaults are returned:
    ``themes=[]``, ``exchanges=["US"]``, ``cap=10``. Stored values are
    re-normalised on read so a stale/invalid row never escapes this layer.
    """
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT themes, exchanges, cap FROM universe_selection WHERE id=1"
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {
            "themes": list(DEFAULT_THEMES),
            "exchanges": list(DEFAULT_EXCHANGES),
            "cap": DEFAULT_CAP,
        }
    themes = normalize_themes(_loads(row["themes"]))
    exchanges = normalize_exchanges(_loads(row["exchanges"])) or list(DEFAULT_EXCHANGES)
    cap = row["cap"] if row["cap"] is not None else DEFAULT_CAP
    return {"themes": themes, "exchanges": exchanges, "cap": int(cap)}


def set_selection(
    db_path: str | os.PathLike[str] | None,
    themes: object,
    exchanges: object,
    cap: object,
) -> dict[str, object]:
    """Validate and persist the selection, returning the normalised values.

    Validation (raises ``ValueError`` on any violation):

    - ``themes`` must normalise to a subset of :data:`~app.themes.THEMES`
      (every supplied entry must be a recognised theme).
    - ``exchanges`` must normalise to a non-empty subset of the known exchange
      codes (every supplied entry must be a recognised exchange).
    - ``cap`` must be an integer in ``[1, 50]``.
    """
    norm_themes = _validate_subset(themes, normalize_themes, "theme")
    norm_exchanges = _validate_subset(exchanges, normalize_exchanges, "exchange")
    if not norm_exchanges:
        raise ValueError("at least one exchange must be selected")
    norm_cap = _validate_cap(cap)

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT INTO universe_selection (id, themes, exchanges, cap, updated_at)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    themes=excluded.themes,
                    exchanges=excluded.exchanges,
                    cap=excluded.cap,
                    updated_at=excluded.updated_at
                """,
                (
                    json.dumps(norm_themes),
                    json.dumps(norm_exchanges),
                    norm_cap,
                    _utcnow_iso(),
                ),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return {"themes": norm_themes, "exchanges": norm_exchanges, "cap": norm_cap}


def _validate_subset(value: object, normalize, label: str) -> list[str]:
    """Normalise ``value`` and reject any supplied entry that was dropped.

    A dropped entry means the caller passed an unrecognised theme/exchange; that
    is a hard validation error rather than a silent filter, so callers see a 422.
    """
    supplied = _count_supplied(value)
    normalized = normalize(value)
    if len(normalized) != supplied:
        raise ValueError(f"selection contains an unknown {label}")
    return normalized


def _count_supplied(value: object) -> int:
    """Count distinct case/space-insensitive entries the caller actually passed."""
    if value is None:
        return 0
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return 0
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        key = item.strip().lower()
        if key:
            seen.add(key)
    return len(seen)


def _validate_cap(cap: object) -> int:
    # bool is an int subclass — reject it explicitly so True/False can't pose as 1/0.
    if isinstance(cap, bool):
        raise ValueError("cap must be an integer")
    try:
        value = int(cap)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError("cap must be an integer") from exc
    if not (MIN_CAP <= value <= MAX_CAP):
        raise ValueError(f"cap must be between {MIN_CAP} and {MAX_CAP}")
    return value


def _loads(raw: object) -> object:
    """Parse a stored JSON column; tolerate a bare string or NULL."""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return raw
    return raw
