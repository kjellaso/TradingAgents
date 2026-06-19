"""Unit tests for the no-LLM job scheduler (:mod:`app.scheduler`).

The load-bearing test here is AC8: enqueuing a job through the scheduler must
not import any LLM client (``anthropic``, ``openai``, or
``tradingagents.llm_clients``). The cost model depends on the app half staying
LLM-free.
"""

import json
import subprocess
import sys

import pytest

from app.scheduler import (
    enqueue_from_watchlist,
    enqueue_ticker,
    guess_asset_type,
    load_watchlist,
    run_schedule,
)
from app.store import FileStore


@pytest.fixture()
def store(tmp_path):
    return FileStore(root=tmp_path / "queue")


def test_enqueue_ticker_appears_in_inbox(store):
    job_id = enqueue_ticker("nvda", "2026-06-18", store=store)

    assert job_id == "2026-06-18_NVDA"
    record = json.loads((store.inbox_dir / f"{job_id}.json").read_text())
    assert record["ticker"] == "NVDA"
    assert record["trade_date"] == "2026-06-18"
    assert record["asset_type"] == "stock"
    assert record["reason"] == "scheduler"


def test_enqueue_ticker_defaults_date_to_today(store):
    job_id = enqueue_ticker("AAPL", store=store)
    # job_id is "<today>_AAPL"; just assert the shape and that it landed.
    assert job_id.endswith("_AAPL")
    assert (store.inbox_dir / f"{job_id}.json").exists()


def test_enqueue_rejects_empty_ticker_and_bad_date(store):
    with pytest.raises(ValueError):
        enqueue_ticker("   ", store=store)
    with pytest.raises(ValueError):
        enqueue_ticker("AAPL", "06/18/2026", store=store)


def test_guess_asset_type():
    assert guess_asset_type("BTC-USD") == "crypto"
    assert guess_asset_type("eth-usdt") == "crypto"
    assert guess_asset_type("NVDA") == "stock"


def test_load_text_watchlist(tmp_path):
    wl = tmp_path / "watchlist.txt"
    wl.write_text("# my list\nNVDA\nbtc-usd,crypto\n\nAAPL\n")

    entries = load_watchlist(wl)

    assert entries == [
        {"ticker": "NVDA"},
        {"ticker": "BTC-USD", "asset_type": "crypto"},
        {"ticker": "AAPL"},
    ]


def test_load_json_watchlist(tmp_path):
    wl = tmp_path / "watchlist.json"
    wl.write_text(json.dumps(["NVDA", {"ticker": "aapl", "priority": 5}]))

    entries = load_watchlist(wl)

    assert {"ticker": "NVDA"} in entries
    assert {"ticker": "AAPL", "priority": 5} in entries


def test_enqueue_from_watchlist(tmp_path, store):
    wl = tmp_path / "watchlist.txt"
    wl.write_text("NVDA\nAAPL\n")

    job_ids = enqueue_from_watchlist(wl, "2026-06-18", store=store)

    assert sorted(job_ids) == ["2026-06-18_AAPL", "2026-06-18_NVDA"]
    assert len(list(store.inbox_dir.glob("*.json"))) == 2


def test_run_schedule_enqueues_due_and_is_idempotent(tmp_path, store):
    from datetime import date

    cfg = {"cadence_days": 1, "watchlist": ["NVDA", {"ticker": "AAPL", "priority": 3}]}
    today = date(2026, 6, 18)

    first = run_schedule(cfg, now=today, store=store)
    assert sorted(first) == ["2026-06-18_AAPL", "2026-06-18_NVDA"]

    # Second run same day: jobs already pending -> nothing new enqueued.
    second = run_schedule(cfg, now=today, store=store)
    assert second == []


def test_run_schedule_respects_cadence(tmp_path, store):
    from datetime import date

    # A decision already exists for NVDA dated 2026-06-17.
    store.enqueue({"ticker": "NVDA", "trade_date": "2026-06-17"})
    store.claim()
    store.write_decision("2026-06-17_NVDA", {"rating": "Hold"})

    cfg = {"watchlist": [{"ticker": "NVDA", "cadence_days": 7}]}
    # Only one day later, cadence is 7 -> not due yet.
    assert run_schedule(cfg, now=date(2026, 6, 18), store=store) == []
    # Eight days later -> due again.
    assert run_schedule(cfg, now=date(2026, 6, 25), store=store) == ["2026-06-25_NVDA"]


def test_scheduler_import_triggers_no_llm_client():
    """AC8: importing the scheduler triggers no LLM-client import.

    Run in a fresh subprocess and measure the ``sys.modules`` *delta* caused by
    the import. Asserting against the in-process global ``sys.modules`` is
    fragile — an earlier LLM-importing test in the full suite contaminates it —
    so we check what the import itself pulls in, in a clean interpreter.
    """
    code = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "import app.scheduler  # noqa\n"
        "new = set(sys.modules) - before\n"
        "forbidden = ('anthropic', 'openai', 'tradingagents.llm_clients', 'langchain_anthropic')\n"
        "leaked = sorted(m for m in new if m.split('.')[0] in {f.split('.')[0] for f in forbidden})\n"
        "assert not leaked, 'scheduler import pulled in LLM modules: ' + repr(leaked)\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd="/Users/kjellaso/Koding/TradingAgents",
    )
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout


def test_enqueue_path_in_fresh_interpreter_loads_no_llm(tmp_path):
    """AC8 (strongest form): run the full enqueue path in a clean interpreter.

    Importing + executing the scheduler must never have loaded an LLM client.
    A subprocess guarantees no other test polluted ``sys.modules`` first.
    """
    db = tmp_path / "store.db"
    code = (
        "import sys\n"
        "from app.scheduler import enqueue_ticker\n"
        f"jid = enqueue_ticker('NVDA', '2026-06-18', root={str(db)!r})\n"
        "from app.sqlite_store import SqliteStore\n"
        f"store = SqliteStore(db_path={str(db)!r})\n"
        "assert store.has_open_job('NVDA', '2026-06-18'), 'job not enqueued'\n"
        "forbidden = ('anthropic', 'openai', 'tradingagents.llm_clients', 'langchain_anthropic')\n"
        "leaked = [n for n in forbidden if n in sys.modules]\n"
        "assert not leaked, 'LLM modules leaked: ' + repr(leaked)\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd="/Users/kjellaso/Koding/TradingAgents",
    )
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout
