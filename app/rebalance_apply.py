"""Deterministic, zero-LLM rebalance-apply job.

This is the *money-computing* unit of the portfolio rebalancer. The architect
synthesis (see the plan) decomposes a rebalance into N per-ticker ``single``
analysis jobs (LLM, run by the loop) **plus one** ``rebalance-apply`` job that
is **pure Python** — it reads the committed per-ticker ratings, computes target
weights → drift → sized orders, and applies them to the ledger in one SQLite
transaction. Keeping this unit LLM-free is what preserves the ToS-clean cost
model (plan R1): the loop shells ``python -m app.rebalance_apply <batch_id>``.

The hard guarantees (plan R6, AC7/AC13):

- **Batch-completion barrier.** The batch is *terminal* only when
  ``done + failed == N`` for its N per-ticker jobs. Until then the apply job
  **defers** (re-enqueues itself) — it never rebalances on a partial batch.
- **A failed ticker is HELD at its current position** — never force-sold, never
  dropped-and-renormalised. An infra/network failure on one ticker must never
  trigger a surprise trade. (Implemented by pinning each failed/held ticker's
  target to its *current* weight so the drift is zero.)
- **Abort bound.** If the job defers more than ``max_defers`` times the batch is
  marked ``failed`` and a no-op rebalance record is written (no spin forever).
- **Atomic + idempotent.** Orders hit the ledger in one ``BEGIN IMMEDIATE`` txn
  (``Ledger.apply_orders``); an already-applied batch is a no-op.

No LLM client is imported anywhere on this path — guarded by an AC that diffs
``sys.modules`` in a subprocess.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from app.ledger import Ledger
from app.rebalance import Order, RebalancePlan, compute_orders, compute_targets
from app.sqlite_store import DEFAULT_DB_PATH, connect
from tradingagents.agents.schemas import PortfolioRating

__all__ = [
    "RebalanceResult",
    "apply_batch",
    "DEFAULT_MAX_DEFERS",
    "main",
]

# Abort bound: how many times the apply job may defer (re-queue itself) waiting
# for the batch to reach done+failed==N before we give up and fail the batch.
DEFAULT_MAX_DEFERS: int = 20

# A price fetcher takes (ticker, as_of_date) and returns the close price or None.
PriceFetcher = Callable[[str, str], "float | None"]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RebalanceResult:
    """Outcome of one ``apply_batch`` invocation.

    ``status`` is one of:

    - ``"applied"``   — barrier complete, orders applied to the ledger.
    - ``"deferred"``  — barrier not yet complete; the apply job re-enqueued
                        itself and should be retried later.
    - ``"aborted"``   — defer bound exceeded; batch marked failed, no-op record.
    - ``"noop"``      — barrier complete but no orders were needed (or batch was
                        already applied — idempotent re-run).
    """

    batch_id: str
    status: str
    n_universe: int = 0
    n_done: int = 0
    n_failed: int = 0
    orders: list[Order] = field(default_factory=list)
    plan: RebalancePlan | None = None
    reason: str | None = None
    held: list[str] = field(default_factory=list)


def _parse_rating(value: object) -> PortfolioRating | None:
    """Map a stored decision ``rating`` (e.g. "Buy", "BUY") to PortfolioRating."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    # PortfolioRating values are title-case ("Buy"); accept any case from storage.
    for member in PortfolioRating:
        if member.value.lower() == text.lower() or member.name.lower() == text.lower():
            return member
    return None


def apply_batch(
    batch_id: str,
    *,
    db_path: str | Path | None = None,
    price_fetcher: PriceFetcher | None = None,
    max_defers: int = DEFAULT_MAX_DEFERS,
    cash_buffer: float = 0.05,
    max_position_weight: float = 0.25,
    min_trade_pct: float = 0.02,
    cost_bps: float = 10.0,
    store=None,
    ledger: Ledger | None = None,
) -> RebalanceResult:
    """Run the deterministic rebalance for ``batch_id``; never invokes an LLM.

    Reads the batch's per-ticker ``single`` jobs and their committed decisions
    directly from the shared DB, enforces the completion barrier, and (when
    terminal) computes and applies orders atomically.

    ``store`` (a :class:`~app.sqlite_store.SqliteStore`) is used only to
    re-enqueue the apply job on a defer; if omitted one is created lazily. A
    ``ledger`` may be injected for tests; otherwise one is opened on ``db_path``.
    ``price_fetcher`` is injectable for offline tests (defaults to the lazy
    yfinance wrapper via the ledger).
    """
    path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    conn = connect(path)
    try:
        return _apply_batch_with_conn(
            conn,
            batch_id,
            path=path,
            price_fetcher=price_fetcher,
            max_defers=max_defers,
            cash_buffer=cash_buffer,
            max_position_weight=max_position_weight,
            min_trade_pct=min_trade_pct,
            cost_bps=cost_bps,
            store=store,
            ledger=ledger,
        )
    finally:
        conn.close()


def _apply_batch_with_conn(
    conn: sqlite3.Connection,
    batch_id: str,
    *,
    path: Path,
    price_fetcher: PriceFetcher | None,
    max_defers: int,
    cash_buffer: float,
    max_position_weight: float,
    min_trade_pct: float,
    cost_bps: float,
    store,
    ledger: Ledger | None,
) -> RebalanceResult:
    # Idempotency: if a rebalance record already exists for this batch, re-running
    # is a no-op (the apply job may legitimately be re-claimed after a crash).
    existing = conn.execute(
        "SELECT status FROM rebalances WHERE batch_id=?", (batch_id,)
    ).fetchone()
    if existing is not None:
        return RebalanceResult(batch_id=batch_id, status="noop", reason="already-applied")

    # The per-ticker universe is the batch's 'single' jobs.
    job_rows = conn.execute(
        "SELECT id, ticker, status FROM jobs WHERE batch_id=? AND kind='single'",
        (batch_id,),
    ).fetchall()
    universe = [r["ticker"] for r in job_rows if r["ticker"]]
    n = len(universe)
    done_rows = [r for r in job_rows if r["status"] == "done"]
    failed_rows = [r for r in job_rows if r["status"] == "failed"]
    n_done = len(done_rows)
    n_failed = len(failed_rows)

    # -- Barrier gates on the explicit, atomically-set ``batches.n_universe`` --
    # The screen fan-out (enqueue_screened_batch) writes singles + apply +
    # n_universe in ONE txn, so n_universe is the authoritative target:
    #   NULL -> fan-out not committed yet: DEFER (never treat absent as 0).
    #   0    -> nothing to rebalance: noop record + terminal batch IMMEDIATELY
    #           (do NOT enter _handle_defer, which would 20x-defer then falsely
    #           mark the batch failed).
    #   N    -> require done + failed == N (and the live single-count == N).
    batch_row = conn.execute(
        "SELECT n_universe FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    n_universe = batch_row["n_universe"] if batch_row is not None else None

    if n_universe is None:
        # Fan-out not committed yet; defer (bounded by max_defers).
        return _handle_defer(
            conn,
            batch_id,
            path=path,
            n=n,
            n_done=n_done,
            n_failed=n_failed,
            max_defers=max_defers,
            store=store,
        )

    target = int(n_universe)

    if target == 0:
        # Empty discovery AND zero holdings: short-circuit to a noop record and
        # mark the batch terminal immediately. No defer, no abort.
        _write_rebalance_record(
            conn,
            batch_id,
            status="noop",
            n_universe=0,
            n_done=n_done,
            n_failed=n_failed,
            n_orders=0,
            reason="empty universe: nothing to rebalance",
            plan=None,
        )
        _mark_batch(conn, batch_id, "noop")
        ledger = Ledger(db_path=path)
        try:
            _refresh_summary(conn, ledger, price_fetcher=price_fetcher)
        finally:
            ledger.close()
        return RebalanceResult(
            batch_id=batch_id,
            status="noop",
            n_universe=0,
            n_done=n_done,
            n_failed=n_failed,
            reason="empty universe: nothing to rebalance",
        )

    # -- Barrier: terminal only when done + failed == N (live count == N too) --
    if n != target or (n_done + n_failed) < target:
        return _handle_defer(
            conn,
            batch_id,
            path=path,
            n=n,
            n_done=n_done,
            n_failed=n_failed,
            max_defers=max_defers,
            store=store,
        )

    # -- Terminal: compute and apply ----------------------------------------
    done_tickers = [r["ticker"] for r in done_rows if r["ticker"]]
    held_tickers = [r["ticker"] for r in failed_rows if r["ticker"]]

    # Ratings come only from DONE decisions; a failed ticker has no rating.
    ratings: dict[str, PortfolioRating] = {}
    for r in done_rows:
        ticker = r["ticker"]
        drow = conn.execute(
            "SELECT rating FROM decisions WHERE job_id=?", (r["id"],)
        ).fetchone()
        rating = _parse_rating(drow["rating"]) if drow is not None else None
        # A done job with an unparseable/missing rating is treated as HOLD so it
        # neither forces a buy nor a sell.
        ratings[ticker] = rating if rating is not None else PortfolioRating.HOLD

    owns_ledger = ledger is None
    ledger = ledger if ledger is not None else Ledger(db_path=path)
    try:
        mtm = ledger.mark_to_market(price_fetcher=price_fetcher)
        current_weights = dict(mtm.weights)
        total_value = mtm.total_value
        prices = {h.ticker: h.price for h in mtm.holdings}

        # Prices for tickers we may want to BUY but don't yet hold.
        as_of = datetime.now(timezone.utc).date().isoformat()
        fetch = price_fetcher or _ledger_price_fetcher(ledger)
        for ticker in done_tickers:
            if ticker not in prices:
                p = fetch(ticker, as_of)
                if p is not None and p > 0:
                    prices[ticker] = float(p)

        # Held (failed) tickers keep their CURRENT weight, so that weight is NOT
        # available to the DONE universe. Reserve it on top of the cash buffer:
        # the DONE tickers compete only for (1 - cash_buffer - held_weight).
        # Without this the DONE targets sum to ~(1 - cash_buffer) of the WHOLE
        # portfolio and the held position is then added on top, over-allocating
        # past 100% and driving cash negative (margin) — which a HELD ticker must
        # never do (plan R6: a failed ticker triggers no surprise risk).
        held_weight = sum(current_weights.get(t, 0.0) for t in held_tickers)
        effective_cash_buffer = min(1.0, cash_buffer + held_weight)

        # Targets are computed over the DONE universe only; failed tickers are
        # excluded so they are neither targeted nor renormalised against.
        targets = compute_targets(
            ratings,
            done_tickers,
            cash_buffer=effective_cash_buffer,
            max_position_weight=max_position_weight,
        )

        # HOLD each failed ticker at its CURRENT weight: pinning target==current
        # makes the drift zero, so compute_orders emits no order for it. Without
        # this, a held position absent from `targets` would be treated as
        # target=0 and force-sold — exactly the surprise trade R6 forbids.
        for ticker in held_tickers:
            targets[ticker] = current_weights.get(ticker, 0.0)

        plan = compute_orders(
            current_weights,
            targets,
            prices,
            total_value,
            min_trade_pct=min_trade_pct,
            cost_bps=cost_bps,
        )

        # Apply atomically (single ledger-mutator, one BEGIN IMMEDIATE txn).
        if plan.orders:
            ledger.apply_orders(plan.orders)

        status = "applied" if plan.orders else "noop"
        _write_rebalance_record(
            conn,
            batch_id,
            status=status,
            n_universe=n,
            n_done=n_done,
            n_failed=n_failed,
            n_orders=len(plan.orders),
            reason=None,
            plan=plan,
        )
        _mark_batch(conn, batch_id, "applied")
        _refresh_summary(conn, ledger, price_fetcher=price_fetcher)

        return RebalanceResult(
            batch_id=batch_id,
            status=status,
            n_universe=n,
            n_done=n_done,
            n_failed=n_failed,
            orders=plan.orders,
            plan=plan,
            held=held_tickers,
        )
    finally:
        if owns_ledger:
            ledger.close()


def _handle_defer(
    conn: sqlite3.Connection,
    batch_id: str,
    *,
    path: Path,
    n: int,
    n_done: int,
    n_failed: int,
    max_defers: int,
    store,
) -> RebalanceResult:
    """Increment the defer counter; abort if the bound is exceeded, else re-queue."""
    # Bump and read the defer counter atomically.
    def _bump(c: sqlite3.Connection) -> int:
        c.execute(
            """
            INSERT INTO batches (batch_id, trade_date, status, defer_count, created_at)
            VALUES (?, '', 'open', 1, ?)
            ON CONFLICT(batch_id) DO UPDATE SET defer_count = defer_count + 1
            """,
            (batch_id, _utcnow_iso()),
        )
        row = c.execute(
            "SELECT defer_count FROM batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
        return int(row["defer_count"]) if row else 1

    defer_count = _in_immediate(conn, _bump)

    if defer_count > max_defers:
        # Abort bound tripped: fail the batch, write a no-op rebalance record so
        # the outcome is auditable, and refresh the summary. No orders, no spin.
        reason = (
            f"abort bound exceeded: deferred {defer_count} times "
            f"({n_done} done + {n_failed} failed of {n})"
        )
        _write_rebalance_record(
            conn,
            batch_id,
            status="failed",
            n_universe=n,
            n_done=n_done,
            n_failed=n_failed,
            n_orders=0,
            reason=reason,
            plan=None,
        )
        _mark_batch(conn, batch_id, "failed")
        ledger = Ledger(db_path=path)
        try:
            _refresh_summary(conn, ledger, price_fetcher=None)
        finally:
            ledger.close()
        return RebalanceResult(
            batch_id=batch_id,
            status="aborted",
            n_universe=n,
            n_done=n_done,
            n_failed=n_failed,
            reason=reason,
        )

    # Not terminal yet and within the bound: re-enqueue the apply job so the loop
    # picks it up again on a later pass. The job id is deterministic
    # ({batch_id}_apply) so this is an idempotent re-queue, not a duplicate.
    _reenqueue_apply(batch_id, path=path, store=store)
    return RebalanceResult(
        batch_id=batch_id,
        status="deferred",
        n_universe=n,
        n_done=n_done,
        n_failed=n_failed,
        reason=f"batch not complete: {n_done} done + {n_failed} failed of {n}",
    )


def _reenqueue_apply(batch_id: str, *, path: Path, store) -> None:
    """Re-enqueue the rebalance-apply job for ``batch_id`` (idempotent)."""
    owns_store = store is None
    if store is None:
        from app.sqlite_store import SqliteStore

        store = SqliteStore(db_path=path)
    try:
        # trade_date is carried on the batch row when present; fall back to today.
        row = store._conn.execute(
            "SELECT trade_date FROM batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
        trade_date = (row["trade_date"] if row and row["trade_date"] else None) or (
            datetime.now(timezone.utc).date().isoformat()
        )
        store.enqueue(
            {
                "kind": "rebalance-apply",
                "trade_date": trade_date,
                "batch_id": batch_id,
                "reason": "rebalance-apply deferred: batch incomplete",
            }
        )
    finally:
        if owns_store:
            store.close()


def _write_rebalance_record(
    conn: sqlite3.Connection,
    batch_id: str,
    *,
    status: str,
    n_universe: int,
    n_done: int,
    n_failed: int,
    n_orders: int,
    reason: str | None,
    plan: RebalancePlan | None,
) -> None:
    detail = None
    if plan is not None:
        detail = json.dumps(
            {
                "before": plan.before,
                "after": plan.after,
                "cash_before": plan.cash_before,
                "cash_after": plan.cash_after,
                "targets": plan.targets,
                "orders": [
                    {
                        "ticker": o.ticker,
                        "qty": o.qty,
                        "price": o.price,
                        "gross_value": o.gross_value,
                        "cost": o.cost,
                        "net_value": o.net_value,
                    }
                    for o in plan.orders
                ],
            },
            sort_keys=True,
        )

    def _do(c: sqlite3.Connection) -> None:
        c.execute(
            """
            INSERT INTO rebalances
                (batch_id, trade_date, status, n_universe, n_done, n_failed,
                 n_orders, reason, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(batch_id) DO UPDATE SET
                status=excluded.status, n_universe=excluded.n_universe,
                n_done=excluded.n_done, n_failed=excluded.n_failed,
                n_orders=excluded.n_orders, reason=excluded.reason,
                detail=excluded.detail, created_at=excluded.created_at
            """,
            (
                batch_id,
                _batch_trade_date(c, batch_id),
                status,
                n_universe,
                n_done,
                n_failed,
                n_orders,
                reason,
                detail,
                _utcnow_iso(),
            ),
        )

    _in_immediate(conn, _do)


def _mark_batch(conn: sqlite3.Connection, batch_id: str, status: str) -> None:
    def _do(c: sqlite3.Connection) -> None:
        c.execute(
            """
            INSERT INTO batches (batch_id, trade_date, status, created_at)
            VALUES (?, '', ?, ?)
            ON CONFLICT(batch_id) DO UPDATE SET status=excluded.status
            """,
            (batch_id, status, _utcnow_iso()),
        )

    _in_immediate(conn, _do)


def _refresh_summary(
    conn: sqlite3.Connection,
    ledger: Ledger,
    *,
    price_fetcher: PriceFetcher | None,
) -> None:
    """Recompute and cache the single-row portfolio summary."""
    mtm = ledger.mark_to_market(price_fetcher=price_fetcher)
    detail = json.dumps(
        {
            "total_value": mtm.total_value,
            "cash": mtm.cash,
            "cash_weight": mtm.cash_weight,
            "holdings": [
                {
                    "ticker": h.ticker,
                    "qty": h.qty,
                    "price": h.price,
                    "value": h.value,
                    "weight": h.weight,
                    "cost_basis": h.cost_basis,
                    "unrealized_pnl": h.unrealized_pnl,
                }
                for h in mtm.holdings
            ],
        },
        sort_keys=True,
    )

    def _do(c: sqlite3.Connection) -> None:
        c.execute(
            """
            INSERT INTO portfolio_summary (id, total_value, cash, detail, updated_at)
            VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                total_value=excluded.total_value, cash=excluded.cash,
                detail=excluded.detail, updated_at=excluded.updated_at
            """,
            (mtm.total_value, mtm.cash, detail, _utcnow_iso()),
        )

    _in_immediate(conn, _do)


def _batch_trade_date(conn: sqlite3.Connection, batch_id: str) -> str | None:
    row = conn.execute(
        "SELECT trade_date FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    td = row["trade_date"] if row else None
    return td or None


def _ledger_price_fetcher(ledger: Ledger) -> PriceFetcher:
    """Return the default (lazy yfinance) price fetcher used by the ledger."""
    from app.triggers import default_price_fetcher

    return default_price_fetcher


def _in_immediate(conn: sqlite3.Connection, fn):
    """Run ``fn(conn)`` inside one BEGIN IMMEDIATE…commit (rollback on error)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = fn(conn)
        conn.execute("COMMIT")
        return result
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: ``python -m app.rebalance_apply <batch_id> [--db PATH]``.

    Prints the result status and a one-line summary. Exit code 0 on
    applied/noop/deferred, 1 on aborted (so a supervisor can notice failures).
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("usage: python -m app.rebalance_apply <batch_id> [--db PATH]", file=sys.stderr)
        return 2
    batch_id = args[0]
    db_path: str | None = None
    if "--db" in args:
        i = args.index("--db")
        if i + 1 < len(args):
            db_path = args[i + 1]

    result = apply_batch(batch_id, db_path=db_path)
    print(
        f"rebalance-apply batch={result.batch_id} status={result.status} "
        f"universe={result.n_universe} done={result.n_done} failed={result.n_failed} "
        f"orders={len(result.orders)}"
        + (f" reason={result.reason}" if result.reason else "")
    )
    return 1 if result.status == "aborted" else 0


if __name__ == "__main__":
    raise SystemExit(main())
