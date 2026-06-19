"""Phase 3 API tests — GET /universe, PUT /universe, GET /screen/{id}, POST /analyze.

Covers the plan ACs scoped to Phase 3:

- AC1  (API side): GET /universe returns defaults + available_themes/exchanges;
         PUT valid persists + echoes; PUT invalid theme/exchange/cap → 422.
- AC2  (API side): POST /analyze with themes → exactly ONE kind=screen job,
         ZERO single jobs; returns mode='screen' + deterministic batch_id;
         importing app.api adds no LLM clients (subprocess sys.modules delta).
- AC12: two POST /analyze same-day (screen mode) → same batch_id, still exactly
         ONE screen job; a second POST does NOT reset an in_progress screen job
         to pending.
- AC15: POST /analyze with EMPTY themes → legacy path: single jobs + rebalance
         apply; NO screen job; response shape unchanged (back-compat).
- GET /screen status derivation: seed states and assert the helper maps them
         to the correct UI-facing status strings (unknown, pending, screening,
         analyzing, complete, failed, stalled).

All tests run against a temp SQLite DB and inject a deterministic offline price
fetcher. Nothing hits the network or an LLM.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.api import _derive_screen_status, create_app
from app.exchanges import EXCHANGES
from app.scheduler import rebalance_batch_id
from app.sqlite_store import SqliteStore, connect
from app.themes import THEMES

# ---------------------------------------------------------------------------
# Fixtures — mirrors test_api.py exactly
# ---------------------------------------------------------------------------

PRICES = {"AAPL": 200.0, "MSFT": 400.0, "NVDA": 100.0}


def _fetch(ticker: str, as_of: str) -> float | None:
    return PRICES.get(ticker.upper())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "phase3_test.db"


@pytest.fixture()
def store(db_path):
    s = SqliteStore(db_path=db_path)
    yield s
    s.close()


@pytest.fixture()
def client(db_path, store):
    """Minimal client — no portfolio seeding needed for universe/analyze tests."""
    app = create_app(db_path=db_path, store=store, price_fetcher=_fetch, watchlist=[])
    return TestClient(app)


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _screen_jobs(db_path) -> list[dict]:
    conn = connect(db_path)
    try:
        rows = conn.execute("SELECT * FROM jobs WHERE kind='screen'").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _single_jobs(db_path, batch_id: str) -> list[dict]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE kind='single' AND batch_id=?", (batch_id,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AC1 — GET /universe: defaults + available options
# ---------------------------------------------------------------------------


def test_get_universe_returns_defaults_when_unset(client):
    """AC1: GET /universe returns empty themes, US exchange, cap=10 when no row exists."""
    r = client.get("/universe")
    assert r.status_code == 200
    body = r.json()
    assert body["themes"] == []
    assert body["exchanges"] == ["US"]
    assert body["cap"] == 10


def test_get_universe_returns_all_available_themes(client):
    """AC1: available_themes contains all THEMES entries."""
    r = client.get("/universe")
    body = r.json()
    assert "available_themes" in body
    assert set(body["available_themes"]) == set(THEMES)
    assert len(body["available_themes"]) == len(THEMES)


def test_get_universe_returns_all_available_exchanges(client):
    """AC1: available_exchanges contains all EXCHANGES as {code, display} objects."""
    r = client.get("/universe")
    body = r.json()
    assert "available_exchanges" in body
    returned_codes = {e["code"] for e in body["available_exchanges"]}
    expected_codes = {e.code for e in EXCHANGES}
    assert returned_codes == expected_codes
    # Each entry must have both 'code' and 'display' keys
    for entry in body["available_exchanges"]:
        assert "code" in entry
        assert "display" in entry


def test_put_universe_valid_persists_and_echoes(client):
    """AC1: PUT /universe with valid data persists and echoes the normalised selection."""
    payload = {"themes": ["tech", "emerging"], "exchanges": ["US", "DE"], "cap": 15}
    r = client.put("/universe", json=payload)
    assert r.status_code == 200
    body = r.json()
    assert set(body["themes"]) == {"tech", "emerging"}
    assert set(body["exchanges"]) == {"US", "DE"}
    assert body["cap"] == 15


def test_put_universe_persisted_visible_on_get(client):
    """AC1: after PUT /universe, GET /universe returns the persisted values."""
    client.put("/universe", json={"themes": ["environmental"], "exchanges": ["GB"], "cap": 5})
    r = client.get("/universe")
    body = r.json()
    assert body["themes"] == ["environmental"]
    assert body["exchanges"] == ["GB"]
    assert body["cap"] == 5


def test_put_universe_invalid_theme_returns_422(client):
    """AC1: PUT /universe with an unknown theme → HTTP 422."""
    r = client.put("/universe", json={"themes": ["fintech"], "exchanges": ["US"], "cap": 10})
    assert r.status_code == 422


def test_put_universe_invalid_exchange_returns_422(client):
    """AC1: PUT /universe with an unknown exchange → HTTP 422."""
    r = client.put("/universe", json={"themes": ["tech"], "exchanges": ["XX"], "cap": 10})
    assert r.status_code == 422


def test_put_universe_cap_below_min_returns_422(client):
    """AC1: PUT /universe with cap < 1 → HTTP 422."""
    r = client.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 0})
    assert r.status_code == 422


def test_put_universe_cap_above_max_returns_422(client):
    """AC1: PUT /universe with cap > 50 → HTTP 422."""
    r = client.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 51})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# AC2 — POST /analyze screen mode: exactly ONE screen job, ZERO singles
# ---------------------------------------------------------------------------


def test_analyze_with_themes_enqueues_exactly_one_screen_job(client, db_path):
    """AC2: POST /analyze with themes → exactly ONE kind=screen job in jobs table."""
    client.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 10})
    r = client.post("/analyze")
    assert r.status_code == 200
    jobs = _screen_jobs(db_path)
    assert len(jobs) == 1
    assert jobs[0]["kind"] == "screen"


def test_analyze_with_themes_enqueues_zero_single_jobs(client, db_path):
    """AC2: POST /analyze with themes → ZERO kind=single jobs."""
    client.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 10})
    r = client.post("/analyze")
    batch_id = r.json()["batch_id"]
    singles = _single_jobs(db_path, batch_id)
    assert len(singles) == 0


def test_analyze_with_themes_returns_mode_screen(client):
    """AC2: POST /analyze with themes → response contains mode='screen'."""
    client.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 10})
    r = client.post("/analyze")
    body = r.json()
    assert body["mode"] == "screen"
    assert body["status"] == "queued"


def test_analyze_with_themes_returns_deterministic_batch_id(client):
    """AC2: batch_id matches rebalance_batch_id(today)."""
    client.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 10})
    r = client.post("/analyze")
    body = r.json()
    expected_batch_id = rebalance_batch_id(_today())
    assert body["batch_id"] == expected_batch_id


def test_analyze_screen_job_id_matches_batch_id_screen(client, db_path):
    """AC2: the screen job id is exactly '{batch_id}_screen'."""
    client.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 10})
    r = client.post("/analyze")
    batch_id = r.json()["batch_id"]
    jobs = _screen_jobs(db_path)
    assert jobs[0]["id"] == f"{batch_id}_screen"


def test_api_import_triggers_no_llm_client():
    """AC2: importing app.api must not pull in any LLM client (subprocess sys.modules delta).

    Replicates the existing AC3 assertion from test_api.py applied to Phase 3 paths.
    """
    code = (
        "import sys; before=set(sys.modules);"
        "import app.api;"
        "new=set(sys.modules)-before;"
        "bad=[m for m in new if m.split('.')[0] in "
        "{'anthropic','openai','langchain_anthropic','langchain_openai'} "
        "or m.startswith('tradingagents.llm_clients')];"
        "print('BAD:'+','.join(sorted(bad)) if bad else 'OK')"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd="/Users/kjellaso/Koding/TradingAgents",
    )
    assert out.stdout.strip().endswith("OK"), out.stdout + out.stderr


# ---------------------------------------------------------------------------
# AC12 — idempotency: two same-day POSTs, no in_progress reset
# ---------------------------------------------------------------------------


def test_two_analyze_same_day_return_same_batch_id(client, db_path):
    """AC12: two POST /analyze (screen mode, same day) → same batch_id."""
    client.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 10})
    first = client.post("/analyze").json()
    second = client.post("/analyze").json()
    assert first["batch_id"] == second["batch_id"]


def test_two_analyze_same_day_exactly_one_screen_job(client, db_path):
    """AC12: two POST /analyze same-day → still exactly ONE screen job in jobs table."""
    client.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 10})
    client.post("/analyze")
    client.post("/analyze")
    jobs = _screen_jobs(db_path)
    assert len(jobs) == 1


def test_second_analyze_does_not_reset_in_progress_screen_job(client, db_path):
    """AC12: second POST /analyze must not reset an in_progress screen job to pending.

    The screen enqueue uses ON CONFLICT(id) DO NOTHING, so once a job transitions
    to in_progress the second POST leaves it untouched.
    """
    client.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 10})
    first = client.post("/analyze").json()
    batch_id = first["batch_id"]
    screen_job_id = f"{batch_id}_screen"

    # Flip the screen job to in_progress directly in the DB.
    conn = connect(db_path)
    try:
        conn.execute(
            "UPDATE jobs SET status='in_progress', claimed_at=? WHERE id=?",
            (_now(), screen_job_id),
        )
        conn.commit()
    finally:
        conn.close()

    # Second POST — must not reset back to pending.
    client.post("/analyze")

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM jobs WHERE id=?", (screen_job_id,)
        ).fetchone()
    finally:
        conn.close()

    assert row is not None
    assert row["status"] == "in_progress", (
        f"Expected in_progress after second POST but got {row['status']!r} — "
        "second POST must not reset an in_progress screen job to pending"
    )


# ---------------------------------------------------------------------------
# AC15 — POST /analyze with EMPTY themes → legacy rebalance (back-compat)
# ---------------------------------------------------------------------------


def _seed_holding(db_path, ticker: str, qty: int = 10) -> None:
    """Seed a position row so 'held' is non-empty for the legacy path."""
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


def test_analyze_empty_themes_legacy_path_no_screen_job(db_path, store):
    """AC15: POST /analyze with no themes → no screen job created."""
    _seed_holding(db_path, "AAPL")
    app = create_app(db_path=db_path, store=store, price_fetcher=_fetch, watchlist=["MSFT"])
    client = TestClient(app)
    # universe_selection row absent → themes=[] → legacy path
    r = client.post("/analyze")
    assert r.status_code == 200
    assert len(_screen_jobs(db_path)) == 0


def test_analyze_empty_themes_legacy_path_has_single_jobs(db_path, store):
    """AC15: POST /analyze with no themes → single jobs enqueued for held ∪ watchlist."""
    _seed_holding(db_path, "AAPL")
    app = create_app(db_path=db_path, store=store, price_fetcher=_fetch, watchlist=["MSFT"])
    client = TestClient(app)
    r = client.post("/analyze")
    batch_id = r.json()["batch_id"]
    singles = _single_jobs(db_path, batch_id)
    tickers = {s["ticker"] for s in singles}
    assert "AAPL" in tickers
    assert "MSFT" in tickers


def test_analyze_empty_themes_legacy_path_response_shape(db_path, store):
    """AC15: legacy path response contains n_universe + strategy, NOT mode='screen'."""
    _seed_holding(db_path, "AAPL")
    app = create_app(db_path=db_path, store=store, price_fetcher=_fetch, watchlist=[])
    client = TestClient(app)
    r = client.post("/analyze")
    body = r.json()
    assert body["status"] == "queued"
    assert "n_universe" in body
    assert "mode" not in body  # legacy response does not include 'mode'


def test_analyze_empty_themes_legacy_path_has_apply_job(db_path, store):
    """AC15: legacy path enqueues a rebalance-apply job."""
    _seed_holding(db_path, "AAPL")
    app = create_app(db_path=db_path, store=store, price_fetcher=_fetch, watchlist=[])
    client = TestClient(app)
    r = client.post("/analyze")
    batch_id = r.json()["batch_id"]
    conn = connect(db_path)
    try:
        apply_row = conn.execute(
            "SELECT id FROM jobs WHERE kind='rebalance-apply' AND batch_id=?",
            (batch_id,),
        ).fetchone()
    finally:
        conn.close()
    assert apply_row is not None


def test_analyze_body_override_empty_themes_falls_back_to_legacy(db_path, store):
    """AC15: body override with themes=[] falls back to legacy rebalance path."""
    # First persist a theme selection so the stored selection has themes.
    client_with_themes = TestClient(
        create_app(db_path=db_path, store=store, price_fetcher=_fetch, watchlist=[])
    )
    client_with_themes.put("/universe", json={"themes": ["tech"], "exchanges": ["US"], "cap": 10})
    _seed_holding(db_path, "AAPL")

    # POST with explicit body override themes=[] → should use legacy path.
    r = client_with_themes.post("/analyze", json={"themes": []})
    body = r.json()
    # An empty list of themes is normalised to [] → falls back to legacy.
    # The legacy path returns n_universe in the response.
    assert body["status"] == "queued"
    # No screen job must be created for an explicitly empty themes override.
    assert len(_screen_jobs(db_path)) == 0


# ---------------------------------------------------------------------------
# GET /screen/{batch_id} — status derivation
# ---------------------------------------------------------------------------


def _seed_screen_state(
    db_path,
    batch_id: str,
    *,
    job_status: str | None = None,
    has_universe: bool = False,
    batch_status: str | None = None,
    rebalance_status: str | None = None,
) -> None:
    """Seed the DB rows needed to drive _derive_screen_status via GET /screen."""
    import json

    conn = connect(db_path)
    trade_date = _today()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Screen job row
        if job_status is not None:
            conn.execute(
                """
                INSERT INTO jobs (id, kind, ticker, trade_date, batch_id,
                                  status, priority, created_at)
                VALUES (?, 'screen', NULL, ?, ?, ?, 0, ?)
                ON CONFLICT(id) DO UPDATE SET status=excluded.status
                """,
                (f"{batch_id}_screen", trade_date, batch_id, job_status, _now()),
            )
        # Batch row
        if batch_status is not None:
            conn.execute(
                """
                INSERT INTO batches (batch_id, trade_date, status, strategy,
                                     defer_count, created_at)
                VALUES (?, ?, ?, 'value', 0, ?)
                ON CONFLICT(batch_id) DO UPDATE SET status=excluded.status
                """,
                (batch_id, trade_date, batch_status, _now()),
            )
        # screen_universe row
        if has_universe:
            conn.execute(
                """
                INSERT INTO screen_universe (batch_id, tickers, status, created_at)
                VALUES (?, ?, 'committed', ?)
                ON CONFLICT(batch_id) DO NOTHING
                """,
                (batch_id, json.dumps(["AAPL", "MSFT"]), _now()),
            )
        # Rebalance row
        if rebalance_status is not None:
            conn.execute(
                """
                INSERT INTO rebalances
                    (batch_id, trade_date, status, n_universe, n_done, n_failed,
                     n_orders, reason, created_at)
                VALUES (?, ?, ?, 0, 0, 0, 0, 'analyze-button', ?)
                """,
                (batch_id, trade_date, rebalance_status, _now()),
            )
        conn.execute("COMMIT")
    finally:
        conn.close()


def _screen_status(client, batch_id: str) -> str:
    r = client.get(f"/screen/{batch_id}")
    assert r.status_code == 200
    return r.json()["status"]


def test_screen_status_unknown_no_job_no_universe(client, db_path):
    """GET /screen: no screen job and no committed universe → 'unknown'."""
    status = _screen_status(client, "nonexistent_batch")
    assert status == "unknown"


def test_screen_status_pending_job_pending_no_universe(client, db_path):
    """GET /screen: screen job pending + no universe → 'pending'."""
    batch_id = "batch_pending"
    _seed_screen_state(db_path, batch_id, job_status="pending", has_universe=False)
    assert _screen_status(client, batch_id) == "pending"


def test_screen_status_screening_job_in_progress_no_universe(client, db_path):
    """GET /screen: screen job in_progress + no universe → 'screening'."""
    batch_id = "batch_screening"
    _seed_screen_state(db_path, batch_id, job_status="in_progress", has_universe=False)
    assert _screen_status(client, batch_id) == "screening"


def test_screen_status_analyzing_universe_committed_singles_pending(client, db_path):
    """GET /screen: committed universe + no terminal batch/rebalance → 'analyzing'."""
    batch_id = "batch_analyzing"
    _seed_screen_state(
        db_path, batch_id,
        job_status="done",
        has_universe=True,
        batch_status="open",
        rebalance_status=None,
    )
    assert _screen_status(client, batch_id) == "analyzing"


def test_screen_status_complete_rebalance_applied(client, db_path):
    """GET /screen: rebalance applied → 'complete'."""
    batch_id = "batch_complete"
    _seed_screen_state(
        db_path, batch_id,
        job_status="done",
        has_universe=True,
        rebalance_status="applied",
    )
    assert _screen_status(client, batch_id) == "complete"


def test_screen_status_complete_rebalance_noop(client, db_path):
    """GET /screen: rebalance noop → 'complete'."""
    batch_id = "batch_noop"
    _seed_screen_state(
        db_path, batch_id,
        job_status="done",
        has_universe=True,
        rebalance_status="noop",
    )
    assert _screen_status(client, batch_id) == "complete"


def test_screen_status_failed_job_failed_no_universe(client, db_path):
    """GET /screen: screen job failed + no committed universe → 'failed'."""
    batch_id = "batch_failed"
    _seed_screen_state(db_path, batch_id, job_status="failed", has_universe=False)
    assert _screen_status(client, batch_id) == "failed"


def test_screen_status_stalled_universe_committed_batch_failed(client, db_path):
    """GET /screen: committed universe + batch aborted (batch.status='failed') → 'stalled'."""
    batch_id = "batch_stalled"
    _seed_screen_state(
        db_path, batch_id,
        job_status="done",
        has_universe=True,
        batch_status="failed",
    )
    assert _screen_status(client, batch_id) == "stalled"


def test_screen_response_shape(client, db_path):
    """GET /screen response always includes batch_id, status, universe, results keys."""
    r = client.get("/screen/any_batch")
    assert r.status_code == 200
    body = r.json()
    for key in ("batch_id", "status", "universe", "results"):
        assert key in body


def test_screen_response_universe_populated_after_commit(client, db_path):
    """GET /screen: universe list is populated when screen_universe row exists."""
    import json

    batch_id = "batch_with_uni"
    conn = connect(db_path)
    try:
        conn.execute(
            "INSERT INTO screen_universe (batch_id, tickers, status, created_at) "
            "VALUES (?, ?, 'committed', ?)",
            (batch_id, json.dumps(["AAPL", "MSFT"]), _now()),
        )
        conn.commit()
    finally:
        conn.close()
    r = client.get(f"/screen/{batch_id}")
    body = r.json()
    assert set(body["universe"]) == {"AAPL", "MSFT"}


# ---------------------------------------------------------------------------
# _derive_screen_status unit tests (pure function)
# ---------------------------------------------------------------------------


def test_derive_screen_status_complete_via_rebalance():
    """_derive_screen_status: rebalance_status='applied' → 'complete'."""
    assert _derive_screen_status(
        job_status="done",
        has_universe=True,
        batch_status="open",
        rebalance_status="applied",
    ) == "complete"


def test_derive_screen_status_complete_via_noop():
    """_derive_screen_status: rebalance_status='noop' → 'complete'."""
    assert _derive_screen_status(
        job_status="done",
        has_universe=True,
        batch_status=None,
        rebalance_status="noop",
    ) == "complete"


def test_derive_screen_status_complete_via_batch_applied():
    """_derive_screen_status: batch_status='applied' → 'complete' even without rebalance."""
    assert _derive_screen_status(
        job_status="done",
        has_universe=True,
        batch_status="applied",
        rebalance_status=None,
    ) == "complete"


def test_derive_screen_status_failed():
    """_derive_screen_status: job failed + no universe → 'failed'."""
    assert _derive_screen_status(
        job_status="failed",
        has_universe=False,
        batch_status=None,
        rebalance_status=None,
    ) == "failed"


def test_derive_screen_status_stalled_batch_failed():
    """_derive_screen_status: has_universe=True + batch failed → 'stalled'."""
    assert _derive_screen_status(
        job_status="done",
        has_universe=True,
        batch_status="failed",
        rebalance_status=None,
    ) == "stalled"


def test_derive_screen_status_stalled_rebalance_failed():
    """_derive_screen_status: has_universe=True + rebalance failed → 'stalled'."""
    assert _derive_screen_status(
        job_status="done",
        has_universe=True,
        batch_status=None,
        rebalance_status="failed",
    ) == "stalled"


def test_derive_screen_status_analyzing():
    """_derive_screen_status: universe committed + no terminal state → 'analyzing'."""
    assert _derive_screen_status(
        job_status="done",
        has_universe=True,
        batch_status="open",
        rebalance_status=None,
    ) == "analyzing"


def test_derive_screen_status_pending():
    """_derive_screen_status: job pending + no universe → 'pending'."""
    assert _derive_screen_status(
        job_status="pending",
        has_universe=False,
        batch_status=None,
        rebalance_status=None,
    ) == "pending"


def test_derive_screen_status_screening():
    """_derive_screen_status: job in_progress + no universe → 'screening'."""
    assert _derive_screen_status(
        job_status="in_progress",
        has_universe=False,
        batch_status=None,
        rebalance_status=None,
    ) == "screening"


def test_derive_screen_status_unknown_no_job():
    """_derive_screen_status: no job + no universe → 'unknown'."""
    assert _derive_screen_status(
        job_status=None,
        has_universe=False,
        batch_status=None,
        rebalance_status=None,
    ) == "unknown"
