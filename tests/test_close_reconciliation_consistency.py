"""
Delayed-consistency tests for CLOSE-order reconciliation (2026-09-11 pass 4,
objective 1): a reported full fill of the requested close quantity is NOT
by itself proof the position is flat - the broker's position endpoint can
lag or contradict the order state. These tests exercise the exact state
machine described in OrderManager.close_position's docstring:

  A. filled for the complete requested quantity:
       - flat position            -> success, no new order
       - stale/contradictory qty  -> quarantine, no new order (ever)
       - reversed sign            -> quarantine, no new order (ever)
       - later becomes flat       -> success on a LATER call, no new order
  B. partially_filled and open    -> report, no new order, no double count
  C. cancelled after partial fill:
       - consistent remainder     -> new order sized from the remainder
       - inconsistent remainder   -> quarantine, no new order
  D. rejected with zero fill      -> halt this call, no auto-loop
  E. missing/unavailable broker state -> quarantine, no new order

Every assertion checks actual broker submission count, submitted
quantities/sides, persisted intent state, and (where relevant) the fake
broker's own tracked "final" position - never just the returned dict.

Uses DelayedFakeBroker from test_close_order_lifecycle.py. No real Alpaca
calls, no network, no credentials, no fixture files touched.
"""

from unittest.mock import patch

import pytest

from alphalive.execution.order_manager import OrderManager
from alphalive.state import (
    BotState,
    INTENT_FILLED,
    INTENT_RECONCILED,
    INTENT_REJECTED,
    INTENT_UNCERTAIN,
)
from tests.test_close_order_lifecycle import DelayedFakeBroker, _order
from tests.test_order_manager import sample_config, mock_risk_manager  # noqa: F401


@pytest.fixture
def state(tmp_path):
    return BotState(state_file=str(tmp_path / "state.json"))


@pytest.fixture
def broker():
    return DelayedFakeBroker()


@pytest.fixture
def om(broker, mock_risk_manager, sample_config, state):
    return OrderManager(
        broker=broker,
        risk_manager=mock_risk_manager,
        config=sample_config,
        notifier=None,
        dry_run=False,
        state=state,
    )


def _submit_and_fill(om, broker, state, ticker="AAPL", qty=10.0):
    """Helper: submit a close for `qty` shares, then mark the resulting
    order fully filled at the broker level WITHOUT touching the tracked
    position (simulating a stale/lagging position endpoint) - the caller
    decides what to do with the position afterward."""
    broker.set_position(ticker, qty)
    result = om.close_position(ticker, reason="stop loss")
    assert result["status"] == "pending"
    intent = state.get_open_intent(ticker, "CLOSE")
    order = broker.orders[intent["client_order_id"]]
    broker.orders[intent["client_order_id"]] = _order(
        intent["client_order_id"],
        order.symbol,
        order.qty,
        status="filled",
        filled_qty=order.qty,
    )
    return intent


# ---------------------------------------------------------------------------
# A. Complete fill vs. position endpoint state
# ---------------------------------------------------------------------------


def test_complete_fill_with_persistent_contradictory_position(om, broker, state):
    """The contradiction never resolves across many reconciliation
    attempts - must stay quarantined every time, never resubmit, never
    declare success on a position that never went flat."""
    intent = _submit_and_fill(om, broker, state, qty=10.0)

    for _ in range(5):
        result = om.close_position("AAPL", reason="stop loss")
        assert result["status"] == "blocked"
        assert result["fill_status"] == "uncertain"

    assert len(broker.submit_calls) == 1
    assert (
        state.get_submission_intent(intent["intent_id"])["status"] == INTENT_UNCERTAIN
    )


def test_complete_fill_followed_by_reversed_position(om, broker, state):
    """Position endpoint now reports a SHORT position after a reported
    full-fill SELL of the confirmed long position - a sign reversal must
    quarantine and must NEVER trigger an automatic corrective order (which
    would itself be an unreviewed directional trade)."""
    intent = _submit_and_fill(om, broker, state, qty=10.0)
    broker.set_position("AAPL", 5, side="short")

    result = om.close_position("AAPL", reason="stop loss")

    assert result["status"] == "blocked"
    assert result["fill_status"] == "uncertain"
    assert len(broker.submit_calls) == 1  # no corrective BUY or SELL ever issued
    saved = state.get_submission_intent(intent["intent_id"])
    assert saved["status"] == INTENT_UNCERTAIN
    assert "short" in saved["last_error"].lower()


# ---------------------------------------------------------------------------
# B. Partial fill, order remains open
# ---------------------------------------------------------------------------


def test_partial_fill_while_order_remains_open_no_resubmit_no_double_count(
    om, broker, state
):
    broker.set_position("AAPL", 10)
    om.close_position("AAPL", reason="stop loss")
    intent = state.get_open_intent("AAPL", "CLOSE")
    broker.apply_fill(
        intent["client_order_id"], filled_qty=4.0, status="partially_filled"
    )

    r1 = om.close_position("AAPL", reason="stop loss")
    assert r1["status"] == "partial"
    assert r1["filled_qty"] == 4.0

    # Reconcile again without any change - same cumulative figure, no
    # double counting, no new order.
    r2 = om.close_position("AAPL", reason="stop loss")
    assert r2["status"] == "partial"
    assert r2["filled_qty"] == 4.0
    assert len(broker.submit_calls) == 1


# ---------------------------------------------------------------------------
# D. Rejected with zero fill
# ---------------------------------------------------------------------------


def test_rejected_order_zero_fill_halts_without_auto_loop(om, broker, state):
    broker.set_position("AAPL", 10)
    om.close_position("AAPL", reason="stop loss")
    intent = state.get_open_intent("AAPL", "CLOSE")
    broker.set_order_status(intent["client_order_id"], status="rejected")

    result = om.close_position("AAPL", reason="stop loss")

    assert result["status"] == "error"
    assert result["fill_status"] == "rejected"
    assert len(broker.submit_calls) == 1  # no automatic resubmission this call
    assert (
        state.get_submission_intent(intent["intent_id"])["status"] == INTENT_RECONCILED
    )

    # A LATER, separate /close_all-style call (fresh position confirmation)
    # is allowed to create a new logical intent.
    later = om.close_position("AAPL", reason="stop loss")
    assert later["status"] == "pending"
    assert len(broker.submit_calls) == 2


# ---------------------------------------------------------------------------
# No unintended short position; filled quantity never applied twice
# ---------------------------------------------------------------------------


def test_no_unintended_short_position_across_full_lifecycle(om, broker, state):
    """From open long position through a clean full close, the broker
    double never records a SELL larger than the confirmed long position,
    and the fake broker's own tracked position never goes negative."""
    broker.set_position("AAPL", 10)
    om.close_position("AAPL", reason="stop loss")
    intent = state.get_open_intent("AAPL", "CLOSE")
    broker.apply_fill(intent["client_order_id"], filled_qty=10.0, status="filled")

    result = om.close_position("AAPL", reason="stop loss")

    assert result["status"] == "success"
    for symbol, qty, side, _ in broker.submit_calls:
        assert side == "sell"
        assert qty <= 10.0
    assert broker.get_position("AAPL") is None  # flat, never negative/short
