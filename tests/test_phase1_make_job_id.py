"""Phase 1 — AC2: make_job_id 'screen' branch and existing kind preservation.

Tests confirm:
- make_job_id(kind='screen', batch_id='b') == 'b_screen'
- make_job_id(kind='screen') with no batch_id raises ValueError
- make_job_id(kind='single', ...) id unchanged
- make_job_id(kind='rebalance-apply', batch_id=...) id unchanged
- make_job_id(kind='single') without ticker or trade_date raises ValueError
- make_job_id(kind='rebalance-apply') without batch_id raises ValueError
"""

from __future__ import annotations

import pytest

from app.store import make_job_id

# ---------------------------------------------------------------------------
# AC2 — screen branch
# ---------------------------------------------------------------------------


def test_make_job_id_screen_with_batch_id_returns_batch_id_underscore_screen():
    assert make_job_id(kind="screen", batch_id="b") == "b_screen"


def test_make_job_id_screen_with_real_batch_id():
    assert make_job_id(kind="screen", batch_id="2026-06-18") == "2026-06-18_screen"


def test_make_job_id_screen_without_batch_id_raises_value_error():
    with pytest.raises(ValueError, match="batch_id"):
        make_job_id(kind="screen")


def test_make_job_id_screen_with_none_batch_id_raises_value_error():
    with pytest.raises(ValueError, match="batch_id"):
        make_job_id(kind="screen", batch_id=None)


def test_make_job_id_screen_with_empty_batch_id_raises_value_error():
    with pytest.raises(ValueError, match="batch_id"):
        make_job_id(kind="screen", batch_id="")


# ---------------------------------------------------------------------------
# AC2 — existing single kind unchanged
# ---------------------------------------------------------------------------


def test_make_job_id_single_returns_date_underscore_ticker():
    job_id = make_job_id(ticker="AAPL", trade_date="2026-06-18", kind="single")
    assert job_id == "2026-06-18_AAPL"


def test_make_job_id_single_default_kind():
    """kind defaults to 'single'."""
    job_id = make_job_id(ticker="MSFT", trade_date="2026-06-18")
    assert job_id == "2026-06-18_MSFT"


def test_make_job_id_single_without_ticker_raises_value_error():
    with pytest.raises(ValueError):
        make_job_id(trade_date="2026-06-18", kind="single")


def test_make_job_id_single_without_trade_date_raises_value_error():
    with pytest.raises(ValueError):
        make_job_id(ticker="AAPL", kind="single")


# ---------------------------------------------------------------------------
# AC2 — existing rebalance-apply kind unchanged
# ---------------------------------------------------------------------------


def test_make_job_id_rebalance_apply_returns_batch_id_underscore_apply():
    job_id = make_job_id(kind="rebalance-apply", batch_id="2026-06-18")
    assert job_id == "2026-06-18_apply"


def test_make_job_id_rebalance_apply_without_batch_id_raises_value_error():
    with pytest.raises(ValueError, match="batch_id"):
        make_job_id(kind="rebalance-apply")


def test_make_job_id_rebalance_apply_with_none_batch_id_raises_value_error():
    with pytest.raises(ValueError, match="batch_id"):
        make_job_id(kind="rebalance-apply", batch_id=None)


def test_make_job_id_rebalance_apply_with_empty_batch_id_raises_value_error():
    with pytest.raises(ValueError, match="batch_id"):
        make_job_id(kind="rebalance-apply", batch_id="")
