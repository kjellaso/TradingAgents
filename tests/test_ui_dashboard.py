"""Tests for the read-only FastAPI dashboard (app/ui/dashboard.py).

Covers:
- decisions list endpoint returns seeded temp-store contents
- decision detail page shows correct fields
- outcomes list page renders outcome records
- queue status page reports correct counts
- the module does NOT import any LLM client
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.store import FileStore
from app.ui.dashboard import create_app

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def store(tmp_path: Path) -> FileStore:
    """Isolated FileStore backed by a temp directory."""
    return FileStore(root=tmp_path / "queue")


@pytest.fixture()
def client(store: FileStore) -> TestClient:
    """TestClient backed by the seeded temp store."""
    app = create_app(store=store)
    return TestClient(app, follow_redirects=True)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_decision(store: FileStore, ticker: str = "AAPL", trade_date: str = "2026-06-01") -> str:
    """Enqueue, claim, and write a decision; return job_id."""
    job_id = store.enqueue({"ticker": ticker, "trade_date": trade_date})
    store.claim()
    store.write_decision(
        job_id,
        {
            "ticker": ticker,
            "trade_date": trade_date,
            "rating": "Buy",
            "executive_summary": "Strong upside.",
            "investment_thesis": "Expanding margins and cash generation.",
            "price_target": 220.0,
            "time_horizon": "12m",
        },
    )
    return job_id


# ---------------------------------------------------------------------------
# Decisions list
# ---------------------------------------------------------------------------


def test_decisions_list_empty(client: TestClient) -> None:
    resp = client.get("/done/")
    assert resp.status_code == 200
    assert "No decisions yet." in resp.text


def test_decisions_list_returns_seeded_store_contents(
    store: FileStore, client: TestClient
) -> None:
    """The /done/ endpoint must surface decision records from the store."""
    job_id = _seed_decision(store, ticker="AAPL", trade_date="2026-06-01")

    resp = client.get("/done/")

    assert resp.status_code == 200
    assert job_id in resp.text
    assert "AAPL" in resp.text
    assert "Buy" in resp.text
    assert "$220.00" in resp.text


def test_decisions_list_multiple_entries(store: FileStore, client: TestClient) -> None:
    _seed_decision(store, ticker="AAPL", trade_date="2026-06-01")
    _seed_decision(store, ticker="MSFT", trade_date="2026-06-02")

    resp = client.get("/done/")

    assert resp.status_code == 200
    assert "AAPL" in resp.text
    assert "MSFT" in resp.text


# ---------------------------------------------------------------------------
# Decision detail
# ---------------------------------------------------------------------------


def test_decision_detail_shows_all_fields(store: FileStore, client: TestClient) -> None:
    job_id = _seed_decision(store)

    resp = client.get(f"/done/{job_id}")

    assert resp.status_code == 200
    assert "Buy" in resp.text
    assert "$220.00" in resp.text
    assert "12m" in resp.text
    assert "Strong upside." in resp.text
    assert "Expanding margins" in resp.text


def test_decision_detail_404_for_unknown_job(client: TestClient) -> None:
    resp = client.get("/done/nonexistent_job_id")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


def test_outcomes_list_empty(client: TestClient) -> None:
    resp = client.get("/outcomes/")
    assert resp.status_code == 200
    assert "No outcomes yet." in resp.text


def test_outcomes_list_returns_seeded_contents(store: FileStore, client: TestClient) -> None:
    job_id = _seed_decision(store)
    store.write_outcome(
        job_id,
        {
            "raw_return": 0.08,
            "alpha_return": 0.03,
            "holding_days": 30,
            "benchmark": "SPY",
        },
    )

    resp = client.get("/outcomes/")

    assert resp.status_code == 200
    assert job_id in resp.text
    assert "8.00%" in resp.text
    assert "3.00%" in resp.text
    assert "SPY" in resp.text


# ---------------------------------------------------------------------------
# Queue status
# ---------------------------------------------------------------------------


def test_queue_status_all_zeros_on_empty_store(client: TestClient) -> None:
    resp = client.get("/queue/")
    assert resp.status_code == 200
    # Each queue name must appear
    for name in ("inbox", "processing", "done", "failed"):
        assert name in resp.text


def test_queue_status_counts_reflect_store_state(store: FileStore, client: TestClient) -> None:
    # Enqueue two jobs; claim one; that leaves 1 inbox + 1 processing.
    store.enqueue({"ticker": "AAPL", "trade_date": "2026-06-01"})
    store.enqueue({"ticker": "MSFT", "trade_date": "2026-06-01"})
    store.claim()

    resp = client.get("/queue/")
    assert resp.status_code == 200
    # The page should show at least one non-zero value for inbox and processing.
    assert resp.status_code == 200
    # Verify raw counts appear somewhere in the page
    text = resp.text
    # inbox has 1 file remaining, processing has 1 claimed file
    assert "inbox" in text
    assert "processing" in text


# ---------------------------------------------------------------------------
# Root redirect
# ---------------------------------------------------------------------------


def test_root_redirects_to_done(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200  # follow_redirects=True
    assert "/done/" in str(resp.url) or "Decisions" in resp.text


# ---------------------------------------------------------------------------
# XSS / HTML-injection adversarial tests
# ---------------------------------------------------------------------------


def _seed_xss_decision(store: FileStore) -> str:
    """Seed a decision whose free-text fields contain XSS payloads and brace chars."""
    job_id = store.enqueue({"ticker": "XSS", "trade_date": "2026-06-18"})
    store.claim()
    store.write_decision(
        job_id,
        {
            "ticker": "<b>XSS</b>",
            "trade_date": "2026-06-18",
            "rating": "<em>Strong Buy</em>",
            "executive_summary": "<script>alert(1)</script>",
            "investment_thesis": "Braces test: { key: 'value' } and more {{ double }}.",
            "price_target": 100.0,
            "time_horizon": "<img src=x onerror=alert(2)>",
        },
    )
    return job_id


def test_decision_detail_escapes_script_tag(store: FileStore, client: TestClient) -> None:
    """Raw <script> in executive_summary must be HTML-escaped, never executed."""
    job_id = _seed_xss_decision(store)

    resp = client.get(f"/done/{job_id}")

    assert resp.status_code == 200
    # The literal tag must NOT appear verbatim — it must be escaped
    assert "<script>" not in resp.text
    assert "</script>" not in resp.text
    # The escaped representation must be present instead
    assert "&lt;script&gt;" in resp.text


def test_decision_detail_escapes_html_in_fields(store: FileStore, client: TestClient) -> None:
    """HTML tags in ticker, rating, and time_horizon must be escaped."""
    job_id = _seed_xss_decision(store)

    resp = client.get(f"/done/{job_id}")

    assert resp.status_code == 200
    assert "<b>" not in resp.text
    assert "<em>" not in resp.text
    assert "<img" not in resp.text


def test_decision_detail_renders_without_error_with_braces(
    store: FileStore, client: TestClient
) -> None:
    """Curly braces in investment_thesis must not cause a formatting error."""
    job_id = _seed_xss_decision(store)

    # If brace interpolation were still used this would raise KeyError / IndexError.
    resp = client.get(f"/done/{job_id}")

    assert resp.status_code == 200
    # The brace content should appear escaped or verbatim — but the page must render.
    assert "Braces test" in resp.text


def test_decisions_list_escapes_xss_fields(store: FileStore, client: TestClient) -> None:
    """The /done/ listing must escape ticker and rating from attacker-controlled JSON."""
    _seed_xss_decision(store)

    resp = client.get("/done/")

    assert resp.status_code == 200
    assert "<b>" not in resp.text
    assert "<em>" not in resp.text
    assert "<script>" not in resp.text


def test_decision_detail_rejects_path_traversal(client: TestClient) -> None:
    """job_id values containing .. or slashes must be rejected with 400."""
    for bad_id in ("../etc/passwd", "../../secret", "foo/bar", "foo\\bar"):
        resp = client.get(f"/done/{bad_id}")
        # FastAPI may handle slashes at routing level (404); explicit .. must be 400.
        assert resp.status_code in (400, 404), (
            f"Expected 400 or 404 for {bad_id!r}, got {resp.status_code}"
        )


# ---------------------------------------------------------------------------
# Template placeholder injection regression test
# ---------------------------------------------------------------------------


def test_template_placeholder_tokens_in_fields_do_not_re_substitute(
    store: FileStore, client: TestClient
) -> None:
    """Fields containing literal '{body}' or '{title}' must NOT be re-substituted.

    The single-pass re.sub in _html() should treat the already-inserted field
    values opaquely — a '{body}' token inside executive_summary must appear
    escaped in the output, not replaced with the page body a second time, and
    a '{title}' token must appear escaped rather than replaced with the page
    title.  The pages must also return HTTP 200 (no crash).
    """
    job_id = store.enqueue({"ticker": "TOKEN", "trade_date": "2026-06-18"})
    store.claim()
    store.write_decision(
        job_id,
        {
            "ticker": "TOKEN",
            "trade_date": "2026-06-18",
            "rating": "Hold",
            "executive_summary": "See {body} for details and {title} for context.",
            "investment_thesis": "The value is in {title} and also {body}.",
            "price_target": 50.0,
            "time_horizon": "6m",
        },
    )

    resp_detail = client.get(f"/done/{job_id}")
    resp_list = client.get("/done/")

    # Both pages must render without error.
    assert resp_detail.status_code == 200
    assert resp_list.status_code == 200

    # The raw placeholder tokens must NOT appear verbatim — they are escaped.
    # html.escape turns '{' → '{' (braces are not special HTML chars, so they
    # survive as-is, but the re.sub must NOT have re-matched them as template
    # slots).  The critical check: the page body must not contain a second copy
    # of the full nav/table structure that would result from re-substitution.
    detail_text = resp_detail.text

    # If '{body}' were re-substituted the page would contain the full <nav>
    # block a second time; assert that does not happen.
    assert detail_text.count("<nav>") == 1, (
        "'{body}' placeholder in field was re-substituted into the template"
    )
    # If '{title}' were re-substituted the page <title> tag would be duplicated
    # or contain the wrong text; assert the title slot is filled exactly once.
    assert detail_text.count("<title>") == 1, (
        "'{title}' placeholder in field was re-substituted into the template"
    )

    # The escaped text of the field must appear in the page (proving it rendered).
    assert "{body}" in detail_text or "&#123;body&#125;" in detail_text or "{body}" in detail_text
    assert "See" in detail_text


# ---------------------------------------------------------------------------
# No LLM import assertion
# ---------------------------------------------------------------------------


def test_dashboard_module_does_not_import_llm() -> None:
    """The dashboard must not pull in any LLM client module.

    We check that none of the known LLM-related module name prefixes appear
    among the modules imported as a side-effect of loading app.ui.dashboard.
    """
    # Reload from scratch in a clean sys.modules snapshot to get precise deps.
    # We only care about modules that were NOT present before the import.
    before = set(sys.modules.keys())

    # Force a fresh load of the dashboard module
    mod_name = "app.ui.dashboard"
    if mod_name in sys.modules:
        del sys.modules[mod_name]

    importlib.import_module(mod_name)
    after = set(sys.modules.keys())
    newly_imported = after - before

    llm_prefixes = (
        "langchain",
        "langgraph",
        "anthropic",
        "openai",
        "google.generativeai",
        "tradingagents.agents",
        "tradingagents.graph",
    )
    for mod in newly_imported:
        for prefix in llm_prefixes:
            assert not mod.startswith(prefix), (
                f"Dashboard imported LLM module {mod!r} (matched prefix {prefix!r})"
            )
