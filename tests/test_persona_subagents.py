"""AC3: Assert each persona subagent .md embeds distinctive system-prompt text from its source .py.

For each of the 12 personas, we pick a short, distinctive phrase that appears
verbatim in both the source factory .py and the corresponding .claude/agents/*.md
file.  The test fails if the phrase is absent from the .md, which guards against
prompt drift over time.
"""

from __future__ import annotations

import pathlib

import pytest

# ---------------------------------------------------------------------------
# Repo root resolved relative to this file so the suite works from any cwd.
# ---------------------------------------------------------------------------
REPO_ROOT = pathlib.Path(__file__).parent.parent
AGENTS_DIR = REPO_ROOT / ".claude" / "agents"

# ---------------------------------------------------------------------------
# Each entry: (agent_file_stem, distinctive_phrase_from_source_py)
# The phrase must appear verbatim in the .md file AND is drawn from the
# corresponding factory .py so the test validates fidelity to the source.
# ---------------------------------------------------------------------------
PERSONA_CHECKS: list[tuple[str, str]] = [
    # market-analyst <- agents/analysts/market_analyst.py
    (
        "market-analyst",
        "select the **most relevant indicators** for a given market condition",
    ),
    # sentiment-analyst <- agents/analysts/sentiment_analyst.py
    (
        "sentiment-analyst",
        "Read the StockTwits Bullish/Bearish ratio as a leading retail-sentiment signal",
    ),
    # news-analyst <- agents/analysts/news_analyst.py
    (
        "news-analyst",
        "get_macro_indicators(indicator, curr_date, look_back_days) to ground macro commentary in actual data from FRED",
    ),
    # fundamentals-analyst <- agents/analysts/fundamentals_analyst.py
    (
        "fundamentals-analyst",
        "gain a full view of the company's fundamental information to inform traders",
    ),
    # bull-researcher <- agents/researchers/bull_researcher.py
    (
        "bull-researcher",
        "build a strong, evidence-based case emphasizing growth potential",
    ),
    # bear-researcher <- agents/researchers/bear_researcher.py
    (
        "bear-researcher",
        "present a well-reasoned argument emphasizing risks, challenges, and negative indicators",
    ),
    # research-manager <- agents/managers/research_manager.py
    (
        "research-manager",
        "critically evaluate this round of debate and deliver a clear, actionable investment plan",
    ),
    # trader <- agents/trader/trader.py
    (
        "trader",
        "provide a specific recommendation to buy, sell, or hold",
    ),
    # aggressive-analyst <- agents/risk_mgmt/aggressive_debator.py
    (
        "aggressive-analyst",
        "actively champion high-reward, high-risk opportunities",
    ),
    # conservative-analyst <- agents/risk_mgmt/conservative_debator.py
    (
        "conservative-analyst",
        "protect assets, minimize volatility, and ensure steady, reliable growth",
    ),
    # neutral-analyst <- agents/risk_mgmt/neutral_debator.py
    (
        "neutral-analyst",
        "provide a balanced perspective, weighing both the potential benefits and risks",
    ),
    # portfolio-manager <- agents/managers/portfolio_manager.py
    (
        "portfolio-manager",
        "synthesize the risk analysts' debate and deliver the final trading decision",
    ),
]


@pytest.mark.parametrize("agent_stem,phrase", PERSONA_CHECKS, ids=[p[0] for p in PERSONA_CHECKS])
def test_persona_embeds_source_prompt(agent_stem: str, phrase: str) -> None:
    """Each .claude/agents/<stem>.md must contain the distinctive phrase from its source .py."""
    agent_file = AGENTS_DIR / f"{agent_stem}.md"
    assert agent_file.exists(), (
        f"Persona file missing: {agent_file}. "
        "Run the T4 task to generate .claude/agents/*.md files."
    )
    content = agent_file.read_text(encoding="utf-8")
    assert phrase in content, (
        f"Distinctive phrase not found in {agent_file.name}.\n"
        f"Expected phrase: {phrase!r}\n"
        "The persona prompt may have drifted from its source factory .py — "
        f"re-check tradingagents/agents/... and update {agent_file.name}."
    )
