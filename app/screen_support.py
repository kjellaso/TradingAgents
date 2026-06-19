"""Deterministic, zero-LLM glue for the ``trade-screen`` Claude Code skill.

The ``trade-screen`` skill is the discovery-only LLM step the interactive loop
runs for a claimed ``kind=screen`` job: it proposes ≤cap candidate tickers that
fit the user's theme/exchange selection, then this module's deterministic
helpers validate, cap, commit, and atomically fan them out into the existing
rebalance pipeline. As with :mod:`app.loop_support`, the *LLM* lives in the
skill prose; everything that must stay deterministic, crash-safe, and unit
testable lives here.

The load-bearing guarantees (plan S1/S2):

- **(S1) Exactly-once discovery.** :func:`commit_universe` writes one
  ``screen_universe(batch_id PK)`` row (txn A). A reclaimed screen job that finds
  the row via :func:`get_committed_universe` SKIPS the LLM and re-runs only the
  deterministic fan-out — so discovery is replay-safe.
- **(S2) Atomic fan-out.** :func:`fan_out` is a thin wrapper over
  :meth:`~app.sqlite_store.SqliteStore.enqueue_screened_batch`, which writes the
  N single jobs + the apply job + ``batches.n_universe`` + the screen-job ``done``
  marking in ONE transaction.

Kept dependency-free of LLM clients — it imports only the deterministic
``themes``/``exchanges``/``universe`` helpers and the stdlib SQLite ``connect``
helper. The price fetcher used by :func:`validate_and_cap` defaults to
:func:`app.triggers.default_price_fetcher` (lazily imported, offline-mockable).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from app.exchanges import exchange_of, suffix_for
from app.sqlite_store import connect
from app.strategy import DEFAULT_STRATEGY
from app.themes import theme_brief
from app.universe import get_selection

# Upper bound on stored per-ticker LLM rationale text (defensive — the audit
# column is free text from the screener; cap it so a runaway proposal can't
# write unbounded rows).
_MAX_RATIONALE_LEN = 2000

__all__ = [
    "screen_brief_for_job",
    "get_committed_universe",
    "validate_and_cap",
    "commit_universe",
    "fan_out",
]

# A price fetcher takes (ticker, as_of_date) and returns the close price or None.
PriceFetcher = Callable[[str, str], "float | None"]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _selection_for_job(
    job: dict[str, Any], db_path: str | os.PathLike[str] | None
) -> dict[str, Any]:
    """Resolve the ``{themes, exchanges, cap}`` scope for a screen ``job``.

    A theme/exchange/cap supplied directly on the job wins; otherwise the durable
    ``universe_selection`` singleton (via :func:`app.universe.get_selection`) is
    used. This lets the API pin a snapshot onto the job while still defaulting to
    the persisted selection.
    """
    selection = get_selection(db_path)
    themes = job.get("themes")
    exchanges = job.get("exchanges")
    cap = job.get("cap")
    return {
        "themes": themes if themes is not None else selection["themes"],
        "exchanges": exchanges if exchanges is not None else selection["exchanges"],
        "cap": int(cap) if cap is not None else int(selection["cap"]),
    }


def screen_brief_for_job(
    job: dict[str, Any], db_path: str | os.PathLike[str] | None = None
) -> str:
    """Compose the discovery brief for a claimed ``kind=screen`` job (NO LLM).

    Combines the theme directive (:func:`app.themes.theme_brief`), the selected
    listing exchanges, the per-run cap, and an explicit instruction to emit each
    ticker WITH the correct Yahoo-style exchange suffix. The brief is fully
    deterministic given the job's (or the persisted) selection.
    """
    selection = _selection_for_job(job, db_path)
    themes = selection["themes"]
    exchanges = list(selection["exchanges"])
    cap = selection["cap"]

    lines: list[str] = []
    brief = theme_brief(themes)
    if brief:
        lines.append(brief)

    # Describe the allowed exchanges and the suffix each ticker must carry.
    exchange_lines = []
    for code in exchanges:
        suffix = suffix_for(code)
        if suffix:
            exchange_lines.append(f"  - {code}: append the suffix '{suffix}'")
        else:
            exchange_lines.append(f"  - {code}: no suffix (US-listed)")
    lines.append(
        "LISTING EXCHANGES. Only propose companies listed on these exchanges, "
        "and emit EACH ticker WITH the correct Yahoo-style suffix:\n"
        + "\n".join(exchange_lines)
    )

    lines.append(
        f"CAP. Propose AT MOST {cap} tickers, ranked best-first. Each must be a "
        "real, currently-listed company resolvable to a live price."
    )
    return "\n\n".join(lines)


def get_committed_universe(
    batch_id: str, db_path: str | os.PathLike[str] | None = None
) -> list[str] | None:
    """Return the already-committed universe for ``batch_id`` (S1 no-op gate).

    Reads the authoritative ``screen_universe`` row. Returns the list of suffixed
    tickers if present (so a reclaimed screen job SKIPS the LLM), or ``None`` if
    discovery has not committed yet.
    """
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT tickers FROM screen_universe WHERE batch_id=?", (batch_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None or row["tickers"] is None:
        return None
    try:
        value = json.loads(row["tickers"])
    except (ValueError, TypeError):
        return None
    if not isinstance(value, list):
        return None
    return [str(t) for t in value]


def validate_and_cap(
    tickers: list[str],
    exchanges: list[str],
    cap: int,
    price_fetcher: PriceFetcher | None = None,
) -> tuple[list[str], int]:
    """Validate proposed ``tickers`` against the scope; return ``(kept, drops)``.

    A ticker is KEPT only when (a) its suffix maps to one of the selected
    ``exchanges`` (via :func:`app.exchanges.exchange_of`) AND (b) it resolves to a
    strictly-positive price via ``price_fetcher``. The kept list is order-
    preserving de-duplicated. ``drops`` is how many *distinct* probed tickers were
    rejected (suffix or unresolvable price) — a money-correctness guard against
    hallucinated/wrong-suffix names. It does NOT include candidates skipped once
    ``cap`` is reached (those are not "drops", just untaken slack).

    To bound work, the expensive per-ticker price probe stops once ``cap`` valid
    names are found (or after ``cap * 3`` probes), so an over-long proposal from
    the LLM screener cannot trigger an unbounded number of price fetches before
    the cap is applied.

    ``price_fetcher`` defaults to :func:`app.triggers.default_price_fetcher`
    (lazily imported so importing this module pulls in no heavy dependency).
    """
    if price_fetcher is None:
        from app.triggers import default_price_fetcher

        price_fetcher = default_price_fetcher

    allowed = {str(c).strip().upper() for c in exchanges}
    as_of = datetime.now(timezone.utc).date().isoformat()
    # Probe at most cap*3 suffix-valid candidates so price-unresolvable names can
    # be backfilled without an unbounded fetch storm (MEDIUM: probe-before-cap).
    max_probes = max(cap * 3, cap)

    seen: set[str] = set()
    kept: list[str] = []
    dropped = 0
    probed = 0
    for raw in tickers:
        if len(kept) >= cap or probed >= max_probes:
            break
        ticker = str(raw).strip().upper()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        if exchange_of(ticker) not in allowed:
            dropped += 1
            continue
        probed += 1
        price = price_fetcher(ticker, as_of)
        if price is None or price <= 0:
            dropped += 1
            continue
        kept.append(ticker)

    return kept[:cap], dropped


def commit_universe(
    batch_id: str,
    tickers: list[str],
    rows: list[dict[str, Any]] | None = None,
    db_path: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Commit the screened universe for ``batch_id`` (txn A, S1 no-op gate).

    Writes the authoritative ``screen_universe`` row (PK on ``batch_id``,
    idempotent via ``ON CONFLICT(batch_id) DO NOTHING``) plus one ``screen_results``
    audit row per ``rows`` entry, all in ONE ``BEGIN IMMEDIATE``…commit. Returns
    the committed ``tickers``. Idempotent: a second call for the same ``batch_id``
    is a no-op on ``screen_universe`` (the audit rows are only written when the
    universe is first committed, so a re-commit never duplicates them).

    Each ``rows`` entry may carry ``ticker``/``theme``/``exchange``/``rationale``.
    """
    rows = rows or []
    payload = json.dumps([str(t) for t in tickers])
    now = _utcnow_iso()

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # First-commit-wins. If the row already exists this is a no-op, so a
            # reclaimed job that re-enters commit never duplicates audit rows.
            cur = conn.execute(
                """
                INSERT INTO screen_universe (batch_id, tickers, status, created_at)
                VALUES (?, ?, 'committed', ?)
                ON CONFLICT(batch_id) DO NOTHING
                """,
                (batch_id, payload, now),
            )
            if cur.rowcount:
                for row in rows:
                    conn.execute(
                        """
                        INSERT INTO screen_results
                            (batch_id, ticker, theme, exchange, rationale, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            batch_id,
                            row.get("ticker"),
                            row.get("theme"),
                            row.get("exchange"),
                            # Cap the free-text LLM rationale so a runaway screener
                            # can't write unbounded audit text (defensive).
                            (str(row["rationale"])[:_MAX_RATIONALE_LEN]
                             if row.get("rationale") is not None else None),
                            now,
                        ),
                    )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return [str(t) for t in tickers]


def fan_out(
    batch_id: str,
    trade_date: str,
    universe: list[str],
    strategy: str = DEFAULT_STRATEGY,
    screen_job_id: str | None = None,
    db_path: str | os.PathLike[str] | None = None,
) -> int:
    """Atomically fan out the screened ``universe`` (txn B, S2). NO LLM.

    Thin wrapper over :meth:`~app.sqlite_store.SqliteStore.enqueue_screened_batch`,
    which in ONE transaction enqueues the N single jobs + the rebalance-apply job,
    sets ``batches.n_universe``, and marks the screen job ``done``. Idempotent on
    re-run. Returns the committed ``n_universe``.
    """
    from app.sqlite_store import SqliteStore

    store = SqliteStore(db_path=db_path)
    try:
        return store.enqueue_screened_batch(
            batch_id, trade_date, universe, strategy=strategy, screen_job_id=screen_job_id
        )
    finally:
        store.close()
