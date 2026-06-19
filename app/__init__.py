"""Pure-Python (no-LLM) application half of TradingAgents.

This package owns everything that does *not* require an LLM: the shared job
store, scheduler, outcome tracker, re-analysis triggers, and dashboard. It
communicates with the Claude Code analysis loop only through the shared
:class:`~app.store.Store`.
"""
