"""Phase 1 — AC16: _migrate adds n_universe to a pre-existing batches table.

Tests confirm:
- Opening SqliteStore on a DB whose batches table was created WITHOUT n_universe
  causes _migrate to add the column (simulates upgrade of an old DB).
- The added column is nullable: a batches row can be inserted without supplying it
  (i.e. no NOT NULL constraint fires).
- The three new Phase 1 tables (universe_selection, screen_universe, screen_results)
  exist after opening a fresh SqliteStore.
- The ux_open_screen partial unique index exists.
- n_universe is present in a fresh DB created from _SCHEMA_SQL (regression guard).
"""

from __future__ import annotations

import sqlite3

import pytest

from app.sqlite_store import SqliteStore


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "migration.db"


# ---------------------------------------------------------------------------
# AC16 — _migrate adds n_universe to a pre-existing batches table
# ---------------------------------------------------------------------------


def _make_old_db(db_path):
    """Create a DB whose batches table lacks n_universe (simulates an old DB)."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE batches (
            batch_id   TEXT PRIMARY KEY,
            trade_date TEXT NOT NULL,
            status     TEXT NOT NULL DEFAULT 'open',
            strategy   TEXT NOT NULL DEFAULT 'value',
            defer_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT
        );
        """
    )
    conn.commit()
    conn.close()


def test_migrate_adds_n_universe_column_to_old_batches(tmp_path):
    db = tmp_path / "old.db"
    _make_old_db(db)

    store = SqliteStore(db_path=db)
    try:
        cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(batches)")}
    finally:
        store.close()

    assert "n_universe" in cols


def test_migrate_n_universe_is_nullable_on_old_db(tmp_path):
    """After migration, a batches row can be inserted without n_universe (NULL-able)."""
    db = tmp_path / "old.db"
    _make_old_db(db)

    store = SqliteStore(db_path=db)
    try:
        store._conn.execute(
            "INSERT INTO batches (batch_id, trade_date) VALUES ('b1', '2026-06-18')"
        )
        row = store._conn.execute(
            "SELECT n_universe FROM batches WHERE batch_id='b1'"
        ).fetchone()
        assert row is not None
        assert row["n_universe"] is None
    finally:
        store.close()


def test_migrate_is_idempotent_on_fresh_db(tmp_path):
    """Opening a fresh DB twice must not raise (column already present → no-op)."""
    db = tmp_path / "fresh.db"
    s1 = SqliteStore(db_path=db)
    s1.close()
    s2 = SqliteStore(db_path=db)
    cols = {r["name"] for r in s2._conn.execute("PRAGMA table_info(batches)")}
    s2.close()
    assert "n_universe" in cols


# ---------------------------------------------------------------------------
# AC16 — fresh DB: new Phase 1 tables exist
# ---------------------------------------------------------------------------


def test_fresh_db_has_universe_selection_table(db_path):
    store = SqliteStore(db_path=db_path)
    try:
        names = {
            r["name"]
            for r in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        store.close()
    assert "universe_selection" in names


def test_fresh_db_has_screen_universe_table(db_path):
    store = SqliteStore(db_path=db_path)
    try:
        names = {
            r["name"]
            for r in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        store.close()
    assert "screen_universe" in names


def test_fresh_db_has_screen_results_table(db_path):
    store = SqliteStore(db_path=db_path)
    try:
        names = {
            r["name"]
            for r in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    finally:
        store.close()
    assert "screen_results" in names


# ---------------------------------------------------------------------------
# AC16 — ux_open_screen partial unique index exists
# ---------------------------------------------------------------------------


def test_fresh_db_has_ux_open_screen_index(db_path):
    store = SqliteStore(db_path=db_path)
    try:
        names = {
            r["name"]
            for r in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
    finally:
        store.close()
    assert "ux_open_screen" in names


def test_ux_open_screen_blocks_second_open_screen_same_date(db_path):
    """The partial index allows at most one open screen job per trade_date."""
    store = SqliteStore(db_path=db_path)
    try:
        store.enqueue(
            {"kind": "screen", "trade_date": "2026-06-18", "batch_id": "b1"}
        )
        with pytest.raises(sqlite3.IntegrityError):
            store.enqueue(
                {"kind": "screen", "trade_date": "2026-06-18", "batch_id": "b2"}
            )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# AC16 — fresh DB: n_universe column present (regression guard)
# ---------------------------------------------------------------------------


def test_fresh_db_batches_has_n_universe_column(db_path):
    """_SCHEMA_SQL already includes n_universe; this guards against regressions."""
    store = SqliteStore(db_path=db_path)
    try:
        cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(batches)")}
    finally:
        store.close()
    assert "n_universe" in cols


def test_fresh_db_n_universe_is_nullable(db_path):
    """n_universe in a fresh DB must accept NULL (not a NOT NULL column)."""
    store = SqliteStore(db_path=db_path)
    try:
        # Insert a batches row without n_universe
        store._conn.execute(
            "INSERT INTO batches (batch_id, trade_date) VALUES ('bx', '2026-06-18')"
        )
        row = store._conn.execute(
            "SELECT n_universe FROM batches WHERE batch_id='bx'"
        ).fetchone()
        assert row["n_universe"] is None
    finally:
        store.close()
