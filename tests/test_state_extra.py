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
from datetime import datetime, timedelta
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


def test_clear_entry_timestamp_missing_ticker_noop(temp_state_file):
    state = BotState(temp_state_file)
    # Should not raise even though AAPL was never recorded
    state.clear_entry_timestamp("AAPL")


def test_is_min_hold_met_no_record_allows_exit(temp_state_file):
    state = BotState(temp_state_file)
    assert state.is_min_hold_met("AAPL", min_hold_weeks=52) is True


def test_is_min_hold_met_recent_entry_blocks_exit(temp_state_file):
    state = BotState(temp_state_file)
    state.state["entry_timestamps"]["AAPL"] = datetime.now(ET).isoformat()

    assert state.is_min_hold_met("AAPL", min_hold_weeks=52) is False


def test_is_min_hold_met_old_entry_allows_exit(temp_state_file):
    state = BotState(temp_state_file)
    old_entry = datetime.now(ET) - timedelta(weeks=60)
    state.state["entry_timestamps"]["AAPL"] = old_entry.isoformat()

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


def test_check_dashboard_paused_reads_from_disk(temp_state_file):
    writer = BotState(temp_state_file)
    writer.set_dashboard_pause(True)

    # A second BotState instance re-reading the file should see the flag
    reader = BotState(temp_state_file)
    assert reader.check_dashboard_paused() is True


def test_dashboard_pause_survives_unrelated_bot_side_save(temp_state_file):
    """Regression test for audit bug 2.5: the bot's own next unrelated
    state.save() (e.g. triggered by a trailing-stop position_high update)
    used to silently overwrite the dashboard's paused=True back to False on
    disk, because save() wrote the bot's own stale in-memory copy of the
    whole state dict (which never refreshed dashboard_paused after the
    bot's own BotState was constructed). The pause flag now lives in its
    own dedicated file that only set_dashboard_pause() writes - an
    unrelated save() on the bot's own state dict must never touch it.
    """
    # The dashboard's own BotState instance pauses trading.
    dashboard_state = BotState(temp_state_file)
    dashboard_state.set_dashboard_pause(True)

    # The bot has a SEPARATE, already-constructed BotState instance (as it
    # would in the real process - loaded once at startup, long before this
    # pause happened) that knows nothing about the pause.
    bot_state = BotState(temp_state_file)
    assert bot_state.check_dashboard_paused() is True  # sanity: bot sees it too

    # Bot does something totally unrelated that triggers its own save() -
    # this must NOT clobber the pause.
    bot_state.set_position_high("AAPL", 155.0)

    # The dashboard's pause must have survived the bot's save().
    assert bot_state.check_dashboard_paused() is True
    assert dashboard_state.check_dashboard_paused() is True

    # And resuming still works normally afterward.
    dashboard_state.set_dashboard_pause(False)
    assert bot_state.check_dashboard_paused() is False


# ---------------------------------------------------------------------------
# mark_startup()
# ---------------------------------------------------------------------------


def test_mark_startup_sets_timestamp(temp_state_file):
    state = BotState(temp_state_file)
    state.mark_startup()

    assert state.state["last_startup"] is not None


# ---------------------------------------------------------------------------
# _load() / save() error handling
# ---------------------------------------------------------------------------


def test_load_generic_exception_returns_defaults(temp_state_file):
    with patch("builtins.open", side_effect=PermissionError("denied")):
        state = BotState(temp_state_file)

    assert state.state["daily_pnl"] == 0.0
    assert state.state["position_highs"] == {}


def test_save_failure_logged_not_raised(temp_state_file):
    state = BotState(temp_state_file)

    with patch("os.replace", side_effect=OSError("disk full")):
        # Should not raise even though the underlying rename fails
        state.set_position_high("AAPL", 150.0)

    assert state.state["position_highs"]["AAPL"] == 150.0


@pytest.mark.parametrize(
    "filled_at,now_at,expected",
    [
        ("2026-10-13T10:05:00-04:00", "2026-10-19T09:35:00-04:00", True),
        ("2026-10-19T10:05:00-04:00", "2026-10-26T09:35:00-04:00", True),
        ("2026-10-19T10:05:00-04:00", "2026-10-23T09:35:00-04:00", False),
    ],
)
def test_min_hold_uses_et_week_boundaries(
    temp_state_file, monkeypatch, filled_at, now_at, expected
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(now_at).astimezone(tz)

    monkeypatch.setattr("alphalive.state.datetime", Clock)
    state = BotState(temp_state_file)
    state.state["entry_timestamps"] = {"AAPL": filled_at}
    assert state.is_min_hold_met("AAPL", min_hold_weeks=1) is expected


@pytest.mark.parametrize("persistent", ["true", "false"])
def test_lost_state_file_is_restored_from_its_backup(tmp_path, monkeypatch, persistent):
    """A missing state file next to a valid backup is a lost file, not a first
    start: the operator's pause and the stop levels must survive."""
    monkeypatch.setenv("PERSISTENT_STORAGE", persistent)
    path = tmp_path / "state.json"
    state = BotState(str(path))
    state.record_position_open("AAPL", 100, 100.0)
    state.set_position_high("AAPL", 130.0)
    state.set_telegram_pause(True, "operator")
    state.close()
    path.unlink()

    restored = BotState(str(path))
    assert restored.get_telegram_pause()
    assert restored.get_position_high("AAPL") == 130.0
    assert restored.get_open_positions()["AAPL"]["qty"] == 100


def test_first_start_without_backup_uses_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("PERSISTENT_STORAGE", "true")
    assert BotState(str(tmp_path / "state.json")).get_open_positions() == {}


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
