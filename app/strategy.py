"""Trading strategy selection — the bias that steers the agent debate.

A strategy is a small, named directive threaded from the UI/API → the rebalance
batch → the per-ticker agent debate (injected into the analyst/research prompts
by the ``trade-orchestrate`` skill). It does NOT change the data cadence (the
engine is daily); it changes what the agents optimise for.

Kept pure and dependency-free so every layer (no-LLM API, scheduler, backtest
harness, and the LLM orchestration) can import it.
"""

from __future__ import annotations

__all__ = [
    "STRATEGIES",
    "DEFAULT_STRATEGY",
    "normalize_strategy",
    "strategy_brief",
]

#: The selectable strategies. Order is display order.
STRATEGIES: tuple[str, ...] = ("value", "signal", "fast")
DEFAULT_STRATEGY = "value"

# One-paragraph directive injected into the agent debate per strategy. Phrased as
# an instruction to the analysts/researchers; the deterministic rebalance math is
# unchanged — only the agents' ratings shift.
_BRIEFS: dict[str, str] = {
    "value": (
        "STRATEGY: VALUE / LONG UNDERPRICED. Favour fundamentally cheap companies "
        "for multi-week holds — low valuation vs intrinsic worth, healthy balance "
        "sheet, durable margins, a margin of safety. Discount short-term momentum, "
        "hype, and crowded trades. Rate Buy/Overweight only when the business looks "
        "underpriced on fundamentals; rate Sell/Underweight when richly valued."
    ),
    "signal": (
        "STRATEGY: SIGNAL / TREND-FOLLOWING. Trade on confirmed technical and "
        "sentiment signals — trend direction, momentum (MACD/RSI), volume "
        "confirmation, and shifts in news/social sentiment. Shorter horizon than "
        "value. Rate Buy/Overweight when signals align bullish with volume; "
        "Sell/Underweight when momentum breaks or sentiment turns."
    ),
    "fast": (
        "STRATEGY: FAST / LIQUIDITY-BIASED. Prefer the most liquid, high daily-volume "
        "names so positions can be entered and exited cheaply. NOTE: the engine runs "
        "on DAILY data — this is a liquidity/turnover bias for quick rotation, NOT "
        "intraday scalping. Favour large, heavily-traded names with clear short-term "
        "direction; avoid thin/illiquid tickers regardless of thesis."
    ),
}


def normalize_strategy(strategy: str | None) -> str:
    """Return a valid strategy, defaulting unknown/empty input to ``value``."""
    if not strategy:
        return DEFAULT_STRATEGY
    s = str(strategy).strip().lower()
    return s if s in STRATEGIES else DEFAULT_STRATEGY


def strategy_brief(strategy: str | None) -> str:
    """Return the prompt directive for ``strategy`` (normalised first)."""
    return _BRIEFS[normalize_strategy(strategy)]
