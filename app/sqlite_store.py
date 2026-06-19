"""SQLite-backed :class:`~app.store.Store` for the TradingAgents job queue.

This is the v2 backend that replaces the file-backed :class:`~app.store.FileStore`
as the production store. It keeps the *exact same* :class:`~app.store.Store`
contract — enqueue/claim/write_decision/fail/write_outcome/reclaim_stale plus
the read/query API (``list_decisions`` … ``has_open_job``) — so every consumer
(scheduler, triggers, outcomes, dashboard/api, loop) works unchanged.

Why SQLite over the file store:

- **One DB for everything.** Jobs, decisions, outcomes *and* the paper-portfolio
  ledger (positions/trades/cash) and rebalance batches live in a single file, so
  a rebalance can compute orders and mutate the ledger in one transaction.
- **Real idempotency, enforced by the DB.** ``jobs.id`` is the primary key, and a
  *partial* unique index guarantees at most one open ``rebalance-apply`` job per
  ``trade_date`` — closing the TOCTOU race on two near-simultaneous ``POST
  /analyze`` clicks at the storage layer instead of relying on an app-level check.
- **Crash-safe concurrent claim.** ``claim`` runs ``BEGIN IMMEDIATE`` and flips
  one ``pending`` row to ``in_progress`` in a single transaction, so two loop
  processes racing for the last job yield exactly one winner with no double-claim.

**Concurrency model (WAL).** The no-LLM app process (``enqueue`` via ``POST
/analyze``) and the interactive ``claude`` session (``claim``/``write_decision``/
``fail``/rebalance ``apply``) write the same DB concurrently. WAL still allows
only one writer at a time DB-wide, so every mutation takes a short ``BEGIN
IMMEDIATE``…commit and we set ``busy_timeout`` plus a bounded ``SQLITE_BUSY``
retry on the hot write paths (``enqueue``/``claim``). The accurate invariant is
*single ledger-mutator* (only the rebalance apply step touches
positions/trades/ledger_meta); ``jobs``/``batches`` are legitimately multi-writer.

Like the file store, this module imports **zero** LLM clients — it is pure
stdlib (``sqlite3``) so the no-LLM half of the system stays on the free tier.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

from app.store import Store, _parse_date, _utcnow_iso, make_job_id
from app.strategy import DEFAULT_STRATEGY

__all__ = ["SqliteStore", "DEFAULT_DB_PATH", "connect"]

#: Default location of the single production SQLite database.
DEFAULT_DB_PATH = Path.home() / ".tradingagents" / "tradingagents.db"

# How long SQLite waits on a locked DB before raising ``SQLITE_BUSY``.
_BUSY_TIMEOUT_MS = 5000
# Bounded application-level retry on the hot write paths, on top of busy_timeout.
_BUSY_RETRIES = 5
_BUSY_RETRY_SLEEP_S = 0.05

# Job lifecycle states. The ``status`` column stores exactly one of these; it is
# the SQLite analogue of which directory a FileStore job lived in.
_PENDING = "pending"
_IN_PROGRESS = "in_progress"
_DONE = "done"
_FAILED = "failed"

# Columns of the ``jobs`` row surfaced back to callers (claim/payload shape).
# Mirrors the dict FileStore.enqueue persisted so consumers see an identical job.
_JOB_PAYLOAD_COLUMNS = (
    "id",
    "kind",
    "ticker",
    "trade_date",
    "batch_id",
    "asset_type",
    "priority",
    "reason",
    "created_at",
)


def connect(db_path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """Open a tuned connection to the TradingAgents SQLite DB.

    Other modules (the ledger, the rebalance-apply job, the API) reuse this so
    every connection shares the same pragmas: WAL journaling, a 5s busy timeout,
    enforced foreign keys, and ``Row`` access by column name. The parent
    directory is created eagerly so callers never have to.
    """
    path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        timeout=_BUSY_TIMEOUT_MS / 1000,
        # We manage transactions explicitly (BEGIN IMMEDIATE); disable the
        # implicit one the sqlite3 module would otherwise open before DML.
        isolation_level=None,
        # FastAPI/Starlette run sync endpoints in a threadpool, so the API
        # process reads this connection from worker threads other than the one
        # that opened it. Allow that: every write is a single short
        # BEGIN IMMEDIATE…commit (serialized by SQLite's own locking + WAL +
        # busy_timeout), so cross-thread use is safe for our access pattern.
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    # Order matters: set busy_timeout FIRST so the journal_mode=WAL switch (which
    # briefly needs an exclusive moment) waits for a concurrent writer instead of
    # failing instantly with "database is locked". Many SqliteStore() instances
    # may be constructed concurrently (one per thread/process); without this the
    # WAL pragma races and raises on a contended DB. WAL is a persistent DB
    # property, so re-setting it on every connect is a cheap no-op once enabled.
    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class SqliteStore(Store):
    """SQLite implementation of the :class:`~app.store.Store` contract.

    A single connection per instance (each consumer/process makes its own). WAL
    mode plus ``busy_timeout`` let multiple processes share one DB file safely.
    """

    def __init__(self, db_path: str | os.PathLike[str] | None = None) -> None:
        """Open/create the DB at ``db_path`` (default :data:`DEFAULT_DB_PATH`)."""
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self._conn = connect(self.db_path)
        # Serialize writes on THIS connection. Each consumer/process normally
        # owns its own SqliteStore, but the API/dashboard shares one instance
        # across FastAPI threadpool workers; the lock guarantees two threads can
        # never interleave BEGIN IMMEDIATE/COMMIT on the one connection (which
        # would corrupt transaction state) even if a write endpoint is added.
        self._write_lock = threading.Lock()
        self._create_schema()

    # -- connection / schema -------------------------------------------------

    def close(self) -> None:
        """Close the underlying connection (tests use this to free temp DBs)."""
        self._conn.close()

    def _create_schema(self) -> None:
        # Idempotent: safe to call on every open. ``executescript`` runs its own
        # implicit transaction, which is fine for DDL.
        self._conn.executescript(_SCHEMA_SQL)
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after a DB was first created.

        ``CREATE TABLE IF NOT EXISTS`` never alters an existing table, so a DB
        created before a column existed would be missing it (and inserts would
        fail at runtime). These idempotent ``ADD COLUMN``s with constant defaults
        bring older DBs forward without a data migration.
        """
        self._ensure_column("batches", "strategy", "TEXT NOT NULL DEFAULT 'value'")
        self._ensure_column("batches", "defer_count", "INTEGER NOT NULL DEFAULT 0")
        # Per-batch screened universe size, set atomically by the screen fan-out.
        # NULLABLE on purpose: NULL means "fan-out not committed yet" so the
        # rebalance-apply barrier defers (it must NOT treat an absent count as 0).
        # Intentionally distinct from ``rebalances.n_universe`` (NOT NULL DEFAULT
        # 0), which is a terminal audit count on a different table.
        self._ensure_column("batches", "n_universe", "INTEGER")

    def _ensure_column(self, table: str, column: str, decl: str) -> None:
        cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    # -- transaction / retry helpers -----------------------------------------

    def _write(self, fn):
        """Run ``fn(conn)`` inside a ``BEGIN IMMEDIATE``…commit, retrying on BUSY.

        ``BEGIN IMMEDIATE`` takes the write lock up front so we never start a
        read, mutate, and then deadlock upgrading to a writer. A bounded retry
        rides on top of ``busy_timeout`` for the rare case it still trips —
        every write here is idempotent or transactional, so a retry is safe.

        The thread lock serializes writers on this connection. Each attempt also
        defensively clears any transaction left open by a prior failure: in
        SQLite a ``COMMIT`` that itself hits BUSY leaves the transaction OPEN, so
        without this the next ``BEGIN IMMEDIATE`` would raise "cannot start a
        transaction within a transaction" and lose the write.
        """
        with self._write_lock:
            last_exc: sqlite3.OperationalError | None = None
            for attempt in range(_BUSY_RETRIES):
                # Clear a transaction a previous failed attempt may have left open.
                if self._conn.in_transaction:
                    self._safe_rollback()
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    try:
                        result = fn(self._conn)
                        self._conn.execute("COMMIT")
                        return result
                    except BaseException:
                        self._safe_rollback()
                        raise
                except sqlite3.OperationalError as exc:
                    if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                        last_exc = exc
                        time.sleep(_BUSY_RETRY_SLEEP_S * (attempt + 1))
                        continue
                    raise
            assert last_exc is not None
            raise last_exc

    def _safe_rollback(self) -> None:
        """Roll back the current transaction, never raising.

        A failed ``ROLLBACK`` must not mask the original error nor wedge the
        connection with a still-open transaction across retries.
        """
        with contextlib.suppress(sqlite3.OperationalError):
            self._conn.execute("ROLLBACK")

    # -- Store interface: writes ---------------------------------------------

    def enqueue(self, job: dict[str, Any]) -> str:
        kind = job.get("kind") or "single"
        trade_date = job.get("trade_date")
        ticker = job.get("ticker")
        batch_id = job.get("batch_id")
        if not trade_date:
            raise ValueError("job must include a non-empty 'trade_date'")
        if kind == "single" and not ticker:
            raise ValueError("a 'single' job must include a non-empty 'ticker'")

        job_id = make_job_id(ticker, trade_date, kind=kind, batch_id=batch_id)
        record = {
            "id": job_id,
            "kind": kind,
            "ticker": ticker,
            "trade_date": trade_date,
            "batch_id": batch_id,
            "asset_type": job.get("asset_type"),
            "priority": int(job.get("priority", 0) or 0),
            "reason": job.get("reason"),
            "created_at": job.get("created_at") or _utcnow_iso(),
        }

        def _do(conn: sqlite3.Connection) -> None:
            # Idempotent re-enqueue: same job_id overwrites in place (matching
            # FileStore, whose re-enqueue drops a fresh pending inbox file).
            # Re-enqueue DELIBERATELY resets lifecycle to pending (clearing
            # claimed_at/finished_at/error) so a re-queue is claimable again;
            # exactly-once is still guaranteed by the decisions PK, so a
            # resurrected-then-reclaimed job that was already decided is a no-op.
            conn.execute(
                """
                INSERT INTO jobs
                    (id, kind, ticker, trade_date, batch_id, asset_type,
                     priority, reason, created_at, status, claimed_at, finished_at)
                VALUES
                    (:id, :kind, :ticker, :trade_date, :batch_id, :asset_type,
                     :priority, :reason, :created_at, 'pending', NULL, NULL)
                ON CONFLICT(id) DO UPDATE SET
                    kind=excluded.kind,
                    ticker=excluded.ticker,
                    trade_date=excluded.trade_date,
                    batch_id=excluded.batch_id,
                    asset_type=excluded.asset_type,
                    priority=excluded.priority,
                    reason=excluded.reason,
                    created_at=excluded.created_at,
                    status='pending',
                    claimed_at=NULL,
                    finished_at=NULL,
                    error=NULL
                """,
                record,
            )

        self._write(_do)
        return job_id

    def claim(self) -> dict[str, Any] | None:
        """Atomically flip one pending job to in_progress and return its payload.

        Highest priority first, then oldest ``id`` for stable FIFO-ish order —
        identical ordering to FileStore. The select+update run inside one
        ``BEGIN IMMEDIATE`` so two racing claimers can never take the same row.
        """

        def _do(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE status = 'pending'
                ORDER BY priority DESC, id ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE jobs SET status='in_progress', claimed_at=? WHERE id=?",
                (_utcnow_iso(), row["id"]),
            )
            return self._job_payload(row)

        return self._write(_do)

    def write_decision(self, job_id: str, decision: dict[str, Any]) -> None:
        # Fast-path pre-check outside the txn (cheap, common case); the real
        # exactly-once backstop is the decisions.job_id PRIMARY KEY checked
        # inside the write txn below.
        existing = self._conn.execute(
            "SELECT 1 FROM decisions WHERE job_id=?", (job_id,)
        ).fetchone()
        if existing is not None:
            raise FileExistsError(f"decision already written for job_id={job_id!r}")

        raw = decision.get("raw", decision)

        def _do(conn: sqlite3.Connection) -> None:
            # Read the job context INSIDE the txn so ticker/trade_date/kind are a
            # consistent snapshot with the decision write (no read-then-write
            # TOCTOU against a concurrent fail()/re-enqueue of the same job).
            job_row = conn.execute(
                "SELECT * FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            job = dict(job_row) if job_row is not None else {"id": job_id}
            record = {
                "job_id": job_id,
                "kind": decision.get("kind") or job.get("kind") or "single",
                "ticker": decision.get("ticker") or job.get("ticker"),
                "trade_date": decision.get("trade_date") or job.get("trade_date"),
                "rating": decision.get("rating"),
                "executive_summary": decision.get("executive_summary"),
                "investment_thesis": decision.get("investment_thesis"),
                "price_target": decision.get("price_target"),
                "time_horizon": decision.get("time_horizon"),
                # default=str so a stray non-JSON value never raises mid-txn and
                # discards a completed analysis (parity with write_outcome).
                "raw": json.dumps(raw, sort_keys=True, default=str),
                "decided_at": _utcnow_iso(),
            }
            # Re-check via the INSERT itself so two racing writers can't both pass
            # the pre-check; the PRIMARY KEY on decisions.job_id is the backstop.
            try:
                conn.execute(
                    """
                    INSERT INTO decisions
                        (job_id, kind, ticker, trade_date, rating,
                         executive_summary, investment_thesis, price_target,
                         time_horizon, raw, decided_at)
                    VALUES
                        (:job_id, :kind, :ticker, :trade_date, :rating,
                         :executive_summary, :investment_thesis, :price_target,
                         :time_horizon, :raw, :decided_at)
                    """,
                    record,
                )
            except sqlite3.IntegrityError as exc:
                raise FileExistsError(
                    f"decision already written for job_id={job_id!r}"
                ) from exc
            conn.execute(
                "UPDATE jobs SET status='done', finished_at=? WHERE id=?",
                (_utcnow_iso(), job_id),
            )

        self._write(_do)

    def fail(self, job_id: str, error: str) -> None:
        def _do(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT id FROM jobs WHERE id=?", (job_id,)).fetchone()
            now = _utcnow_iso()
            if row is None:
                # Tolerate failing a job with no row (parity with FileStore,
                # which writes a failed marker even for an unknown id). The empty
                # trade_date is a deliberate sentinel: the column is NOT NULL and
                # we have no date for an unknown job; such stub rows only ever
                # surface as a 'failed' count, never in a date-scoped query.
                conn.execute(
                    """
                    INSERT INTO jobs (id, kind, trade_date, status, error, finished_at)
                    VALUES (?, 'single', '', 'failed', ?, ?)
                    """,
                    (job_id, error, now),
                )
                return
            conn.execute(
                "UPDATE jobs SET status='failed', error=?, finished_at=? WHERE id=?",
                (error, now, job_id),
            )

        self._write(_do)

    def write_outcome(self, job_id: str, outcome: dict[str, Any]) -> None:
        record = {
            "job_id": job_id,
            "ticker": outcome.get("ticker"),
            "trade_date": outcome.get("trade_date"),
            "holding_days": outcome.get("holding_days"),
            "raw_return": outcome.get("raw_return"),
            "alpha_return": outcome.get("alpha_return"),
            "benchmark": outcome.get("benchmark"),
            "resolved_at": outcome.get("resolved_at") or _utcnow_iso(),
            "raw": json.dumps(outcome, sort_keys=True, default=str),
        }

        def _do(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO outcomes
                    (job_id, ticker, trade_date, holding_days, raw_return,
                     alpha_return, benchmark, resolved_at, raw)
                VALUES
                    (:job_id, :ticker, :trade_date, :holding_days, :raw_return,
                     :alpha_return, :benchmark, :resolved_at, :raw)
                ON CONFLICT(job_id) DO UPDATE SET
                    ticker=excluded.ticker,
                    trade_date=excluded.trade_date,
                    holding_days=excluded.holding_days,
                    raw_return=excluded.raw_return,
                    alpha_return=excluded.alpha_return,
                    benchmark=excluded.benchmark,
                    resolved_at=excluded.resolved_at,
                    raw=excluded.raw
                """,
                record,
            )

        self._write(_do)

    def reclaim_stale(self) -> list[str]:
        def _do(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                "SELECT id FROM jobs WHERE status='in_progress' ORDER BY id"
            ).fetchall()
            ids = [r["id"] for r in rows]
            if ids:
                conn.execute(
                    "UPDATE jobs SET status='pending', claimed_at=NULL "
                    "WHERE status='in_progress'"
                )
            return ids

        return self._write(_do)

    def enqueue_screened_batch(
        self,
        batch_id: str,
        trade_date: str,
        universe: list[str],
        strategy: str = DEFAULT_STRATEGY,
        screen_job_id: str | None = None,
    ) -> int:
        """Atomically fan out a screened universe into the rebalance pipeline.

        Inputs are assumed PRE-VALIDATED by the producer (the ``trade-screen``
        skill / ``screen_support.fan_out``): ``universe`` tickers have passed
        ``validate_and_cap`` and ``strategy``/``trade_date`` originate from the
        already-validated batch — this method does not re-run ``normalize_strategy``
        or date validation.

        Implemented as ONE ``_write`` (one ``BEGIN IMMEDIATE``…commit) using RAW
        ``conn.execute`` — NEVER ``self.enqueue`` — because ``_write`` holds a
        non-reentrant lock and issues its own ``BEGIN IMMEDIATE``; nesting
        ``enqueue`` would deadlock / nest the transaction. In the single txn:

        (a) one ``single`` job per ticker, ``ON CONFLICT(id) DO NOTHING`` (NOT
            the resurrecting ``DO UPDATE SET status='pending'`` of
            :meth:`enqueue`) so a re-run never un-completes a done single;
        (b) one ``rebalance-apply`` job, ``ON CONFLICT(id) DO NOTHING`` (also
            respecting the ``ux_open_rebalance_apply`` partial index);
        (c) the ``batches`` row is ensured (created if absent) with
            ``n_universe = len(universe)`` and the given ``strategy``;
        (d) the screen job is marked ``done`` (status + finished_at).

        One transaction ⇒ partial fan-out is impossible and the screen job is
        never ``done`` without its singles + apply + n_universe (S2). Idempotent
        on re-run: ``DO NOTHING`` means a re-run never duplicates or resurrects
        a job. Returns ``len(universe)`` (the committed n_universe).
        """
        from app.scheduler import guess_asset_type

        # Order-preserving dedup; tickers are already validated/capped upstream.
        seen: set[str] = set()
        tickers: list[str] = []
        for raw in universe:
            ticker = str(raw).strip().upper()
            if not ticker or ticker in seen:
                continue
            seen.add(ticker)
            tickers.append(ticker)
        n_universe = len(tickers)
        now = _utcnow_iso()
        apply_id = make_job_id(None, trade_date, kind="rebalance-apply", batch_id=batch_id)

        def _do(conn: sqlite3.Connection) -> int:
            # (c) Ensure the batches row exists with the committed universe size.
            # Mirrors scheduler._ensure_batch_row's INSERT shape. On conflict we
            # ONLY set n_universe — the batch row's strategy/trade_date were set
            # authoritatively by the producer (api._enqueue_screen_job) and must
            # NOT be clobbered: the ``strategy`` arg here is a fallback for the
            # never-in-practice case where the row does not yet exist, and the
            # screen job payload does not carry strategy, so overwriting would
            # silently drop the user's selection (read downstream by
            # orchestrate_support.strategy_brief_for_job).
            conn.execute(
                """
                INSERT INTO batches
                    (batch_id, trade_date, status, strategy, defer_count,
                     n_universe, created_at)
                VALUES (?, ?, 'open', ?, 0, ?, ?)
                ON CONFLICT(batch_id) DO UPDATE SET
                    n_universe=excluded.n_universe
                """,
                (batch_id, trade_date, strategy, n_universe, now),
            )

            # (a) One single job per ticker — DO NOTHING (never resurrect a done
            # single). Column list matches enqueue()'s jobs INSERT exactly.
            for ticker in tickers:
                conn.execute(
                    """
                    INSERT INTO jobs
                        (id, kind, ticker, trade_date, batch_id, asset_type,
                         priority, reason, created_at, status, claimed_at,
                         finished_at)
                    VALUES
                        (?, 'single', ?, ?, ?, ?, 0, 'rebalance', ?, 'pending',
                         NULL, NULL)
                    ON CONFLICT(id) DO NOTHING
                    """,
                    (
                        make_job_id(ticker, trade_date),
                        ticker,
                        trade_date,
                        batch_id,
                        guess_asset_type(ticker),
                        now,
                    ),
                )

            # (b) The single rebalance-apply job — DO NOTHING (respects the
            # ux_open_rebalance_apply partial unique index).
            conn.execute(
                """
                INSERT INTO jobs
                    (id, kind, ticker, trade_date, batch_id, asset_type,
                     priority, reason, created_at, status, claimed_at,
                     finished_at)
                VALUES
                    (?, 'rebalance-apply', NULL, ?, ?, NULL, 0, 'rebalance', ?,
                     'pending', NULL, NULL)
                ON CONFLICT(id) DO NOTHING
                """,
                (apply_id, trade_date, batch_id, now),
            )

            # (d) Mark the screen job done — inside this same txn so it is never
            # done without its singles/apply/n_universe (S2/S5 crash window).
            if screen_job_id:
                conn.execute(
                    "UPDATE jobs SET status='done', finished_at=? WHERE id=?",
                    (now, screen_job_id),
                )

            return n_universe

        return self._write(_do)

    # -- Store interface: reads ----------------------------------------------

    def list_decisions(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM decisions ORDER BY job_id"
        ).fetchall()
        return [self._decision_record(r) for r in rows]

    def get_decision(self, job_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM decisions WHERE job_id=?", (job_id,)
        ).fetchone()
        return self._decision_record(row) if row is not None else None

    def latest_decision(self, ticker: str) -> dict[str, Any] | None:
        row = self._latest_single_decision_row(ticker)
        return self._decision_record(row) if row is not None else None

    def latest_decision_date(self, ticker: str) -> date | None:
        row = self._latest_single_decision_row(ticker)
        return _parse_date(row["trade_date"]) if row is not None else None

    def _latest_single_decision_row(self, ticker: str) -> sqlite3.Row | None:
        # Only single decisions for this exact ticker; newest trade_date wins.
        # trade_date is an ISO YYYY-MM-DD string, so lexical MAX == date MAX.
        return self._conn.execute(
            """
            SELECT * FROM decisions
            WHERE kind='single' AND ticker=?
            ORDER BY trade_date DESC, job_id DESC
            LIMIT 1
            """,
            (ticker,),
        ).fetchone()

    def iter_undecided_outcomes(self) -> Iterator[tuple[str, dict[str, Any]]]:
        rows = self._conn.execute(
            """
            SELECT d.* FROM decisions d
            LEFT JOIN outcomes o ON o.job_id = d.job_id
            WHERE o.job_id IS NULL
              AND d.kind != 'rebalance-apply'
              AND d.kind != 'screen'
            ORDER BY d.job_id
            """
        ).fetchall()
        for row in rows:
            yield row["job_id"], self._decision_record(row)

    def list_outcomes(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM outcomes ORDER BY job_id"
        ).fetchall()
        return [self._outcome_record(r) for r in rows]

    def queue_counts(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
        ).fetchall()
        by_status = {r["status"]: r["n"] for r in rows}
        return {
            "inbox": by_status.get(_PENDING, 0),
            "processing": by_status.get(_IN_PROGRESS, 0),
            "done": by_status.get(_DONE, 0),
            "failed": by_status.get(_FAILED, 0),
        }

    def has_open_job(self, ticker: str, trade_date: str) -> bool:
        job_id = make_job_id(ticker, trade_date)
        row = self._conn.execute(
            "SELECT 1 FROM jobs WHERE id=? AND status IN ('pending','in_progress')",
            (job_id,),
        ).fetchone()
        return row is not None

    # -- row -> dict helpers -------------------------------------------------

    @staticmethod
    def _job_payload(row: sqlite3.Row) -> dict[str, Any]:
        """Project a jobs row onto the same dict shape FileStore.enqueue stored."""
        return {col: row[col] for col in _JOB_PAYLOAD_COLUMNS}

    @staticmethod
    def _decision_record(row: sqlite3.Row) -> dict[str, Any]:
        """Reconstruct a decision dict matching FileStore's decision JSON shape."""
        try:
            raw = json.loads(row["raw"]) if row["raw"] else {}
        except (json.JSONDecodeError, TypeError):
            raw = {}
        return {
            "job_id": row["job_id"],
            "kind": row["kind"] or "single",
            "ticker": row["ticker"],
            "trade_date": row["trade_date"],
            "rating": row["rating"],
            "executive_summary": row["executive_summary"],
            "investment_thesis": row["investment_thesis"],
            "price_target": row["price_target"],
            "time_horizon": row["time_horizon"],
            "raw": raw,
        }

    @staticmethod
    def _outcome_record(row: sqlite3.Row) -> dict[str, Any]:
        """Reconstruct an outcome dict matching FileStore's outcome JSON shape."""
        return {
            "job_id": row["job_id"],
            "ticker": row["ticker"],
            "trade_date": row["trade_date"],
            "holding_days": row["holding_days"],
            "raw_return": row["raw_return"],
            "alpha_return": row["alpha_return"],
            "benchmark": row["benchmark"],
            "resolved_at": row["resolved_at"],
        }


# ---------------------------------------------------------------------------
# Schema. One DB holds the queue (jobs/decisions/outcomes) AND the paper
# portfolio (positions/trades/ledger_meta) and rebalance batches, so the
# rebalance-apply step can compute orders and mutate the ledger in one txn.
# Downstream tasks (ledger, rebalance_apply, api) build on these tables.
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL DEFAULT 'single',
    ticker      TEXT,
    trade_date  TEXT NOT NULL,
    batch_id    TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    priority    INTEGER NOT NULL DEFAULT 0,
    reason      TEXT,
    asset_type  TEXT,
    error       TEXT,
    created_at  TEXT,
    claimed_at  TEXT,
    finished_at TEXT
);

-- At most one OPEN rebalance-apply job per trade_date. This enforces POST
-- /analyze idempotency at the DB layer (closing the TOCTOU race) rather than
-- trusting an app-level check.
CREATE UNIQUE INDEX IF NOT EXISTS ux_open_rebalance_apply
    ON jobs(trade_date)
    WHERE kind = 'rebalance-apply' AND status IN ('pending', 'in_progress');

-- At most one OPEN screen job per trade_date. Backstops the deterministic
-- ``{batch_id}_screen`` id against two near-simultaneous ``POST /analyze`` clicks
-- (reclaim of an interrupted screen job is handled separately by the committed
-- ``screen_universe`` no-op gate).
CREATE UNIQUE INDEX IF NOT EXISTS ux_open_screen
    ON jobs(trade_date)
    WHERE kind = 'screen' AND status IN ('pending', 'in_progress');

CREATE INDEX IF NOT EXISTS ix_jobs_status_priority ON jobs(status, priority);

CREATE TABLE IF NOT EXISTS decisions (
    job_id            TEXT PRIMARY KEY,
    kind              TEXT NOT NULL DEFAULT 'single',
    ticker            TEXT,
    trade_date        TEXT,
    rating            TEXT,
    executive_summary TEXT,
    investment_thesis TEXT,
    price_target      REAL,
    time_horizon      TEXT,
    raw               TEXT,
    decided_at        TEXT
);

CREATE INDEX IF NOT EXISTS ix_decisions_ticker ON decisions(kind, ticker, trade_date);

CREATE TABLE IF NOT EXISTS outcomes (
    job_id       TEXT PRIMARY KEY,
    ticker       TEXT,
    trade_date   TEXT,
    holding_days INTEGER,
    raw_return   REAL,
    alpha_return REAL,
    benchmark    TEXT,
    resolved_at  TEXT,
    raw          TEXT
);

-- Paper portfolio ledger (single ledger-mutator: the rebalance-apply step).
CREATE TABLE IF NOT EXISTS positions (
    ticker     TEXT PRIMARY KEY,
    qty        REAL NOT NULL DEFAULT 0,
    cost_basis REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS trades (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT NOT NULL,
    ticker TEXT NOT NULL,
    side   TEXT NOT NULL,
    qty    REAL NOT NULL,
    price  REAL NOT NULL,
    cost   REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ledger_meta (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    cash       REAL NOT NULL DEFAULT 0,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id    TEXT PRIMARY KEY,
    trade_date  TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',
    -- Selected trading strategy biasing the agent debate (value|signal|fast).
    strategy    TEXT NOT NULL DEFAULT 'value',
    -- How many times the rebalance-apply job deferred waiting for the batch to
    -- complete; the abort bound trips when this exceeds the configured cap.
    defer_count INTEGER NOT NULL DEFAULT 0,
    -- Screened universe size, set atomically by the screen fan-out. NULLABLE on
    -- purpose: NULL => fan-out not committed yet (barrier defers, NOT treated as
    -- 0). Distinct from ``rebalances.n_universe`` (a terminal audit count). Old
    -- DBs gain this column via ``_ensure_column`` in ``_migrate``.
    n_universe  INTEGER,
    created_at  TEXT
);

-- One row per completed (or aborted) rebalance. Auditable record written by the
-- deterministic rebalance-apply step; ``detail`` holds the full JSON plan
-- (before/after weights, targets, orders). status: 'applied' | 'noop' | 'failed'.
CREATE TABLE IF NOT EXISTS rebalances (
    batch_id    TEXT PRIMARY KEY,
    trade_date  TEXT,
    status      TEXT NOT NULL,
    n_universe  INTEGER NOT NULL DEFAULT 0,
    n_done      INTEGER NOT NULL DEFAULT 0,
    n_failed    INTEGER NOT NULL DEFAULT 0,
    n_orders    INTEGER NOT NULL DEFAULT 0,
    reason      TEXT,
    detail      TEXT,
    created_at  TEXT
);

-- Cached single-row portfolio summary, refreshed after each apply so the API
-- can serve it without recomputing. ``detail`` holds the marked-to-market JSON.
CREATE TABLE IF NOT EXISTS portfolio_summary (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    total_value REAL,
    cash        REAL,
    detail      TEXT,
    updated_at  TEXT
);

-- One row per saved backtest run (summary); the per-step equity points live in
-- backtest_equity. Populated by app/backtest.py save_backtest().
CREATE TABLE IF NOT EXISTS backtest_runs (
    run_id       TEXT PRIMARY KEY,
    strategy     TEXT,
    start_date   TEXT,
    end_date     TEXT,
    step_days    INTEGER,
    universe     TEXT,   -- JSON list
    start_value  REAL,
    end_value    REAL,
    total_return REAL,
    created_at   TEXT
);

CREATE TABLE IF NOT EXISTS backtest_equity (
    run_id      TEXT NOT NULL,
    seq         INTEGER NOT NULL,   -- 0-based step index, preserves order
    date        TEXT NOT NULL,
    total_value REAL,
    cash        REAL,
    holdings    TEXT,   -- JSON {ticker: value}
    PRIMARY KEY (run_id, seq)
);

-- UI-driven screening scope (singleton). The API persists the user's theme /
-- exchange / cap choice here; the LLM screen step reads it to scope discovery.
CREATE TABLE IF NOT EXISTS universe_selection (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    themes     TEXT,   -- JSON list of theme codes
    exchanges  TEXT,   -- JSON list of exchange codes
    cap        INTEGER,
    updated_at TEXT
);

-- Authoritative committed universe per batch (S1 no-op gate). One row per
-- batch_id, written once by the screen step's commit; its presence makes a
-- reclaimed screen job skip the LLM and re-run only the deterministic fan-out.
CREATE TABLE IF NOT EXISTS screen_universe (
    batch_id   TEXT PRIMARY KEY,
    tickers    TEXT,   -- JSON list of suffixed tickers
    status     TEXT,
    created_at TEXT
);

-- Per-candidate audit/UI rows for a screen (rationale, theme, exchange). Not
-- authoritative for fan-out (``screen_universe`` is); surfaced by GET /screen.
CREATE TABLE IF NOT EXISTS screen_results (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id   TEXT,
    ticker     TEXT,
    theme      TEXT,
    exchange   TEXT,
    rationale  TEXT,
    created_at TEXT
);
"""
