"""Regression tests for the MEDIUM/LOW fixes applied in the second review pass.

Fix 1 — CORS hardening (app/api.py create_app):
    default allow_origins is NO LONGER ["*"].  Precedence:
      explicit cors_origins arg
      > TRADINGAGENTS_CORS env (comma-separated; "*" allowed as explicit opt-in)
      > default ["http://localhost:3000", "http://127.0.0.1:3000"]

Fix 2 — rationale length cap (app/screen_support.py::commit_universe):
    stored screen_results.rationale is truncated to _MAX_RATIONALE_LEN (2000)
    chars; None stays None.

Fix 3 — default-strategy constant (screen_support.fan_out and
    SqliteStore.enqueue_screened_batch):
    both default strategy=DEFAULT_STRATEGY instead of the literal "value" —
    pure refactor, behaviour identical.

All tests are fully offline: no LLM, no yfinance, tmp_path DBs only.
Pattern: mirrors test_api.py / test_phase3_api.py / test_review_fixes.py.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.middleware.cors import CORSMiddleware

from app.api import create_app
from app.screen_support import _MAX_RATIONALE_LEN, commit_universe
from app.sqlite_store import SqliteStore, connect
from app.strategy import DEFAULT_STRATEGY

# ---------------------------------------------------------------------------
# Shared fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "review2.db"


@pytest.fixture()
def store(db_path):
    s = SqliteStore(db_path=db_path)
    yield s
    s.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utcnow():
    return datetime.now(timezone.utc).isoformat()


def _prices(**kw):
    """Return a price fetcher stub backed by a fixed {ticker: price} map."""

    def fetch(ticker, _as_of):
        return kw.get(ticker)

    return fetch


def _find_cors_middleware(app):
    """Return the CORSMiddleware entry from app.user_middleware, or None."""
    for middleware in app.user_middleware:
        # Starlette stores middleware as Middleware(cls, **kwargs) namedtuples.
        # The class is the first element; kwargs are the remaining fields.
        cls = getattr(middleware, "cls", None)
        if cls is CORSMiddleware:
            return middleware
    return None


def _cors_allow_origins(app):
    """Extract the allow_origins kwarg from the CORSMiddleware entry."""
    entry = _find_cors_middleware(app)
    assert entry is not None, "CORSMiddleware not found in app.user_middleware"
    # Starlette Middleware stores extra kwargs in a 'kwargs' dict attribute.
    return entry.kwargs["allow_origins"]


# ---------------------------------------------------------------------------
# Fix 1 — CORS hardening
# ---------------------------------------------------------------------------


def test_cors_default_uses_localhost_not_wildcard(db_path, store, monkeypatch):
    """create_app() with no cors_origins arg and no env var → localhost list, NOT '*'.

    Ensures the hardened default (two localhost origins) is active out of the
    box so state-mutating endpoints (PUT /universe, POST /analyze) are not
    exposed to any origin in a vanilla deployment.
    """
    monkeypatch.delenv("TRADINGAGENTS_CORS", raising=False)
    app = create_app(db_path=db_path, store=store, price_fetcher=_prices())
    origins = _cors_allow_origins(app)
    assert "*" not in origins, (
        "Default CORS must NOT be wildcard — it must restrict to localhost dev origins"
    )
    assert "http://localhost:3000" in origins
    assert "http://127.0.0.1:3000" in origins


def test_cors_default_is_exactly_localhost_list(db_path, store, monkeypatch):
    """Default CORS allow_origins is exactly the two localhost dev origins."""
    monkeypatch.delenv("TRADINGAGENTS_CORS", raising=False)
    app = create_app(db_path=db_path, store=store, price_fetcher=_prices())
    origins = _cors_allow_origins(app)
    assert sorted(origins) == sorted([
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ])


def test_cors_env_wildcard_is_accepted(db_path, store, monkeypatch):
    """TRADINGAGENTS_CORS='*' → allow_origins == ['*'] (explicit opt-in)."""
    monkeypatch.setenv("TRADINGAGENTS_CORS", "*")
    app = create_app(db_path=db_path, store=store, price_fetcher=_prices())
    origins = _cors_allow_origins(app)
    assert origins == ["*"], (
        "TRADINGAGENTS_CORS='*' must be honoured as an explicit opt-in to wildcard"
    )


def test_cors_env_comma_separated_multiple_origins(db_path, store, monkeypatch):
    """TRADINGAGENTS_CORS with comma-separated origins → all entries honoured."""
    monkeypatch.setenv("TRADINGAGENTS_CORS", "https://app.example.com,https://stage.example.com")
    app = create_app(db_path=db_path, store=store, price_fetcher=_prices())
    origins = _cors_allow_origins(app)
    assert set(origins) == {"https://app.example.com", "https://stage.example.com"}


def test_cors_explicit_arg_wins_over_env(db_path, store, monkeypatch):
    """Explicit cors_origins arg overrides TRADINGAGENTS_CORS env var."""
    monkeypatch.setenv("TRADINGAGENTS_CORS", "*")
    explicit = ["http://x.example.com"]
    app = create_app(
        db_path=db_path, store=store, price_fetcher=_prices(),
        cors_origins=explicit,
    )
    origins = _cors_allow_origins(app)
    assert origins == explicit, (
        "Explicit cors_origins arg must win over TRADINGAGENTS_CORS env var"
    )


def test_cors_explicit_arg_wins_over_default(db_path, store, monkeypatch):
    """Explicit cors_origins arg overrides the built-in localhost default."""
    monkeypatch.delenv("TRADINGAGENTS_CORS", raising=False)
    explicit = ["https://prod.example.com"]
    app = create_app(
        db_path=db_path, store=store, price_fetcher=_prices(),
        cors_origins=explicit,
    )
    origins = _cors_allow_origins(app)
    assert origins == explicit
    assert "http://localhost:3000" not in origins


# ---------------------------------------------------------------------------
# Fix 2 — rationale length cap in commit_universe
# ---------------------------------------------------------------------------


def test_commit_universe_truncates_long_rationale(db_path):
    """A rationale longer than _MAX_RATIONALE_LEN is stored truncated to that limit."""
    store = SqliteStore(db_path=db_path)
    store.close()

    long_rationale = "X" * 5000
    batch_id = "batch_rationale_cap"
    rows = [{"ticker": "AAPL", "theme": "tech", "exchange": "US", "rationale": long_rationale}]

    commit_universe(batch_id, ["AAPL"], rows=rows, db_path=db_path)

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT rationale FROM screen_results WHERE batch_id=? AND ticker='AAPL'",
            (batch_id,),
        ).fetchone()
    finally:
        conn.close()

    assert row is not None
    stored = row["rationale"]
    assert len(stored) == _MAX_RATIONALE_LEN, (
        f"Expected rationale truncated to {_MAX_RATIONALE_LEN} chars, got {len(stored)}"
    )
    assert stored == long_rationale[:_MAX_RATIONALE_LEN]


def test_commit_universe_none_rationale_stored_as_none(db_path):
    """A rationale of None is stored as NULL (not converted to the string 'None')."""
    store = SqliteStore(db_path=db_path)
    store.close()

    batch_id = "batch_rationale_none"
    rows = [{"ticker": "MSFT", "theme": "tech", "exchange": "US", "rationale": None}]

    commit_universe(batch_id, ["MSFT"], rows=rows, db_path=db_path)

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT rationale FROM screen_results WHERE batch_id=? AND ticker='MSFT'",
            (batch_id,),
        ).fetchone()
    finally:
        conn.close()

    assert row is not None
    assert row["rationale"] is None, (
        "rationale=None must be stored as SQL NULL, not the string 'None'"
    )


def test_commit_universe_short_rationale_stored_unchanged(db_path):
    """A rationale shorter than _MAX_RATIONALE_LEN is stored in full, unmodified."""
    store = SqliteStore(db_path=db_path)
    store.close()

    short_rationale = "Strong fundamentals with healthy margins."
    batch_id = "batch_rationale_short"
    rows = [{"ticker": "NVDA", "theme": "tech", "exchange": "US", "rationale": short_rationale}]

    commit_universe(batch_id, ["NVDA"], rows=rows, db_path=db_path)

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT rationale FROM screen_results WHERE batch_id=? AND ticker='NVDA'",
            (batch_id,),
        ).fetchone()
    finally:
        conn.close()

    assert row is not None
    assert row["rationale"] == short_rationale


def test_commit_universe_rationale_exactly_at_limit_stored_unchanged(db_path):
    """A rationale of exactly _MAX_RATIONALE_LEN chars is stored unchanged (boundary)."""
    store = SqliteStore(db_path=db_path)
    store.close()

    exact_rationale = "A" * _MAX_RATIONALE_LEN
    batch_id = "batch_rationale_exact"
    rows = [{"ticker": "TSLA", "theme": "tech", "exchange": "US", "rationale": exact_rationale}]

    commit_universe(batch_id, ["TSLA"], rows=rows, db_path=db_path)

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT rationale FROM screen_results WHERE batch_id=? AND ticker='TSLA'",
            (batch_id,),
        ).fetchone()
    finally:
        conn.close()

    assert row is not None
    assert row["rationale"] == exact_rationale
    assert len(row["rationale"]) == _MAX_RATIONALE_LEN


# ---------------------------------------------------------------------------
# Fix 3 — default-strategy constant: fan_out and enqueue_screened_batch use
#          DEFAULT_STRATEGY, not the literal "value"
# ---------------------------------------------------------------------------


def test_enqueue_screened_batch_default_strategy_matches_constant(db_path):
    """enqueue_screened_batch with no strategy arg records DEFAULT_STRATEGY on a fresh batch row.

    This is the INSERT path (batch row absent): the default parameter value must
    equal app.strategy.DEFAULT_STRATEGY.  If the literal 'value' and
    DEFAULT_STRATEGY ever diverge this test catches the mismatch.
    """
    store = SqliteStore(db_path=db_path)
    batch_id = "batch_default_strategy"
    trade_date = "2026-06-19"

    # Seed the screen job so the screen-job mark-done step inside
    # enqueue_screened_batch has a row to update.
    screen_job_id = f"{batch_id}_screen"
    store._write(
        lambda c: c.execute(
            """
            INSERT INTO jobs (id, kind, ticker, trade_date, batch_id,
                              status, priority, created_at)
            VALUES (?, 'screen', NULL, ?, ?, 'in_progress', 0, ?)
            ON CONFLICT(id) DO NOTHING
            """,
            (screen_job_id, trade_date, batch_id, _utcnow()),
        )
    )

    # Call with NO strategy arg → should use DEFAULT_STRATEGY.
    store.enqueue_screened_batch(
        batch_id, trade_date, ["AAPL"], screen_job_id=screen_job_id
    )

    row = store._conn.execute(
        "SELECT strategy FROM batches WHERE batch_id=?", (batch_id,)
    ).fetchone()
    store.close()

    assert row is not None
    assert row["strategy"] == DEFAULT_STRATEGY, (
        f"enqueue_screened_batch default strategy must be DEFAULT_STRATEGY "
        f"('{DEFAULT_STRATEGY}'), got '{row['strategy']}'"
    )


def test_fan_out_default_strategy_records_default_strategy_constant(db_path):
    """fan_out with no strategy arg records DEFAULT_STRATEGY on the inserted batch row.

    fan_out is a thin wrapper over enqueue_screened_batch; verify the default
    propagates end-to-end through that wrapper so the screen_support module's
    API is consistent with the sqlite_store default.
    """
    from app.screen_support import fan_out

    store = SqliteStore(db_path=db_path)
    batch_id = "batch_fan_out_default"
    trade_date = "2026-06-19"
    screen_job_id = f"{batch_id}_screen"

    store._write(
        lambda c: c.execute(
            """
            INSERT INTO jobs (id, kind, ticker, trade_date, batch_id,
                              status, priority, created_at)
            VALUES (?, 'screen', NULL, ?, ?, 'in_progress', 0, ?)
            ON CONFLICT(id) DO NOTHING
            """,
            (screen_job_id, trade_date, batch_id, _utcnow()),
        )
    )
    store.close()

    # fan_out opens its own SqliteStore; call without strategy kwarg.
    n = fan_out(
        batch_id, trade_date, ["AAPL", "MSFT"],
        screen_job_id=screen_job_id, db_path=db_path,
    )

    assert n == 2

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT strategy FROM batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
    finally:
        conn.close()

    assert row is not None
    assert row["strategy"] == DEFAULT_STRATEGY, (
        f"fan_out default strategy must be DEFAULT_STRATEGY ('{DEFAULT_STRATEGY}'), "
        f"got '{row['strategy']}'"
    )


def test_default_strategy_constant_value_is_value():
    """DEFAULT_STRATEGY equals 'value' — documents the current constant for readers.

    If the constant is renamed or changed this test catches it so consumers
    of the literal 'value' elsewhere in the codebase can be updated.
    """
    assert DEFAULT_STRATEGY == "value"
