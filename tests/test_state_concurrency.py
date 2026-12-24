"""
Tests for shared-state concurrency (2026-09-11 pass 2, objective 5):
BotState is mutated concurrently by the main loop thread and the Telegram
listener's background polling thread within one process. These tests prove
the @_synchronized locking added to state.py prevents corruption/crashes
under real concurrent access, and that unrelated mutations don't clobber
each other.

All state files are tmp_path-backed; no real threads talk to Telegram or
Alpaca - only BotState itself is exercised concurrently.
"""

import json
import threading
import time

import pytest

from alphalive.state import (
    CURRENT_SCHEMA_VERSION,
    INTENT_UNCERTAIN,
    BotState,
    StateSchemaError,
)


@pytest.fixture
def state(tmp_path):
    return BotState(state_file=str(tmp_path / "state.json"))


def _run_concurrently(funcs, timeout=10):
    threads = [threading.Thread(target=f) for f in funcs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=timeout)
        assert not t.is_alive(), "thread did not finish in time"


# ---------------------------------------------------------------------------
# Concurrent mutations cannot corrupt or overwrite each other
# ---------------------------------------------------------------------------


def test_one_strategys_intent_creation_does_not_erase_anothers(state):
    """Simulates the main loop (strategy A, a BUY intent) and the Telegram
    thread (strategy B position close, a CLOSE intent) mutating
    submission_intents concurrently - neither must clobber the other."""

    def _buy_a():
        for _ in range(20):
            state.create_submission_intent(
                ticker="AAPL",
                side="BUY",
                qty=5,
                order_type="market",
                strategy_name="s1",
            )

    def _close_b():
        for _ in range(20):
            state.create_submission_intent(
                ticker="MSFT",
                side="CLOSE",
                qty=0,
                order_type="market",
                strategy_name="s2",
            )

    _run_concurrently([_buy_a, _close_b])

    all_intents = state.list_all_intents()
    aapl_intents = [i for i in all_intents if i["ticker"] == "AAPL"]
    msft_intents = [i for i in all_intents if i["ticker"] == "MSFT"]
    assert len(aapl_intents) == 20
    assert len(msft_intents) == 20


def test_telegram_pause_does_not_erase_engine_or_ledger_state(state):
    """Toggling the Telegram pause flag concurrently with engine-state and
    position-ledger updates must not lose either kind of data - they live
    in different top-level keys of the same self.state dict."""
    state.save_engine_state("AAPL", {"in_position": True, "entry_price": 100.0})
    state.record_position_open("AAPL", 10, 100.0)

    def _pause_toggle():
        for i in range(25):
            state.set_telegram_pause(i % 2 == 0)

    def _engine_updates():
        for i in range(25):
            state.save_engine_state(
                "AAPL", {"in_position": True, "entry_price": 100.0 + i}
            )

    _run_concurrently([_pause_toggle, _engine_updates])

    assert state.get_engine_state("AAPL") is not None
    assert state.get_open_positions().get("AAPL") is not None


# ---------------------------------------------------------------------------
# Clean-first-startup / hosted-execution deliberateness (re-verification -
# already covered in test_state_durability.py; kept here as a smoke check
# specific to the concurrency-touched code paths)
# ---------------------------------------------------------------------------


def test_schema_migration_preserves_existing_risk_and_strategy_fields(tmp_path):
    """Migrating an older state file must not drop pre-existing
    strategy/risk-relevant fields (position_highs, entry_timestamps,
    open_positions, daily_pnl) while backfilling new ones."""
    path = tmp_path / "state.json"
    legacy = {
        "position_highs": {"AAPL": 155.0},
        "entry_timestamps": {"AAPL": "2026-01-01T09:30:00-05:00"},
        "open_positions": {"AAPL": {"qty": 10, "entry_price": 150.0, "opened_at": "x"}},
        "daily_pnl": 42.5,
        "version": "1.0",
    }
    with open(path, "w") as f:
        json.dump(legacy, f)

    state = BotState(state_file=str(path))
    assert state.state["position_highs"] == {"AAPL": 155.0}
    assert state.state["entry_timestamps"] == {"AAPL": "2026-01-01T09:30:00-05:00"}
    assert state.state["open_positions"]["AAPL"]["qty"] == 10
    assert state.state["daily_pnl"] == 42.5
    # New keys backfilled without disturbing the old ones.
    assert state.state["submission_intents"] == {}
    assert state.state["weekly_eval_keys"] == {}
    assert state.state["telegram_paused"] is False


def test_backup_from_a_newer_build_is_refused_like_the_file_itself(tmp_path):
    """It was ignored, and the bot started blank: no pause, no losses today."""
    path = tmp_path / "state.json"
    backup = {"schema_version": CURRENT_SCHEMA_VERSION + 1, "telegram_paused": True}
    (tmp_path / "state.json.bak").write_text(json.dumps(backup))
    with pytest.raises(StateSchemaError):
        BotState(str(path))
