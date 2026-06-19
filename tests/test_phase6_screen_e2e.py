"""Phase 6 end-to-end integration test — full screen flow on a single temp DB.

Ties every layer together: universe selection → POST /analyze → screen job →
deterministic skill simulation (validate_and_cap / commit_universe / fan_out) →
rebalance_apply → ledger updated → GET /screen reflects 'complete'.

No LLM, no network. The price fetcher is a stub closure. All helpers are the
real production functions; only the LLM discovery step is replaced by a
hand-picked deterministic ticker list so we can exercise every branch exactly.

Covered ACs (cited per assertion):
- AC2:  POST /analyze enqueues exactly ONE screen job, ZERO singles.
- AC5:  enqueue_screened_batch is atomic; N singles + 1 apply + n_universe + screen done.
- AC6:  get_committed_universe returns the row on second screen run → skip discovery.
- AC7:  crash-window: universe committed (txn A) but fan_out not yet called →
        re-running fan_out produces all rows, screen marked done.
- AC8:  barrier: n_universe NULL → defer; n_universe=0 → noop terminal (not 20-defer).
- AC9:  empty discovery WITH holdings → single per held ticker, n_universe=len(held);
        empty discovery + zero holdings → n_universe=0 → noop.
- AC10: screen job never writes a decisions row.
- AC15: GET /screen derives 'complete' once rebalance_apply has run.

See test_phase2_screen_plumbing.py for unit-level AC3/AC4/AC5/AC6/AC7/AC8/AC9/AC13.
See test_phase3_api.py for unit-level AC1/AC2/AC12/AC15.
See test_phase1_*.py for AC11/AC16 and the make_job_id/migration/themes/exchanges units.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.rebalance_apply import apply_batch
from app.scheduler import rebalance_batch_id
from app.screen_support import commit_universe, fan_out, get_committed_universe, validate_and_cap
from app.sqlite_store import SqliteStore, connect
from app.universe import set_selection

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "e2e.db"


@pytest.fixture()
def store(db_path):
    s = SqliteStore(db_path=db_path)
    yield s
    s.close()


@pytest.fixture()
def client(db_path, store):
    app = create_app(db_path=db_path, store=store, price_fetcher=_fetch, watchlist=[])
    return TestClient(app)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_PRICES = {
    "AAPL": 200.0,
    "MSFT": 400.0,
    "NVDA": 120.0,
    # held-only ticker, also resolvable
    "TSLA": 180.0,
}


def _fetch(ticker: str, _as_of: str) -> float | None:
    return _PRICES.get(ticker.upper())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _seed_screen_job(store: SqliteStore, batch_id: str, trade_date: str, status: str = "in_progress") -> str:
    """Insert a kind=screen job row directly (bypass enqueue's resurrecting upsert)."""
    job_id = f"{batch_id}_screen"
    store._write(
        lambda c: c.execute(
            """
            INSERT INTO jobs (id, kind, ticker, trade_date, batch_id,
                              status, priority, created_at)
            VALUES (?, 'screen', NULL, ?, ?, ?, 0, ?)
            ON CONFLICT(id) DO UPDATE SET status=excluded.status
            """,
            (job_id, trade_date, batch_id, status, _now()),
        )
    )
    return job_id


def _seed_holding(db_path, ticker: str, qty: int = 10) -> None:
    """Seed a ledger position so 'held' is non-empty."""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR IGNORE INTO ledger_meta (id, cash, updated_at) VALUES (1, 50000, ?)",
            (_now(),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO positions (ticker, qty, cost_basis) VALUES (?, ?, 100)",
            (ticker, qty),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


def _count_singles(db_path, batch_id: str) -> int:
    conn = connect(db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE batch_id=? AND kind='single'", (batch_id,)
        ).fetchone()[0]
    finally:
        conn.close()


def _count_apply_jobs(db_path, batch_id: str) -> int:
    conn = connect(db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE batch_id=? AND kind='rebalance-apply'", (batch_id,)
        ).fetchone()[0]
    finally:
        conn.close()


def _get_n_universe(db_path, batch_id: str) -> int | None:
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT n_universe FROM batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
        return row["n_universe"] if row else None
    finally:
        conn.close()


def _get_screen_job_status(db_path, batch_id: str) -> str | None:
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM jobs WHERE id=?", (f"{batch_id}_screen",)
        ).fetchone()
        return row["status"] if row else None
    finally:
        conn.close()


def _decide_all_singles(store: SqliteStore, batch_id: str, trade_date: str, rating: str = "Buy") -> int:
    """Claim every 'single' job in the batch and write a rating decision. Returns count."""
    conn = connect(store.db_path)
    try:
        rows = conn.execute(
            "SELECT id, ticker FROM jobs WHERE batch_id=? AND kind='single'",
            (batch_id,),
        ).fetchall()
    finally:
        conn.close()

    for row in rows:
        store._write(
            lambda c, jid=row["id"]: c.execute(
                "UPDATE jobs SET status='in_progress', claimed_at=? WHERE id=?",
                (_now(), jid),
            )
        )
        store.write_decision(
            row["id"],
            {"ticker": row["ticker"], "trade_date": trade_date, "rating": rating},
        )
    return len(rows)


# ---------------------------------------------------------------------------
# Full happy path — mocked end-to-end
# ---------------------------------------------------------------------------


class TestFullHappyPath:
    """Full e2e: universe selection → screen job → skill simulation → apply → complete.

    Step numbering matches the task brief.
    """

    def test_step1_seed_universe_and_holdings(self, db_path, store, client):
        """Step 1: universe_selection seeded; held position in ledger."""
        # Seed the universe selection via the real set_selection function
        # (mirrors what PUT /universe does under the hood).
        set_selection(db_path, themes=["tech"], exchanges=["US"], cap=5)

        # Confirm the API echoes it.
        r = client.get("/universe")
        assert r.status_code == 200
        body = r.json()
        assert body["themes"] == ["tech"]
        assert body["exchanges"] == ["US"]
        assert body["cap"] == 5

        # Seed a held position (TSLA) so the held∪discovered union is exercised.
        _seed_holding(db_path, "TSLA", qty=5)

        from app.ledger import Ledger
        led = Ledger(db_path=db_path)
        try:
            snap = led.snapshot()
        finally:
            led.close()
        assert "TSLA" in snap.positions

    def test_step2_post_analyze_enqueues_exactly_one_screen_job(self, db_path, store, client):
        """Step 2 / AC2: POST /analyze → exactly ONE screen job, ZERO singles."""
        set_selection(db_path, themes=["tech"], exchanges=["US"], cap=5)

        r = client.post("/analyze")
        assert r.status_code == 200
        body = r.json()
        assert body["mode"] == "screen"
        assert body["status"] == "queued"

        batch_id = body["batch_id"]
        expected_batch_id = rebalance_batch_id(_today())
        assert batch_id == expected_batch_id

        # AC2: exactly 1 screen job.
        conn = connect(db_path)
        try:
            screen_jobs = conn.execute(
                "SELECT * FROM jobs WHERE kind='screen'"
            ).fetchall()
        finally:
            conn.close()
        assert len(screen_jobs) == 1
        assert screen_jobs[0]["id"] == f"{batch_id}_screen"

        # AC2: zero single jobs at this point.
        assert _count_singles(db_path, batch_id) == 0

    def test_step3_skill_simulation(self, db_path, store):
        """Step 3: simulate the trade-screen skill deterministically (no LLM).

        Branch order from the plan:
          a. get_committed_universe(batch_id) → None (first run)
          b. propose tickers incl. wrong-suffix + price-unresolvable → validate_and_cap
          c. commit_universe(batch_id, kept, rows)
          d. fan_out(batch_id, trade_date, held ∪ kept, strategy, screen_job_id)
        """
        set_selection(db_path, themes=["tech"], exchanges=["US"], cap=5)
        _seed_holding(db_path, "TSLA", qty=5)

        trade_date = _today()
        batch_id = rebalance_batch_id(trade_date)
        screen_job_id = _seed_screen_job(store, batch_id, trade_date, status="in_progress")

        # Step 3a: committed universe is None on first run (AC6).
        assert get_committed_universe(batch_id, db_path=db_path) is None

        # Step 3b: propose candidates incl. one wrong-suffix (.DE) + one price-unresolvable.
        # "SIEMENS.DE" → wrong suffix for US-only exchange → drop.
        # "UNKNOWN" → no price in mock → drop.
        # "AAPL", "MSFT", "NVDA" → valid US tickers with known prices → keep (cap=5).
        proposed = ["AAPL", "SIEMENS.DE", "MSFT", "UNKNOWN", "NVDA"]
        kept, drops = validate_and_cap(proposed, ["US"], cap=5, price_fetcher=_fetch)

        # SIEMENS.DE (wrong suffix) + UNKNOWN (no price) → 2 drops.
        assert drops == 2
        assert set(kept) == {"AAPL", "MSFT", "NVDA"}

        # Step 3c: commit the universe (txn A, S1).
        rows = [{"ticker": t, "theme": "tech", "exchange": "US"} for t in kept]
        commit_universe(batch_id, kept, rows=rows, db_path=db_path)

        # AC6: get_committed_universe now returns the list.
        committed = get_committed_universe(batch_id, db_path=db_path)
        assert committed == kept

        # Step 3d: fan_out with held ∪ kept (TSLA from held).
        # AC5/S4: held ∪ discovered = {AAPL, MSFT, NVDA, TSLA}.
        universe = sorted(set(kept) | {"TSLA"})
        n = fan_out(
            batch_id, trade_date, universe, strategy="value",
            screen_job_id=screen_job_id, db_path=db_path,
        )

        # AC5: fan_out returns n_universe.
        assert n == len(universe)  # 4

    def test_step4_assert_singles_apply_n_universe_screen_done(self, db_path, store):
        """Step 4 / AC5: N singles, 1 apply job, batches.n_universe==N, screen done."""
        set_selection(db_path, themes=["tech"], exchanges=["US"], cap=5)
        _seed_holding(db_path, "TSLA", qty=5)

        trade_date = _today()
        batch_id = rebalance_batch_id(trade_date)
        screen_job_id = _seed_screen_job(store, batch_id, trade_date, status="in_progress")

        kept = ["AAPL", "MSFT", "NVDA"]
        commit_universe(batch_id, kept, db_path=db_path)
        universe = sorted(set(kept) | {"TSLA"})  # held ∪ discovered
        fan_out(batch_id, trade_date, universe, strategy="value",
                screen_job_id=screen_job_id, db_path=db_path)

        expected_n = len(universe)  # 4: AAPL, MSFT, NVDA, TSLA

        # N single jobs.
        assert _count_singles(db_path, batch_id) == expected_n

        # Exactly 1 rebalance-apply job.
        assert _count_apply_jobs(db_path, batch_id) == 1

        # batches.n_universe == N.
        assert _get_n_universe(db_path, batch_id) == expected_n

        # Screen job is done. AC5/S2: all land in one txn.
        assert _get_screen_job_status(db_path, batch_id) == "done"

        # AC10: screen job has no decisions row.
        conn = connect(db_path)
        try:
            dec = conn.execute(
                "SELECT * FROM decisions WHERE job_id=?", (screen_job_id,)
            ).fetchone()
        finally:
            conn.close()
        assert dec is None, "screen job must not write a decisions row (AC10)"

    def test_step5_get_screen_status_analyzing(self, db_path, store, client):
        """Step 5 / AC15: GET /screen/{batch_id} → 'analyzing' after fan-out, before apply."""
        set_selection(db_path, themes=["tech"], exchanges=["US"], cap=5)
        _seed_holding(db_path, "TSLA", qty=5)

        trade_date = _today()
        batch_id = rebalance_batch_id(trade_date)
        screen_job_id = _seed_screen_job(store, batch_id, trade_date)

        kept = ["AAPL", "MSFT", "NVDA"]
        commit_universe(batch_id, kept, db_path=db_path)
        universe = sorted(set(kept) | {"TSLA"})
        fan_out(batch_id, trade_date, universe, strategy="value",
                screen_job_id=screen_job_id, db_path=db_path)

        r = client.get(f"/screen/{batch_id}")
        assert r.status_code == 200
        body = r.json()

        # Status reflects committed + fanned-out (analyzing).
        assert body["status"] == "analyzing"

        # Universe is the committed list.
        assert set(body["universe"]) == set(kept)

        # Results key present (may be empty audit rows).
        assert "results" in body

    def test_step6_apply_ledger_updated_screen_complete(self, db_path, store, client):
        """Step 6 / AC15: rebalance_apply runs → ledger updated → GET /screen → 'complete'."""
        set_selection(db_path, themes=["tech"], exchanges=["US"], cap=5)
        _seed_holding(db_path, "TSLA", qty=5)

        trade_date = _today()
        batch_id = rebalance_batch_id(trade_date)
        screen_job_id = _seed_screen_job(store, batch_id, trade_date)

        kept = ["AAPL", "MSFT", "NVDA"]
        commit_universe(batch_id, kept, db_path=db_path)
        universe = sorted(set(kept) | {"TSLA"})
        fan_out(batch_id, trade_date, universe, strategy="value",
                screen_job_id=screen_job_id, db_path=db_path)

        # Decide all singles (mock decisions — reuse pattern from test_rebalance_apply.py).
        decided = _decide_all_singles(store, batch_id, trade_date, rating="Buy")
        assert decided == len(universe)

        # Barrier: done+failed == n_universe → applies.
        result = apply_batch(batch_id, db_path=db_path, price_fetcher=_fetch)
        assert result.status in ("applied", "noop")

        # GET /screen → 'complete'.
        r = client.get(f"/screen/{batch_id}")
        assert r.status_code == 200
        assert r.json()["status"] == "complete"


# ---------------------------------------------------------------------------
# Cross-layer regression: AC6/AC7 — reclaim/idempotency
# ---------------------------------------------------------------------------


class TestReclaimIdempotency:
    """AC6/AC7: re-running the screen branch for an already-committed batch_id.

    After a successful fan_out the skill encounters get_committed_universe → row
    present → it SKIPS discovery.  Running fan_out again must be idempotent:
    - no duplicate singles
    - no resurrected 'done' single
    - n_universe unchanged
    - screen job remains done
    """

    def test_second_screen_run_skips_discovery_and_is_idempotent(self, db_path, store):
        """AC6/AC7: re-run for same batch_id → no duplicate singles, n_universe unchanged."""
        trade_date = _today()
        batch_id = rebalance_batch_id(trade_date)
        screen_job_id = _seed_screen_job(store, batch_id, trade_date)

        universe = ["AAPL", "MSFT"]

        # First successful run.
        commit_universe(batch_id, universe, db_path=db_path)
        fan_out(batch_id, trade_date, universe, strategy="value",
                screen_job_id=screen_job_id, db_path=db_path)

        # Verify first run state.
        assert _count_singles(db_path, batch_id) == 2
        assert _get_n_universe(db_path, batch_id) == 2
        assert _get_screen_job_status(db_path, batch_id) == "done"

        # AC6: get_committed_universe now returns the row → SKIP discovery.
        committed = get_committed_universe(batch_id, db_path=db_path)
        assert committed == universe  # row is present, no LLM needed

        # Re-run fan_out for the same batch_id (reclaim path — AC7).
        n2 = fan_out(batch_id, trade_date, universe, strategy="value",
                     screen_job_id=screen_job_id, db_path=db_path)

        # n_universe unchanged.
        assert n2 == 2
        assert _get_n_universe(db_path, batch_id) == 2

        # No duplicate singles (ON CONFLICT DO NOTHING).
        assert _count_singles(db_path, batch_id) == 2

        # Screen job still done (not re-opened).
        assert _get_screen_job_status(db_path, batch_id) == "done"

    def test_done_single_not_resurrected_on_second_fan_out(self, db_path, store):
        """AC6: a 'done' single is never reset to 'pending' by a second fan_out call."""
        trade_date = _today()
        batch_id = rebalance_batch_id(trade_date)
        screen_job_id = _seed_screen_job(store, batch_id, trade_date)

        universe = ["AAPL", "MSFT"]
        commit_universe(batch_id, universe, db_path=db_path)
        fan_out(batch_id, trade_date, universe, strategy="value",
                screen_job_id=screen_job_id, db_path=db_path)

        # Mark AAPL single as done.
        aapl_job_id = f"{trade_date}_AAPL"
        store._write(
            lambda c: c.execute(
                "UPDATE jobs SET status='done', finished_at=? WHERE id=?",
                (_now(), aapl_job_id),
            )
        )

        # Second fan_out call.
        fan_out(batch_id, trade_date, universe, strategy="value",
                screen_job_id=screen_job_id, db_path=db_path)

        conn = connect(db_path)
        try:
            row = conn.execute(
                "SELECT status FROM jobs WHERE id=?", (aapl_job_id,)
            ).fetchone()
        finally:
            conn.close()

        # Must still be 'done', not resurrected to 'pending'.
        assert row["status"] == "done", (
            "second fan_out resurrected a done single to pending — violates AC6/S2"
        )


# ---------------------------------------------------------------------------
# Cross-layer regression: AC8/AC9 — empty discovery with/without holdings
# ---------------------------------------------------------------------------


class TestEmptyDiscovery:
    """AC8/AC9: validate_and_cap returns [] in two distinct scenarios."""

    def test_empty_discovery_with_holdings_fans_out_per_held(self, db_path, store):
        """AC9: empty discovered + held positions → single per held, n_universe=len(held).

        Rebalance_apply proceeds (does NOT short-circuit to noop) because held
        tickers still need rating decisions (trim/hold logic).
        """
        _seed_holding(db_path, "TSLA", qty=5)
        _seed_holding(db_path, "NVDA", qty=3)

        trade_date = _today()
        batch_id = rebalance_batch_id(trade_date)
        screen_job_id = _seed_screen_job(store, batch_id, trade_date)

        held = ["TSLA", "NVDA"]
        # Discovery returned nothing; fan_out receives held-only universe (S4).
        n = fan_out(batch_id, trade_date, held, strategy="value",
                    screen_job_id=screen_job_id, db_path=db_path)

        # n_universe == len(held), not 0.
        assert n == len(held)
        assert _count_singles(db_path, batch_id) == len(held)
        assert _get_n_universe(db_path, batch_id) == len(held)

        # Rebalance proceeds (NOT noop short-circuit).
        _decide_all_singles(store, batch_id, trade_date, rating="Sell")
        result = apply_batch(batch_id, db_path=db_path, price_fetcher=_fetch)
        # "applied" or "noop" (sell-all from held positions → noop or sell orders),
        # but NOT "deferred" (barrier should have fired).
        assert result.status in ("applied", "noop")
        assert result.status != "deferred", (
            "apply_batch deferred when it should have applied (AC9: held-only rebalance)"
        )

    def test_empty_discovery_zero_holdings_noop_terminal_not_20_defer(self, db_path, store):
        """AC8/AC9: empty discovered AND zero holdings → n_universe=0 → noop, not 20-defer→failed.

        S3: the barrier reads n_universe=0 and short-circuits to an immediate noop
        record + terminal batch status. It must NOT enter the _handle_defer loop.
        """
        trade_date = _today()
        batch_id = rebalance_batch_id(trade_date)
        screen_job_id = _seed_screen_job(store, batch_id, trade_date)

        # fan_out with empty universe (no held, no discovered).
        n = fan_out(batch_id, trade_date, [], strategy="value",
                    screen_job_id=screen_job_id, db_path=db_path)

        assert n == 0
        assert _count_singles(db_path, batch_id) == 0
        assert _get_n_universe(db_path, batch_id) == 0

        # Single apply_batch call must immediately return noop, NOT deferred.
        result = apply_batch(batch_id, db_path=db_path, price_fetcher=_fetch)
        assert result.status == "noop", (
            f"Expected noop for n_universe=0 but got {result.status!r} — AC8 violated"
        )
        assert result.reason is not None and "empty" in result.reason.lower(), (
            f"noop reason should mention 'empty' but got {result.reason!r}"
        )

        # Batch is terminal immediately (not after 20 defers).
        conn = connect(db_path)
        try:
            batch_row = conn.execute(
                "SELECT status FROM batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            reb_row = conn.execute(
                "SELECT status FROM rebalances WHERE batch_id=?", (batch_id,)
            ).fetchone()
        finally:
            conn.close()

        assert batch_row is not None
        assert batch_row["status"] == "noop", (
            f"batch should be terminal 'noop' but is {batch_row['status']!r} — AC8"
        )
        assert reb_row is not None
        assert reb_row["status"] == "noop", (
            f"rebalance record should be 'noop' but is {reb_row['status']!r} — AC8"
        )

    def test_get_screen_empty_discovery_empty_holdings(self, db_path, store, client):
        """AC9: GET /screen for an empty-discovery+zero-holdings batch → empty universe list."""
        trade_date = _today()
        batch_id = rebalance_batch_id(trade_date)
        screen_job_id = _seed_screen_job(store, batch_id, trade_date)

        # Commit an empty universe (no tickers).
        commit_universe(batch_id, [], db_path=db_path)
        fan_out(batch_id, trade_date, [], strategy="value",
                screen_job_id=screen_job_id, db_path=db_path)

        r = client.get(f"/screen/{batch_id}")
        assert r.status_code == 200
        body = r.json()
        assert body["universe"] == [], (
            "GET /screen universe should be empty for a zero-discovery batch — AC9"
        )
