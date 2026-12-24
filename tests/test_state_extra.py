"""
Extended BotState coverage: minimum-hold entry-timestamp tracking,
dashboard pause flag, startup marking, and load/save error handling.
tests/test_state.py already covers morning-check/EOD/position-high
tracking and trailing-stop startup enforcement - this fills in the
entry-timestamp and dashboard-pause methods it doesn't reach.
"""

import json
import os
import tempfile
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from alphalive.state import BotState, StateCorruptionError

ET = ZoneInfo("America/New_York")


@pytest.fixture
def temp_state_file():
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        temp_path = f.name
    yield temp_path
    for path in (temp_path, f"{temp_path}.pause.json"):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------
# Entry timestamp / minimum hold enforcement
# ---------------------------------------------------------------------------


def test_record_and_clear_entry_timestamp(temp_state_file):
    state = BotState(temp_state_file)
    state.record_entry("AAPL")

    assert "AAPL" in state.state["entry_timestamps"]

    state.clear_entry_timestamp("AAPL")
    assert "AAPL" not in state.state["entry_timestamps"]


def test_is_min_hold_met_no_record_allows_exit(temp_state_file):
    state = BotState(temp_state_file)
    assert state.is_min_hold_met("AAPL", min_hold_weeks=52) is True


def test_is_min_hold_met_corrupt_timestamp_fails_safe(temp_state_file):
    state = BotState(temp_state_file)
    state.state["entry_timestamps"]["AAPL"] = "not-a-timestamp"

    assert state.is_min_hold_met("AAPL", min_hold_weeks=52) is True


# ---------------------------------------------------------------------------
# Dashboard pause flag
# ---------------------------------------------------------------------------


def test_dashboard_pause_set_and_read(temp_state_file):
    state = BotState(temp_state_file)
    assert state.is_dashboard_paused() is False

    state.set_dashboard_pause(True)
    assert state.is_dashboard_paused() is True


# ---------------------------------------------------------------------------
# _load() / save() error handling
# ---------------------------------------------------------------------------


def test_load_generic_exception_returns_defaults(temp_state_file):
    with patch("builtins.open", side_effect=PermissionError("denied")):
        state = BotState(temp_state_file)

    assert state.state["daily_pnl"] == 0.0
    assert state.state["position_highs"] == {}


@pytest.mark.parametrize("version", [None, "4", [], True])
@pytest.mark.parametrize("damaged", ["main", "both"])
def test_state_with_an_unusable_version_counts_as_damaged(
    tmp_path, monkeypatch, version, damaged
):
    """It ended the start with a TypeError instead of the usual recovery."""
    path = tmp_path / "state.json"
    good = BotState(str(path))
    good.record_position_open("AAPL", 1, 100.0)
    good.close()
    data = json.loads(path.read_text())
    bad = json.dumps({**data, "schema_version": version})
    path.write_text(bad)
    backup = tmp_path / "state.json.bak"
    backup.write_text(bad if damaged == "both" else json.dumps(data))

    monkeypatch.setenv("PERSISTENT_STORAGE", "true")
    if damaged == "both":
        with pytest.raises(StateCorruptionError):
            BotState(str(path))
    else:
        assert "AAPL" in BotState(str(path)).get_open_positions()
