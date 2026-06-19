"""Agent factory exports, loaded lazily.

Each ``create_*`` factory pulls in LangChain/LangGraph and a provider client, so
eagerly importing them here would drag the whole LLM stack into *any* module that
merely needs a leaf like :mod:`tradingagents.agents.schemas` (e.g. the no-LLM
``app.rebalance`` / ``app.ledger`` / ``app.rebalance_apply`` path, whose ToS-clean
cost model depends on never importing an LLM client — plan R1/AC7).

PEP 562 ``__getattr__`` keeps the public surface identical
(``from tradingagents.agents import create_trader`` still works) while deferring
the heavy import until the name is actually accessed. ``from .schemas import ...``
now touches this ``__init__`` without loading any analyst module.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

# Public name -> submodule that defines it. Resolved lazily on first access.
_LAZY_EXPORTS = {
    "create_fundamentals_analyst": ".analysts.fundamentals_analyst",
    "create_market_analyst": ".analysts.market_analyst",
    "create_news_analyst": ".analysts.news_analyst",
    "create_sentiment_analyst": ".analysts.sentiment_analyst",
    "create_social_media_analyst": ".analysts.sentiment_analyst",  # deprecated alias
    "create_portfolio_manager": ".managers.portfolio_manager",
    "create_research_manager": ".managers.research_manager",
    "create_bear_researcher": ".researchers.bear_researcher",
    "create_bull_researcher": ".researchers.bull_researcher",
    "create_aggressive_debator": ".risk_mgmt.aggressive_debator",
    "create_conservative_debator": ".risk_mgmt.conservative_debator",
    "create_neutral_debator": ".risk_mgmt.neutral_debator",
    "create_trader": ".trader.trader",
    "create_msg_delete": ".utils.agent_utils",
    "AgentState": ".utils.agent_states",
    "InvestDebateState": ".utils.agent_states",
    "RiskDebateState": ".utils.agent_states",
}

__all__ = [
    "AgentState",
    "create_msg_delete",
    "InvestDebateState",
    "RiskDebateState",
    "create_bear_researcher",
    "create_bull_researcher",
    "create_research_manager",
    "create_fundamentals_analyst",
    "create_market_analyst",
    "create_neutral_debator",
    "create_news_analyst",
    "create_aggressive_debator",
    "create_portfolio_manager",
    "create_conservative_debator",
    "create_sentiment_analyst",
    "create_social_media_analyst",  # deprecated; will be removed in a future version
    "create_trader",
]


def __getattr__(name: str):
    """Lazily import and return one of the agent factories (PEP 562)."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_path, __name__)
    return getattr(module, name)


def __dir__() -> list[str]:
    return sorted(__all__)


if TYPE_CHECKING:  # keep static analysers / IDEs aware of the lazy names
    from .analysts.fundamentals_analyst import create_fundamentals_analyst
    from .analysts.market_analyst import create_market_analyst
    from .analysts.news_analyst import create_news_analyst
    from .analysts.sentiment_analyst import (
        create_sentiment_analyst,
        create_social_media_analyst,
    )
    from .managers.portfolio_manager import create_portfolio_manager
    from .managers.research_manager import create_research_manager
    from .researchers.bear_researcher import create_bear_researcher
    from .researchers.bull_researcher import create_bull_researcher
    from .risk_mgmt.aggressive_debator import create_aggressive_debator
    from .risk_mgmt.conservative_debator import create_conservative_debator
    from .risk_mgmt.neutral_debator import create_neutral_debator
    from .trader.trader import create_trader
    from .utils.agent_states import AgentState, InvestDebateState, RiskDebateState
    from .utils.agent_utils import create_msg_delete
