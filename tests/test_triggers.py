"""Unit tests for the no-LLM re-analysis triggers (:mod:`app.triggers`).

Each rule (stale / price move / news) must fire on the right mocked inputs and
enqueue exactly one job carrying the right reason, and the module must import no
LLM client.
"""

import json
import subprocess
import sys
from datetime import date

import pytest

from app.store import FileStore
from app.triggers import (
    TriggerConfig,
    evaluate_ticker,
    run_triggers,
)


@pytest.fixture()
def store(tmp_path):
    return FileStore(root=tmp_path / "queue")


def _write_decision(store, ticker, trade_date, *, price=None, extra=None):
    """Seed a done decision for a ticker via the store's normal write path."""
    store.enqueue({"ticker": ticker, "trade_date": trade_date})
    store.claim()
    decision = {"rating": "Hold"}
    if price is not None:
        decision["price"] = price
    if extra:
        decision.update(extra)
    store.write_decision(f"{trade_date}_{ticker}", decision)


# -- stale rule ------------------------------------------------------------


def test_stale_fires_when_no_prior_decision(store):
    hit = evaluate_ticker("NVDA", store, now=date(2026, 6, 18))
    assert hit.fired
    assert "stale: no prior decision" in hit.reason


def test_stale_fires_when_decision_older_than_max_age(store):
    _write_decision(store, "NVDA", "2026-06-01")
    cfg = TriggerConfig(max_age_days=7, move_pct=None)

    hit = evaluate_ticker("NVDA", store, cfg, now=date(2026, 6, 18))

    assert hit.fired
    assert "stale" in hit.reason


def test_stale_does_not_fire_when_recent(store):
    _write_decision(store, "NVDA", "2026-06-16")
    cfg = TriggerConfig(max_age_days=7, move_pct=None)

    hit = evaluate_ticker("NVDA", store, cfg, now=date(2026, 6, 18))

    assert not hit.fired


# -- price-move rule -------------------------------------------------------


def test_price_move_fires_above_threshold(store):
    _write_decision(store, "NVDA", "2026-06-16", price=100.0)
    cfg = TriggerConfig(max_age_days=999, move_pct=10.0)  # stale disabled in practice

    # +15% move -> fires; injected fetcher keeps it offline.
    hit = evaluate_ticker(
        "NVDA", store, cfg, now=date(2026, 6, 18), price_fetcher=lambda t, d: 115.0
    )

    assert hit.fired
    assert "price move" in hit.reason
    assert "+15.0%" in hit.reason


def test_price_move_does_not_fire_within_threshold(store):
    _write_decision(store, "NVDA", "2026-06-16", price=100.0)
    cfg = TriggerConfig(max_age_days=999, move_pct=10.0)

    hit = evaluate_ticker(
        "NVDA", store, cfg, now=date(2026, 6, 18), price_fetcher=lambda t, d: 103.0
    )

    assert not hit.fired


def test_price_move_skipped_without_prior_price(store):
    _write_decision(store, "NVDA", "2026-06-16")  # no price recorded
    cfg = TriggerConfig(max_age_days=999, move_pct=10.0)

    hit = evaluate_ticker(
        "NVDA", store, cfg, now=date(2026, 6, 18), price_fetcher=lambda t, d: 999.0
    )

    assert not hit.fired


# -- news rule -------------------------------------------------------------


def test_news_fires_above_threshold(store):
    _write_decision(store, "NVDA", "2026-06-16")
    cfg = TriggerConfig(max_age_days=999, move_pct=None, news_count=3)

    hit = evaluate_ticker(
        "NVDA", store, cfg, now=date(2026, 6, 18), news_counter=lambda t, since: 5
    )

    assert hit.fired
    assert "news: 5 items" in hit.reason


def test_news_does_not_fire_below_threshold(store):
    _write_decision(store, "NVDA", "2026-06-16")
    cfg = TriggerConfig(max_age_days=999, move_pct=None, news_count=3)

    hit = evaluate_ticker(
        "NVDA", store, cfg, now=date(2026, 6, 18), news_counter=lambda t, since: 2
    )

    assert not hit.fired


# -- run_triggers enqueue behaviour ----------------------------------------


def test_run_triggers_enqueues_exactly_one_job_with_reason(store):
    cfg = TriggerConfig(move_pct=None)  # only stale; no prior -> fires
    hits = run_triggers(["NVDA"], store, cfg, now=date(2026, 6, 18))

    assert len(hits) == 1
    hit = hits[0]
    assert hit.fired
    assert hit.job_id == "2026-06-18_NVDA"

    inbox = list(store.inbox_dir.glob("*.json"))
    assert len(inbox) == 1
    record = json.loads(inbox[0].read_text())
    assert record["ticker"] == "NVDA"
    assert "stale" in record["reason"]


def test_run_triggers_combines_reasons_into_single_job(store):
    """Multiple rules firing -> one job, combined reason, no duplicate."""
    _write_decision(store, "NVDA", "2026-06-01", price=100.0)
    cfg = TriggerConfig(max_age_days=7, move_pct=10.0)

    hits = run_triggers(
        ["NVDA"], store, cfg, now=date(2026, 6, 18), price_fetcher=lambda t, d: 130.0
    )

    assert len(hits) == 1
    hit = hits[0]
    assert hit.fired
    assert "stale" in hit.reason and "price move" in hit.reason
    # Exactly one job enqueued despite two rules firing.
    assert len(list(store.inbox_dir.glob("*.json"))) == 1


def test_run_triggers_skips_when_job_already_open(store):
    cfg = TriggerConfig(move_pct=None)
    # Pre-existing open job for today.
    store.enqueue({"ticker": "NVDA", "trade_date": "2026-06-18"})

    hits = run_triggers(["NVDA"], store, cfg, now=date(2026, 6, 18))

    assert hits[0].fired
    assert hits[0].job_id is None  # not re-enqueued
    assert len(list(store.inbox_dir.glob("*.json"))) == 1


def test_run_triggers_no_fire_no_enqueue(store):
    _write_decision(store, "NVDA", "2026-06-17")
    cfg = TriggerConfig(max_age_days=7, move_pct=None)

    hits = run_triggers(["NVDA"], store, cfg, now=date(2026, 6, 18))

    assert not hits[0].fired
    assert hits[0].job_id is None
    assert list(store.inbox_dir.glob("*.json")) == []


# -- no-LLM guarantee ------------------------------------------------------


def test_triggers_import_triggers_no_llm_client():
    """Importing the triggers module pulls in no LLM client.

    Measured as a ``sys.modules`` delta in a fresh subprocess. A plain
    in-process check against global ``sys.modules`` is fragile — an earlier
    LLM-importing test in the full suite would contaminate it — so we assert on
    what the import itself introduces, in a clean interpreter.
    """
    code = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "import app.triggers  # noqa\n"
        "new = set(sys.modules) - before\n"
        "forbidden = ('anthropic', 'openai', 'tradingagents.llm_clients', 'langchain_anthropic')\n"
        "roots = {f.split('.')[0] for f in forbidden}\n"
        "leaked = sorted(m for m in new if m.split('.')[0] in roots)\n"
        "assert not leaked, 'triggers import pulled in LLM modules: ' + repr(leaked)\n"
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


def test_trigger_path_in_fresh_interpreter_loads_no_llm(tmp_path):
    """Run the full trigger->enqueue path in a clean interpreter; assert no LLM import."""
    queue = tmp_path / "queue"
    code = (
        "import sys\n"
        "from datetime import date\n"
        "from app.store import FileStore\n"
        "from app.triggers import run_triggers, TriggerConfig\n"
        f"store = FileStore(root={str(queue)!r})\n"
        "hits = run_triggers(['NVDA'], store, TriggerConfig(move_pct=None), now=date(2026,6,18))\n"
        "assert hits[0].fired and hits[0].job_id == '2026-06-18_NVDA'\n"
        "from pathlib import Path\n"
        f"assert (Path({str(queue)!r})/'inbox'/'2026-06-18_NVDA.json').exists()\n"
        "forbidden = ('anthropic','openai','tradingagents.llm_clients','langchain_anthropic')\n"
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
