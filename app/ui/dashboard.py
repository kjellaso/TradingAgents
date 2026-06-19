"""Read-only FastAPI dashboard for the TradingAgents file store.

Endpoints
---------
GET /               — redirect to /done/
GET /done/          — list all completed decisions
GET /done/{job_id}  — decision detail (rating, thesis, price target)
GET /outcomes/      — list all recorded outcomes
GET /queue/         — queue status: counts per directory (inbox / processing / done / failed)

All responses are server-rendered HTML (no JS framework, no build step).
This module does NOT import any LLM client and does NOT mutate the store.
"""

from __future__ import annotations

import html
import re
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from app.sqlite_store import SqliteStore
from app.store import Store

# ---------------------------------------------------------------------------
# App factory — accepts an optional store so tests can inject a temp one.
# ---------------------------------------------------------------------------


def create_app(store: Store | None = None) -> FastAPI:
    """Return a configured FastAPI application.

    Parameters
    ----------
    store:
        Optional :class:`~app.store.Store` to read through (any backend).
        Defaults to a ``SqliteStore`` at the default DB path.
    """
    _store = store if store is not None else SqliteStore()

    app = FastAPI(
        title="TradingAgents Dashboard",
        description="Read-only view of the analysis queue and decisions.",
        version="1.0.0",
    )

    # -- helpers ---------------------------------------------------------------

    def _html(title: str, body: str) -> HTMLResponse:
        # Single-pass substitution: re.sub scans _PAGE_TEMPLATE exactly once and
        # never re-scans the inserted values, so neither title nor body can carry
        # the other's placeholder (e.g. a literal "{body}") and have it
        # re-substituted — a coupling that chained str.replace() calls would have.
        # Only the exact "{title}"/"{body}" tokens match, so literal CSS braces in
        # the template are left untouched. Title is escaped; body is assembled from
        # already-escaped fragments.
        safe_title = html.escape(title, quote=True)
        repl = {"{title}": safe_title, "{body}": body}
        content = re.sub(r"\{title\}|\{body\}", lambda m: repl[m.group(0)], _PAGE_TEMPLATE)
        return HTMLResponse(content=content)

    # -- routes ----------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/done/")

    @app.get("/done/", response_class=HTMLResponse, summary="List completed decisions")
    def list_decisions() -> HTMLResponse:
        """Return an HTML page listing all completed decision files."""
        rows: list[str] = []
        for rec in sorted(_store.list_decisions(), key=lambda r: r.get("job_id", "")):
            job_id = rec.get("job_id", "")
            ticker = rec.get("ticker") or "—"
            trade_date = rec.get("trade_date") or "—"
            rating = rec.get("rating") or "—"
            price_target = rec.get("price_target")
            pt_str = f"${price_target:.2f}" if isinstance(price_target, (int, float)) else "—"
            e_job_id = html.escape(str(job_id), quote=True)
            e_ticker = html.escape(str(ticker), quote=True)
            e_trade_date = html.escape(str(trade_date), quote=True)
            e_rating = html.escape(str(rating), quote=True)
            rows.append(
                f"<tr>"
                f"<td><a href='/done/{e_job_id}'>{e_job_id}</a></td>"
                f"<td>{e_ticker}</td>"
                f"<td>{e_trade_date}</td>"
                f"<td>{e_rating}</td>"
                f"<td>{pt_str}</td>"
                f"</tr>"
            )

        table = (
            "<table>"
            "<thead><tr>"
            "<th>Job ID</th><th>Ticker</th><th>Trade Date</th>"
            "<th>Rating</th><th>Price Target</th>"
            "</tr></thead>"
            f"<tbody>{''.join(rows) or '<tr><td colspan=5>No decisions yet.</td></tr>'}</tbody>"
            "</table>"
        )
        return _html("Decisions", f"<h1>Completed Decisions</h1>{table}")

    @app.get("/done/{job_id}", response_class=HTMLResponse, summary="Decision detail")
    def decision_detail(job_id: str) -> HTMLResponse:
        """Return an HTML page with the full detail for one decision."""
        # Defense-in-depth: reject job_id values that contain path separators or
        # dot-sequences that could escape the done directory.
        if "/" in job_id or "\\" in job_id or ".." in job_id:
            raise HTTPException(status_code=400, detail="Invalid job_id")

        rec = _store.get_decision(job_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"No decision found for job_id={job_id!r}")

        ticker = rec.get("ticker") or "—"
        trade_date = rec.get("trade_date") or "—"
        rating = rec.get("rating") or "—"
        price_target = rec.get("price_target")
        pt_str = f"${price_target:.2f}" if isinstance(price_target, (int, float)) else "—"
        time_horizon = rec.get("time_horizon") or "—"
        summary = rec.get("executive_summary") or ""
        thesis = rec.get("investment_thesis") or ""

        e_job_id = html.escape(str(job_id), quote=True)
        e_ticker = html.escape(str(ticker), quote=True)
        e_trade_date = html.escape(str(trade_date), quote=True)
        e_rating = html.escape(str(rating), quote=True)
        e_time_horizon = html.escape(str(time_horizon), quote=True)
        e_summary = html.escape(str(summary), quote=True)
        e_thesis = html.escape(str(thesis), quote=True)

        summary_html = f"<h2>Executive Summary</h2><p>{e_summary}</p>" if summary else ""
        thesis_html = f"<h2>Investment Thesis</h2><p>{e_thesis}</p>" if thesis else ""

        body = (
            f"<h1>Decision: {e_job_id}</h1>"
            "<table>"
            f"<tr><th>Ticker</th><td>{e_ticker}</td></tr>"
            f"<tr><th>Trade Date</th><td>{e_trade_date}</td></tr>"
            f"<tr><th>Rating</th><td>{e_rating}</td></tr>"
            f"<tr><th>Price Target</th><td>{pt_str}</td></tr>"
            f"<tr><th>Time Horizon</th><td>{e_time_horizon}</td></tr>"
            "</table>"
            f"{summary_html}{thesis_html}"
            "<p><a href='/done/'>&larr; Back to decisions</a></p>"
        )
        return _html(f"Decision — {e_job_id}", body)

    @app.get("/outcomes/", response_class=HTMLResponse, summary="List outcomes")
    def list_outcomes() -> HTMLResponse:
        """Return an HTML page listing all recorded outcome files."""
        rows: list[str] = []
        for rec in sorted(_store.list_outcomes(), key=lambda r: r.get("job_id", "")):
            job_id = rec.get("job_id", "")
            raw_return = rec.get("raw_return")
            alpha_return = rec.get("alpha_return")
            holding_days = rec.get("holding_days")
            benchmark = rec.get("benchmark") or "—"
            resolved_at = rec.get("resolved_at") or "—"

            def _pct(v: Any) -> str:
                return f"{v * 100:.2f}%" if isinstance(v, (int, float)) else "—"

            e_job_id = html.escape(str(job_id), quote=True)
            e_benchmark = html.escape(str(benchmark), quote=True)
            e_resolved_at = html.escape(str(resolved_at), quote=True)
            rows.append(
                f"<tr>"
                f"<td>{e_job_id}</td>"
                f"<td>{_pct(raw_return)}</td>"
                f"<td>{_pct(alpha_return)}</td>"
                f"<td>{holding_days if holding_days is not None else '—'}</td>"
                f"<td>{e_benchmark}</td>"
                f"<td>{e_resolved_at}</td>"
                f"</tr>"
            )

        table = (
            "<table>"
            "<thead><tr>"
            "<th>Job ID</th><th>Raw Return</th><th>Alpha</th>"
            "<th>Holding Days</th><th>Benchmark</th><th>Resolved At</th>"
            "</tr></thead>"
            f"<tbody>{''.join(rows) or '<tr><td colspan=6>No outcomes yet.</td></tr>'}</tbody>"
            "</table>"
        )
        return _html("Outcomes", f"<h1>Outcomes</h1>{table}")

    @app.get("/queue/", response_class=HTMLResponse, summary="Queue status")
    def queue_status() -> HTMLResponse:
        """Return an HTML page with queue counts per directory."""
        counts = _store.queue_counts()
        rows = "".join(
            f"<tr><td>{name}</td><td>{count}</td></tr>"
            for name, count in counts.items()
        )
        table = (
            "<table>"
            "<thead><tr><th>Queue</th><th>Count</th></tr></thead>"
            f"<tbody>{rows}</tbody>"
            "</table>"
        )
        return _html("Queue Status", f"<h1>Queue Status</h1>{table}")

    return app


# ---------------------------------------------------------------------------
# Minimal HTML page template (no external resources, no JS)
# ---------------------------------------------------------------------------

_PAGE_TEMPLATE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title} — TradingAgents</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1rem; color: #1a1a1a; }}
    nav a {{ margin-right: 1rem; text-decoration: none; color: #0066cc; }}
    nav a:hover {{ text-decoration: underline; }}
    table {{ border-collapse: collapse; width: 100%; margin-top: 1rem; }}
    th, td {{ border: 1px solid #ccc; padding: 0.4rem 0.8rem; text-align: left; }}
    th {{ background: #f0f0f0; }}
    tr:nth-child(even) td {{ background: #fafafa; }}
    a {{ color: #0066cc; }}
  </style>
</head>
<body>
  <nav>
    <a href="/done/">Decisions</a>
    <a href="/outcomes/">Outcomes</a>
    <a href="/queue/">Queue</a>
  </nav>
  <hr>
  {body}
</body>
</html>
"""

# ---------------------------------------------------------------------------
# Module-level app instance for uvicorn / ASGI deployment
# ---------------------------------------------------------------------------
#
# Built lazily via module ``__getattr__`` so merely importing this module never
# opens the production SQLite DB (which would create ~/.tradingagents and take a
# connection just to import). uvicorn's ``app.ui.dashboard:app`` still resolves
# it on first access; tests that import the module incur no DB side effect.

_app = None


def __getattr__(name: str):
    global _app
    if name == "app":
        if _app is None:
            _app = create_app()
        return _app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
