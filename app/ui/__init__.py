"""Read-only FastAPI dashboard over the TradingAgents file store.

Serves minimal server-rendered HTML pages showing queue status, decisions,
and outcomes. No LLM calls, no store mutations.

Usage::

    uvicorn app.ui.dashboard:app --reload

Or with the optional ``ui`` extra installed::

    pip install "tradingagents[ui]"
    uvicorn app.ui.dashboard:app
"""
