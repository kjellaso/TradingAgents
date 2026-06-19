"""Pure-Python, no-LLM scheduler that enqueues analysis jobs into the store.

This is part of the app half of TradingAgents (see :mod:`app`). It runs free as
a CLI or cron job, drops job files into the shared :class:`~app.store.Store`'s
``inbox/``, and never invokes Claude Code or any LLM. The always-on Claude Code
loop picks the jobs up on its own poll cycle.

**Hard constraint:** this module imports *zero* LLM clients. It depends only on
the standard library, ``typer`` (CLI), and :mod:`app.store`. Pulling in
``tradingagents.llm_clients``, ``anthropic``, or ``openai`` here would route the
work onto the paid programmatic billing pool and break the cost model, so it is
forbidden — and guarded by a test (AC8).

Usage::

    # one-off
    python -m app.scheduler enqueue --ticker NVDA --date 2026-06-18

    # from a watchlist file (one entry per line: TICKER or TICKER,asset_type)
    python -m app.scheduler enqueue --from-watchlist watchlist.txt --date 2026-06-18

    # cron-friendly: enqueue everything due per the watchlist + cadence config
    python -m app.scheduler run-schedule --config schedule.json
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from app.sqlite_store import DEFAULT_DB_PATH, SqliteStore, connect
from app.store import Store
from app.strategy import normalize_strategy

__all__ = [
    "enqueue_ticker",
    "enqueue_from_watchlist",
    "load_watchlist",
    "run_schedule",
    "enqueue_rebalance_batch",
    "rebalance_batch_id",
    "guess_asset_type",
    "main",
]

_DATE_FMT = "%Y-%m-%d"


def _today() -> str:
    """Return today's date (UTC) as a ``YYYY-MM-DD`` string."""
    return datetime.now(timezone.utc).strftime(_DATE_FMT)


def _validate_date(trade_date: str) -> str:
    """Return ``trade_date`` if it is a valid ``YYYY-MM-DD`` date, else raise."""
    try:
        datetime.strptime(trade_date, _DATE_FMT)
    except ValueError as exc:
        raise ValueError(f"invalid trade_date {trade_date!r}; expected YYYY-MM-DD") from exc
    return trade_date


def guess_asset_type(ticker: str) -> str:
    """Best-effort asset-type tag for a ticker, without importing CLI/LLM code.

    Intentionally lightweight: a ``-USD`` / ``-USDT`` suffix is treated as
    crypto, everything else as a stock. The analysis loop does the authoritative
    classification; this is only metadata on the queued job.
    """
    upper = ticker.upper()
    if upper.endswith(("-USD", "-USDT", "-USDC")):
        return "crypto"
    return "stock"


def _make_store(root: str | Path | None) -> Store:
    """Construct the SQLite-backed store at ``root`` (a DB path) or the default.

    The historical ``root`` parameter name is kept for CLI/config compatibility;
    under the SQLite backend it names the database file rather than a queue dir.
    """
    return SqliteStore(db_path=root)


def enqueue_ticker(
    ticker: str,
    trade_date: str | None = None,
    *,
    asset_type: str | None = None,
    priority: int = 0,
    reason: str | None = None,
    store: Store | None = None,
    root: str | Path | None = None,
) -> str:
    """Enqueue a single analysis job and return its ``job_id``.

    ``trade_date`` defaults to today (UTC). ``asset_type`` is inferred from the
    ticker when omitted. Pass ``store`` to reuse an existing store, otherwise one
    is created at ``root`` (or the default queue root).
    """
    ticker = ticker.strip().upper()
    if not ticker:
        raise ValueError("ticker must be non-empty")
    trade_date = _validate_date(trade_date or _today())
    store = store or _make_store(root)
    return store.enqueue(
        {
            "ticker": ticker,
            "trade_date": trade_date,
            "asset_type": asset_type or guess_asset_type(ticker),
            "priority": priority,
            "reason": reason or "scheduler",
        }
    )


def load_watchlist(path: str | Path) -> list[dict[str, Any]]:
    """Parse a watchlist file into a list of ``{ticker, asset_type?}`` entries.

    Supported formats:
    - Plain text: one entry per line, ``TICKER`` or ``TICKER,asset_type``.
      Blank lines and ``#`` comments are ignored.
    - JSON: a list of tickers, or a list/`{"watchlist": [...]}` of objects with
      a ``ticker`` (and optional ``asset_type``/``priority``) key.
    """
    path = Path(path)
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []

    if path.suffix == ".json" or text[0] in "[{":
        return _parse_json_watchlist(text)
    return _parse_text_watchlist(text)


def _parse_json_watchlist(text: str) -> list[dict[str, Any]]:
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("watchlist", [])
    entries: list[dict[str, Any]] = []
    for item in data:
        if isinstance(item, str):
            entries.append({"ticker": item.strip().upper()})
        elif isinstance(item, dict) and item.get("ticker"):
            entry = {"ticker": str(item["ticker"]).strip().upper()}
            if item.get("asset_type"):
                entry["asset_type"] = item["asset_type"]
            if item.get("priority") is not None:
                entry["priority"] = item["priority"]
            entries.append(entry)
    return entries


def _parse_text_watchlist(text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        ticker, _, asset_type = line.partition(",")
        entry: dict[str, Any] = {"ticker": ticker.strip().upper()}
        if asset_type.strip():
            entry["asset_type"] = asset_type.strip()
        entries.append(entry)
    return entries


def enqueue_from_watchlist(
    path: str | Path,
    trade_date: str | None = None,
    *,
    priority: int = 0,
    reason: str | None = None,
    store: Store | None = None,
    root: str | Path | None = None,
) -> list[str]:
    """Enqueue one job per watchlist entry; return the list of ``job_id``s."""
    trade_date = _validate_date(trade_date or _today())
    store = store or _make_store(root)
    job_ids: list[str] = []
    for entry in load_watchlist(path):
        job_ids.append(
            enqueue_ticker(
                entry["ticker"],
                trade_date,
                asset_type=entry.get("asset_type"),
                priority=int(entry.get("priority", priority) or 0),
                reason=reason or "watchlist",
                store=store,
            )
        )
    return job_ids


def run_schedule(
    config: str | Path | dict[str, Any],
    *,
    now: date | None = None,
    store: Store | None = None,
    root: str | Path | None = None,
) -> list[str]:
    """Enqueue jobs that are due per a watchlist + cadence config.

    ``config`` is a path to JSON (or an already-parsed dict) of the form::

        {
            "root": "~/.tradingagents/queue",   # optional store root override
            "cadence_days": 1,                    # default re-analysis cadence
            "watchlist": [
                "NVDA",                            # uses default cadence
                {"ticker": "AAPL", "cadence_days": 7, "priority": 5}
            ]
        }

    A ticker is *due* when no done decision or pending/processing job exists for
    today, and its last decision (if any) is at least ``cadence_days`` old. This
    keeps the scheduler idempotent: running it twice in a day enqueues nothing
    the second time. Returns the ``job_id``s enqueued this run.
    """
    cfg = config if isinstance(config, dict) else json.loads(Path(config).read_text("utf-8"))
    store = store or _make_store(cfg.get("root", root))
    today = now or datetime.now(timezone.utc).date()
    trade_date = today.strftime(_DATE_FMT)
    default_cadence = int(cfg.get("cadence_days", 1))

    enqueued: list[str] = []
    for raw_entry in cfg.get("watchlist", []):
        entry = {"ticker": raw_entry} if isinstance(raw_entry, str) else dict(raw_entry)
        ticker = str(entry["ticker"]).strip().upper()
        cadence = int(entry.get("cadence_days", default_cadence))
        if not _is_due(store, ticker, today, cadence):
            continue
        enqueued.append(
            enqueue_ticker(
                ticker,
                trade_date,
                asset_type=entry.get("asset_type"),
                priority=int(entry.get("priority", 0) or 0),
                reason=entry.get("reason", "schedule"),
                store=store,
            )
        )
    return enqueued


def _is_due(store: Store, ticker: str, today: date, cadence_days: int) -> bool:
    """Return whether ``ticker`` should be (re)analysed as of ``today``.

    Reads the store through its interface (no filesystem coupling): not due if a
    job for today is already open (inbox/processing), or if the most recent
    decision is newer than ``cadence_days``.
    """
    if store.has_open_job(ticker, today.strftime(_DATE_FMT)):
        return False

    last_decision = store.latest_decision_date(ticker)
    if last_decision is None:
        return True
    return (today - last_decision).days >= cadence_days


# --- Rebalance batches -----------------------------------------------------
#
# A rebalance is decomposed (architect synthesis) into N per-ticker ``single``
# analysis jobs (run by the LLM loop) + one deterministic ``rebalance-apply``
# job (pure Python, no LLM). Both ``POST /analyze`` and the cron cadence call
# ``enqueue_rebalance_batch`` so the enqueue logic lives in exactly one place.

_REBALANCE_SUFFIX = "rebal"


def rebalance_batch_id(trade_date: str) -> str:
    """Deterministic daily rebalance batch id.

    Using a stable id per ``trade_date`` makes re-enqueue idempotent at the
    ``jobs.id`` level (the apply job is ``{batch_id}_apply``), so a same-day
    retry upserts rather than duplicating.
    """
    return f"{trade_date}_{_REBALANCE_SUFFIX}"


def _ensure_batch_row(
    store: SqliteStore, batch_id: str, trade_date: str, strategy: str = "value"
) -> None:
    """Seed the ``batches`` row with the real ``trade_date`` (idempotent).

    Routed through ``store._write`` so it takes the store's write lock and its
    ``BEGIN IMMEDIATE``/retry handling. A raw ``BEGIN IMMEDIATE`` directly on
    ``store._conn`` would bypass that lock and, under the shared-store-across-
    threads model the API uses, two threads could interleave their transactions
    on the one connection ("cannot start a transaction within a transaction").

    ``rebalance_apply`` only ever upserts the batch ``status``/``defer_count`` —
    never ``trade_date`` — so seeding it here preserves the date its re-enqueue
    path relies on.
    """
    store._write(
        lambda c: c.execute(
            """
            INSERT INTO batches (batch_id, trade_date, status, strategy, defer_count, created_at)
            VALUES (?, ?, 'open', ?, 0, ?)
            ON CONFLICT(batch_id) DO UPDATE SET
                trade_date=excluded.trade_date, strategy=excluded.strategy
            """,
            (batch_id, trade_date, strategy, datetime.now(timezone.utc).isoformat()),
        )
    )


def _open_rebalance_batch(conn: sqlite3.Connection, trade_date: str) -> str | None:
    """Return the batch_id of an already-open rebalance-apply for ``trade_date``."""
    row = conn.execute(
        "SELECT batch_id FROM jobs WHERE kind='rebalance-apply' AND trade_date=? "
        "AND status IN ('pending','in_progress') LIMIT 1",
        (trade_date,),
    ).fetchone()
    return row["batch_id"] if row else None


def enqueue_rebalance_batch(
    universe: Iterable[str | dict[str, Any]],
    trade_date: str | None = None,
    *,
    store: SqliteStore | None = None,
    root: str | Path | None = None,
    priority: int = 0,
    reason: str = "rebalance",
    strategy: str = "value",
) -> str:
    """Enqueue a rebalance batch and return its ``batch_id`` (NO LLM).

    Creates the batch row, enqueues one ``single`` job per universe ticker
    (tagged with the shared ``batch_id``) and one ``rebalance-apply`` job.
    Idempotent per ``trade_date``: a second *open* rebalance-apply for the same
    date is rejected by the store's partial unique index; we catch the
    ``IntegrityError`` and return the already-open batch instead of duplicating.
    ``universe`` entries may be bare tickers or ``{ticker, asset_type?, priority?}``.
    """
    trade_date = _validate_date(trade_date or _today())
    strategy = normalize_strategy(strategy)
    store = store or _make_store(root)
    if not isinstance(store, SqliteStore):  # pragma: no cover - defensive
        raise TypeError("enqueue_rebalance_batch requires the SqliteStore backend")

    batch_id = rebalance_batch_id(trade_date)

    # Reads use a DEDICATED short-lived connection, never the store's shared
    # ``_conn``: the API shares one SqliteStore across FastAPI threadpool workers,
    # and concurrent ``execute`` on a single sqlite3 connection object from
    # multiple threads is unsafe (it raced/crashed under load). Separate WAL
    # connections + busy_timeout is the thread-safe pattern; the store's own
    # writes stay serialized by its ``_write_lock``.
    def _open_for_date() -> str | None:
        rconn = connect(store.db_path)
        try:
            return _open_rebalance_batch(rconn, trade_date)
        finally:
            rconn.close()

    # Idempotency (the common case): if a rebalance-apply is already open
    # (pending OR in_progress) for this date, return it WITHOUT re-enqueuing.
    # The apply job id is deterministic ({batch_id}_apply), so re-enqueuing would
    # hit enqueue's ON CONFLICT(id) upsert and reset an in-flight job back to
    # pending — resurrecting it for a second claim. One rebalance per day.
    existing = _open_for_date()
    if existing:
        return existing

    _ensure_batch_row(store, batch_id, trade_date, strategy)

    seen: set[str] = set()
    for raw in universe:
        entry = {"ticker": raw} if isinstance(raw, str) else dict(raw)
        ticker = str(entry.get("ticker", "")).strip().upper()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        store.enqueue(
            {
                "kind": "single",
                "ticker": ticker,
                "trade_date": trade_date,
                "batch_id": batch_id,
                "asset_type": entry.get("asset_type") or guess_asset_type(ticker),
                "priority": int(entry.get("priority", priority) or 0),
                "reason": reason,
            }
        )

    # Fix the barrier target BEFORE the apply job is claimable. The
    # rebalance-apply barrier gates on ``batches.n_universe`` (NULL -> defer),
    # so this non-screen path must set it explicitly to the deduped single
    # count, exactly as the screen fan-out sets it atomically. Without this the
    # apply job would defer forever (NULL) and eventually abort.
    store._write(
        lambda c: c.execute(
            "UPDATE batches SET n_universe=? WHERE batch_id=?",
            (len(seen), batch_id),
        )
    )

    try:
        store.enqueue(
            {
                "kind": "rebalance-apply",
                "trade_date": trade_date,
                "batch_id": batch_id,
                "priority": priority,
                "reason": reason,
            }
        )
    except sqlite3.IntegrityError:
        # Another open rebalance-apply already exists for this trade_date (the
        # partial unique index fired). Return that batch — one rebalance per day.
        return _open_for_date() or batch_id
    return batch_id


# --- CLI ------------------------------------------------------------------
#
# typer is imported lazily inside ``main()`` so that merely importing this
# module (e.g. for the helper functions, or in the AC8 no-LLM test) stays
# dependency-light and side-effect free.


def _build_app():  # pragma: no cover - thin typer wiring
    import typer

    cli = typer.Typer(
        add_completion=False,
        help="Enqueue TradingAgents analysis jobs (no LLM).",
    )

    @cli.command()
    def enqueue(
        ticker: str = typer.Option(None, "--ticker", "-t", help="Ticker symbol, e.g. NVDA."),
        date_: str = typer.Option(
            None, "--date", "-d", help="Trade date YYYY-MM-DD (default: today UTC)."
        ),
        from_watchlist: str = typer.Option(
            None, "--from-watchlist", help="Path to a watchlist file to enqueue in bulk."
        ),
        asset_type: str = typer.Option(None, "--asset-type", help="Override the asset type."),
        priority: int = typer.Option(0, "--priority", "-p", help="Higher runs first."),
        reason: str = typer.Option(None, "--reason", help="Why this job was enqueued."),
        root: str = typer.Option(
            None, "--root", help=f"SQLite DB path (default: {DEFAULT_DB_PATH})."
        ),
    ) -> None:
        """Enqueue a single ticker or a whole watchlist."""
        if not ticker and not from_watchlist:
            raise typer.BadParameter("provide --ticker or --from-watchlist")

        if from_watchlist:
            job_ids = enqueue_from_watchlist(
                from_watchlist, date_, priority=priority, reason=reason, root=root
            )
            typer.echo(f"enqueued {len(job_ids)} job(s): {', '.join(job_ids)}")
            return

        job_id = enqueue_ticker(
            ticker, date_, asset_type=asset_type, priority=priority, reason=reason, root=root
        )
        typer.echo(f"enqueued {job_id}")

    @cli.command(name="run-schedule")
    def run_schedule_cmd(
        config: str = typer.Option(..., "--config", "-c", help="Path to schedule JSON config."),
        root: str = typer.Option(None, "--root", help="Queue root override."),
    ) -> None:
        """Enqueue all jobs that are due per the schedule config (cron-friendly)."""
        job_ids = run_schedule(config, root=root)
        typer.echo(f"enqueued {len(job_ids)} due job(s): {', '.join(job_ids) or '(none)'}")

    return cli


def main() -> None:
    """Console entrypoint: build and run the typer CLI."""
    _build_app()()


if __name__ == "__main__":
    main()
