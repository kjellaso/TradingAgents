"""Pure-Python, no-LLM re-analysis triggers.

This module decides *when* a ticker warrants a fresh analysis and enqueues a job
through the shared :class:`~app.store.Store` (via :mod:`app.scheduler`). It is
part of the app half of TradingAgents and, like the scheduler, imports **zero**
LLM clients — keeping it on the free/no-API-key side of the system.

Three rules, each with a configurable threshold:

- **stale** — no decision in ``done/`` for the ticker within ``max_age_days``.
- **price move** — ``|pct change since last decision| > move_pct``. Prices come
  from an injectable ``price_fetcher`` callable so the rule is fully offline-
  mockable; the default lazily wraps the existing yfinance dataflow.
- **news** (optional) — number of fresh news items since the last decision
  exceeds ``news_count``. Supplied via an injectable ``news_counter`` hook;
  disabled (never fires) when no counter is given.

Each rule that fires produces a :class:`TriggerHit` carrying a ``reason``. When
multiple rules fire for one ticker, exactly one job is enqueued (the store's
``job_id`` = ``<date>_<ticker>`` is idempotent) with a combined ``reason``, so a
ticker is never double-queued in a single evaluation.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from app.scheduler import enqueue_ticker
from app.store import Store

__all__ = [
    "TriggerConfig",
    "TriggerHit",
    "evaluate_ticker",
    "run_triggers",
    "default_price_fetcher",
    "PriceFetcher",
    "NewsCounter",
]

_DATE_FMT = "%Y-%m-%d"

# A price fetcher takes (ticker, as_of_date) and returns the close price, or
# None if unavailable. A news counter takes (ticker, since_date) -> item count.
PriceFetcher = Callable[[str, str], "float | None"]
NewsCounter = Callable[[str, str], int]


@dataclass(frozen=True)
class TriggerConfig:
    """Thresholds controlling when each rule fires.

    Set ``move_pct`` / ``news_count`` to ``None`` to disable that rule.
    """

    max_age_days: int = 7
    move_pct: float | None = 10.0
    news_count: int | None = None


@dataclass
class TriggerHit:
    """The outcome of evaluating one ticker.

    ``fired`` is True when at least one rule matched; ``reasons`` lists each
    rule's human-readable cause; ``reason`` is the combined string written to
    the enqueued job; ``job_id`` is set once enqueued.
    """

    ticker: str
    fired: bool = False
    reasons: list[str] = field(default_factory=list)
    job_id: str | None = None

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)


def _today() -> date:
    return datetime.now(timezone.utc).date()


def default_price_fetcher(ticker: str, as_of: str) -> float | None:
    """Return the most recent close for ``ticker`` on/before ``as_of``.

    Lazily wraps the existing yfinance dataflow so merely importing this module
    pulls in no heavy (or LLM) dependencies. Returns ``None`` on any data error
    rather than raising, so a fetch failure degrades to "price rule can't fire"
    instead of crashing the trigger sweep.
    """
    try:
        from tradingagents.dataflows.stockstats_utils import load_ohlcv

        frame = load_ohlcv(ticker, as_of)
        if frame is None or len(frame) == 0 or "Close" not in frame.columns:
            return None
        return float(frame["Close"].iloc[-1])
    except Exception:
        return None


def _latest_decision(store: Store, ticker: str) -> tuple[date | None, dict[str, Any] | None]:
    """Return (trade_date, decision_record) for the newest done decision, or (None, None)."""
    record = store.latest_decision(ticker)
    if record is None:
        return None, None
    d = record.get("trade_date")
    parsed: date | None = None
    if isinstance(d, str):
        try:
            parsed = datetime.strptime(d, _DATE_FMT).date()
        except ValueError:
            parsed = None
    return parsed, record


def _decision_price(record: dict[str, Any] | None) -> float | None:
    """Best-effort extraction of a reference price from a decision record."""
    if not record:
        return None
    raw = record.get("raw") if isinstance(record.get("raw"), dict) else {}
    for source in (record, raw):
        for key in ("price", "reference_price", "close", "last_price"):
            value = source.get(key)
            if isinstance(value, (int, float)):
                return float(value)
    return None


def evaluate_ticker(
    ticker: str,
    store: Store,
    config: TriggerConfig | None = None,
    *,
    now: date | None = None,
    price_fetcher: PriceFetcher | None = None,
    news_counter: NewsCounter | None = None,
) -> TriggerHit:
    """Evaluate every rule for one ticker and return a :class:`TriggerHit`.

    This is pure decision logic — it does **not** enqueue. ``store`` is read
    through the :class:`~app.store.Store` interface so any backend works.
    """
    ticker = ticker.strip().upper()
    config = config or TriggerConfig()
    today = now or _today()
    hit = TriggerHit(ticker=ticker)

    last_date, last_record = _latest_decision(store, ticker)

    # Rule 1: stale (also covers "never analysed").
    if last_date is None:
        hit.reasons.append("stale: no prior decision")
    elif (today - last_date).days >= config.max_age_days:
        age = (today - last_date).days
        hit.reasons.append(f"stale: last decision {age}d ago (>= {config.max_age_days}d)")

    # Rule 2: price move since last decision (needs a prior price + a fetcher).
    if config.move_pct is not None and last_date is not None:
        fetcher = price_fetcher or default_price_fetcher
        prior_price = _decision_price(last_record)
        current_price = fetcher(ticker, today.strftime(_DATE_FMT))
        if prior_price and current_price and prior_price != 0:
            pct = (current_price - prior_price) / prior_price * 100.0
            if abs(pct) > config.move_pct:
                hit.reasons.append(
                    f"price move: {pct:+.1f}% since last decision (> {config.move_pct}%)"
                )

    # Rule 3: new news since last decision (optional hook).
    if config.news_count is not None and news_counter is not None and last_date is not None:
        count = news_counter(ticker, last_date.strftime(_DATE_FMT))
        if count > config.news_count:
            hit.reasons.append(f"news: {count} items since last decision (> {config.news_count})")

    hit.fired = bool(hit.reasons)
    return hit


def run_triggers(
    tickers: list[str],
    store: Store,
    config: TriggerConfig | None = None,
    *,
    now: date | None = None,
    price_fetcher: PriceFetcher | None = None,
    news_counter: NewsCounter | None = None,
    priority: int = 0,
) -> list[TriggerHit]:
    """Evaluate ``tickers`` and enqueue exactly one job per fired ticker.

    Returns the :class:`TriggerHit` for every ticker (fired or not); fired hits
    carry the enqueued ``job_id``. A ticker that already has an open job today is
    skipped to avoid re-queueing, and the deterministic ``job_id`` makes the
    enqueue itself idempotent besides.
    """
    today = now or _today()
    results: list[TriggerHit] = []
    for ticker in tickers:
        hit = evaluate_ticker(
            ticker,
            store,
            config,
            now=today,
            price_fetcher=price_fetcher,
            news_counter=news_counter,
        )
        if hit.fired:
            if store.has_open_job(hit.ticker, today.strftime(_DATE_FMT)):
                # Already queued today; record the hit but don't double-enqueue.
                results.append(hit)
                continue
            hit.job_id = enqueue_ticker(
                hit.ticker,
                today.strftime(_DATE_FMT),
                priority=priority,
                reason=hit.reason,
                store=store,
            )
        results.append(hit)
    return results
