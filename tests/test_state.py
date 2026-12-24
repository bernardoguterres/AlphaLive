"""
Test State Persistence

Tests for alphalive/state.py - state persistence across Railway restarts.
"""

import os
import json
import stat
import tempfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from unittest.mock import Mock, patch

from alphalive.state import BotState, check_trailing_stop_requirements


@pytest.fixture
def temp_state_file():
    """Create a temporary state file."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        temp_path = f.name

    yield temp_path

    # Cleanup
    try:
        os.unlink(temp_path)
    except FileNotFoundError:
        pass


def test_state_survives_restart(temp_state_file):
    """Test that state survives restart (load from same file)."""
    # Create BotState and set values
    state1 = BotState(state_file=temp_state_file)
    state1.mark_morning_check_done("2024-03-11")
    state1.set_position_high("AAPL", 155.0)

    # Create NEW BotState from same file (simulates restart)
    state2 = BotState(state_file=temp_state_file)

    # Verify values were loaded
    assert state2.already_ran_morning_check("2024-03-11")
    assert state2.get_position_high("AAPL") == 155.0


def test_morning_check_not_duplicated(temp_state_file):
    """Test that morning check is not duplicated after restart."""
    # Mark morning check done for today
    state1 = BotState(state_file=temp_state_file)
    today = "2024-03-11"
    state1.mark_morning_check_done(today)

    # Create new BotState (simulates restart)
    state2 = BotState(state_file=temp_state_file)

    # Verify already_ran_morning_check returns True
    assert state2.already_ran_morning_check(today) is True

    # Different day should return False
    assert state2.already_ran_morning_check("2024-03-12") is False


def test_eod_not_duplicated(temp_state_file):
    """Test that EOD summary is not duplicated after restart."""
    # Mark EOD sent for today
    state1 = BotState(state_file=temp_state_file)
    today = "2024-03-11"
    state1.mark_eod_sent(today)

    # Create new BotState (simulates restart)
    state2 = BotState(state_file=temp_state_file)

    # Verify already_sent_eod returns True
    assert state2.already_sent_eod(today) is True

    # Different day should return False
    assert state2.already_sent_eod("2024-03-12") is False


def test_position_high_persists(temp_state_file):
    """Test that position high persists across restart."""
    # Set position high for AAPL
    state1 = BotState(state_file=temp_state_file)
    state1.set_position_high("AAPL", 155.0)

    # Create new BotState (simulates restart)
    state2 = BotState(state_file=temp_state_file)

    # Verify position high loaded
    assert state2.get_position_high("AAPL") == 155.0


def test_position_high_cleared(temp_state_file):
    """Test that position high can be cleared."""
    # Set position high
    state1 = BotState(state_file=temp_state_file)
    state1.set_position_high("AAPL", 155.0)

    # Clear it
    state1.clear_position_high("AAPL")

    # Create new BotState (simulates restart)
    state2 = BotState(state_file=temp_state_file)

    # Verify position high is None
    assert state2.get_position_high("AAPL") is None


def test_corrupted_state_file_returns_defaults(temp_state_file):
    """Test that corrupted state file returns defaults (no crash)."""
    # Write invalid JSON to state file
    with open(temp_state_file, "w") as f:
        f.write("not valid json {[")

    # Create BotState (should not crash)
    state = BotState(state_file=temp_state_file)

    # Verify defaults loaded
    assert state.state["last_morning_check_date"] is None
    assert state.state["last_eod_summary_date"] is None
    assert state.state["daily_pnl"] == 0.0
    assert state.state["trades_today"] == []
    assert state.state["position_highs"] == {}


def test_state_defaults_on_fresh_start(temp_state_file):
    """Test that fresh start (no state file) returns clean defaults."""
    # Make sure file doesn't exist
    try:
        os.unlink(temp_state_file)
    except FileNotFoundError:
        pass

    # Create BotState
    state = BotState(state_file=temp_state_file)

    # Verify defaults
    assert state.state["last_morning_check_date"] is None
    assert state.state["last_eod_summary_date"] is None
    assert state.state["daily_pnl"] == 0.0
    assert state.state["trades_today"] == []
    assert state.state["position_highs"] == {}
    assert state.state["version"] == "1.0"


def test_position_high_only_increases(temp_state_file):
    """Test that position high only increases (never decreases)."""
    state = BotState(state_file=temp_state_file)

    # Set initial high
    state.set_position_high("AAPL", 155.0)
    assert state.get_position_high("AAPL") == 155.0

    # Try to set lower value (should not update)
    state.set_position_high("AAPL", 150.0)
    assert state.get_position_high("AAPL") == 155.0

    # Set higher value (should update)
    state.set_position_high("AAPL", 160.0)
    assert state.get_position_high("AAPL") == 160.0


def test_multiple_position_highs(temp_state_file):
    """Test tracking multiple position highs simultaneously."""
    state = BotState(state_file=temp_state_file)

    # Set highs for multiple tickers
    state.set_position_high("AAPL", 155.0)
    state.set_position_high("TSLA", 200.0)
    state.set_position_high("MSFT", 350.0)

    # Create new state (simulates restart)
    state2 = BotState(state_file=temp_state_file)

    # Verify all persist
    assert state2.get_position_high("AAPL") == 155.0
    assert state2.get_position_high("TSLA") == 200.0
    assert state2.get_position_high("MSFT") == 350.0

    # Clear one
    state2.clear_position_high("TSLA")

    # Verify others still exist
    assert state2.get_position_high("AAPL") == 155.0
    assert state2.get_position_high("TSLA") is None
    assert state2.get_position_high("MSFT") == 350.0


def test_reset_daily(temp_state_file):
    """Test daily reset clears counters."""
    state = BotState(state_file=temp_state_file)

    # Set some state
    state.mark_morning_check_done("2024-03-11")
    state.mark_eod_sent("2024-03-11")
    state.state["daily_pnl"] = 450.0
    state.state["trades_today"] = [{"ticker": "AAPL", "pnl": 450.0}]
    state.save()

    # Reset for new day
    state.reset_daily("2024-03-12")

    # Verify counters reset
    assert state.state["daily_pnl"] == 0.0
    assert state.state["trades_today"] == []
    assert state.state["last_morning_check_date"] is None
    assert state.state["last_eod_summary_date"] is None

    # Position highs should NOT be reset (persist across days)
    state.set_position_high("AAPL", 155.0)
    state.reset_daily("2024-03-13")
    assert state.get_position_high("AAPL") == 155.0


def test_trailing_stop_enforcement_blocks_startup(sample_strategy_dict):
    """Test that trailing stops without persistent storage blocks startup."""
    from alphalive.strategy_schema import StrategySchema

    # Enable trailing stops
    sample_strategy_dict["risk"]["trailing_stop_enabled"] = True
    config = StrategySchema(**sample_strategy_dict)

    # Mock notifier
    notifier = Mock()

    # Set PERSISTENT_STORAGE to false
    with patch.dict(os.environ, {"PERSISTENT_STORAGE": "false"}, clear=False):
        # Should exit with code 1
        with pytest.raises(SystemExit) as exc_info:
            check_trailing_stop_requirements(config, notifier)

        assert exc_info.value.code == 1

        # Verify Telegram alert sent
        assert notifier.send_error_alert.called


def test_trailing_stop_enforcement_allows_with_persistent_storage(sample_strategy_dict):
    """Test that trailing stops with persistent storage allows startup."""
    from alphalive.strategy_schema import StrategySchema

    # Enable trailing stops
    sample_strategy_dict["risk"]["trailing_stop_enabled"] = True
    config = StrategySchema(**sample_strategy_dict)

    # Set PERSISTENT_STORAGE to true
    with patch.dict(os.environ, {"PERSISTENT_STORAGE": "true"}, clear=False):
        # Should not raise
        check_trailing_stop_requirements(config, notifier=None)


def test_trailing_stop_enforcement_allows_without_trailing_stops(sample_strategy_dict):
    """Test that startup works without trailing stops (regardless of persistent storage)."""
    from alphalive.strategy_schema import StrategySchema

    # Disable trailing stops
    sample_strategy_dict["risk"]["trailing_stop_enabled"] = False
    config = StrategySchema(**sample_strategy_dict)

    # PERSISTENT_STORAGE not set (defaults to false)
    with patch.dict(os.environ, {}, clear=False):
        # Should not raise
        check_trailing_stop_requirements(config, notifier=None)


# ============================================================================
# Health Endpoint Tests
# ============================================================================


def test_health_returns_200_with_correct_secret(sample_strategy_dict):
    """Test health endpoint returns 200 with correct secret."""
    from alphalive.health import HealthServer
    from alphalive.strategy_schema import StrategySchema
    import requests
    import time

    config = StrategySchema(**sample_strategy_dict)

    # Set HEALTH_SECRET
    with patch.dict(os.environ, {"HEALTH_SECRET": "test_secret_123"}, clear=False):
        # Create health server
        health = HealthServer(
            port=8081,  # Use different port to avoid conflicts
            health_data={
                "trading_paused": False,
                "dry_run": False,
                "paper": True,
            },
        )
        health.start()

        # Wait for server to start
        time.sleep(0.1)

        try:
            # Make request with correct secret
            response = requests.get(
                "http://localhost:8081/",
                headers={"X-Health-Secret": "test_secret_123"},
                timeout=2,
            )

            # Verify response
            assert response.status_code == 200

            data = response.json()
            assert data["status"] == "ok"
            assert "uptime" in data
            assert "last_check" in data
            assert data["trading_paused"] is False
            assert data["dry_run"] is False
            assert data["paper"] is True

            # The loop reports in; a loop that hangs does not.
            for minutes, status in ((0, "ok"), (50, "stalled")):
                seen = datetime.now(ZoneInfo("America/New_York"))
                health.update_health_data(
                    {"last_loop": (seen - timedelta(minutes=minutes)).isoformat()}
                )
                answer = requests.get(
                    "http://localhost:8081/",
                    headers={"X-Health-Secret": "test_secret_123"},
                    timeout=2,
                )
                assert answer.json()["status"] == status

        finally:
            health.stop()


def test_health_returns_401_with_wrong_secret(sample_strategy_dict):
    """Test health endpoint returns 401 with wrong secret."""
    from alphalive.health import HealthServer
    from alphalive.strategy_schema import StrategySchema
    import requests
    import time

    config = StrategySchema(**sample_strategy_dict)

    # Set HEALTH_SECRET
    with patch.dict(os.environ, {"HEALTH_SECRET": "correct_secret"}, clear=False):
        # Create health server
        health = HealthServer(port=8082, health_data={})
        health.start()

        # Wait for server to start
        time.sleep(0.1)

        try:
            # Make request with WRONG secret
            response = requests.get(
                "http://localhost:8082/",
                headers={"X-Health-Secret": "wrong_secret"},
                timeout=2,
            )

            # Verify 401 unauthorized
            assert response.status_code == 401

            data = response.json()
            assert "error" in data
            assert data["error"] == "Unauthorized"

        finally:
            health.stop()


def test_health_returns_503_when_secret_not_configured(sample_strategy_dict, caplog):
    """Test health endpoint returns 503 when HEALTH_SECRET not configured."""
    from alphalive.health import HealthServer
    from alphalive.strategy_schema import StrategySchema
    import requests
    import time

    config = StrategySchema(**sample_strategy_dict)

    # Make sure HEALTH_SECRET is NOT set
    env_without_secret = {k: v for k, v in os.environ.items() if k != "HEALTH_SECRET"}

    with patch.dict(os.environ, env_without_secret, clear=True):
        # Create health server (should be disabled)
        health = HealthServer(port=8083, health_data={})
        health.start()

        # Wait for server to start
        time.sleep(0.1)

        try:
            # Make request (no secret header needed, endpoint is disabled)
            response = requests.get("http://localhost:8083/", timeout=2)

            # Verify 503 service unavailable
            assert response.status_code == 503

            data = response.json()
            assert "error" in data
            assert data["error"] == "Health endpoint disabled"

            # Verify warning was logged
            assert any(
                "Health endpoint disabled" in record.message
                for record in caplog.records
            )

        finally:
            health.stop()


# ---------------------------------------------------------------------------
# Open-position ledger (drives position reconciliation)
# ---------------------------------------------------------------------------


def test_position_ledger_open_and_close(temp_state_file):
    state = BotState(temp_state_file)
    state.record_position_open("AAPL", 10.0, 150.0)

    ledger = state.get_open_positions()
    assert "AAPL" in ledger
    assert ledger["AAPL"]["qty"] == 10.0
    assert ledger["AAPL"]["entry_price"] == 150.0
    assert "opened_at" in ledger["AAPL"]

    state.record_position_close("AAPL")
    assert state.get_open_positions() == {}


def test_position_ledger_survives_restart(temp_state_file):
    """The whole point of the ledger: it must survive a process restart,
    unlike OrderManager's in-memory daily order history."""
    state = BotState(temp_state_file)
    state.record_position_open("MSFT", 5.0, 400.0)

    reloaded = BotState(temp_state_file)
    assert "MSFT" in reloaded.get_open_positions()


def test_position_ledger_close_unknown_ticker_is_noop(temp_state_file):
    state = BotState(temp_state_file)
    state.record_position_close("NVDA")  # never opened - should not raise
    assert state.get_open_positions() == {}


def test_position_ledger_missing_key_in_old_state_file(temp_state_file):
    """State files written before the ledger existed have no open_positions
    key - all ledger methods must tolerate that."""
    with open(temp_state_file, "w") as f:
        json.dump({"position_highs": {}, "version": "1.0"}, f)

    state = BotState(temp_state_file)
    assert state.get_open_positions() == {}
    state.record_position_open("AAPL", 1.0, 100.0)
    assert "AAPL" in state.get_open_positions()


# ---------------------------------------------------------------------------
# SignalEngine state persistence
# ---------------------------------------------------------------------------


def test_engine_state_save_get_clear(temp_state_file):
    state = BotState(temp_state_file)
    assert state.get_engine_state("AAPL") is None

    state.save_engine_state(
        "AAPL", {"in_position": True, "entry_price": 150.0, "peak_price": 160.0}
    )
    saved = state.get_engine_state("AAPL")
    assert saved["in_position"] is True
    assert saved["peak_price"] == 160.0

    state.clear_engine_state("AAPL")
    assert state.get_engine_state("AAPL") is None


def test_engine_state_survives_restart(temp_state_file):
    state = BotState(temp_state_file)
    state.save_engine_state(
        "MSFT", {"in_position": True, "entry_price": 400.0, "peak_price": 410.0}
    )

    reloaded = BotState(temp_state_file)
    assert reloaded.get_engine_state("MSFT")["entry_price"] == 400.0


def test_engine_state_missing_key_in_old_state_file(temp_state_file):
    with open(temp_state_file, "w") as f:
        json.dump({"position_highs": {}, "version": "1.0"}, f)

    state = BotState(temp_state_file)
    assert state.get_engine_state("AAPL") is None
    state.save_engine_state("AAPL", {"in_position": False})
    assert state.get_engine_state("AAPL") == {"in_position": False}


def test_last_screener_month_roundtrip(temp_state_file):
    state = BotState(temp_state_file)
    assert state.get_last_screener_month() is None

    state.set_last_screener_month("2026-07")
    assert state.get_last_screener_month() == "2026-07"

    reloaded = BotState(temp_state_file)
    assert reloaded.get_last_screener_month() == "2026-07"


def test_morning_equity_roundtrip_and_day_scoping(temp_state_file):
    state = BotState(temp_state_file)
    assert state.get_morning_equity("2026-07-10") is None

    state.set_morning_equity("2026-07-10", 100500.0)
    assert state.get_morning_equity("2026-07-10") == 100500.0
    # A different day must not see yesterday's value
    assert state.get_morning_equity("2026-07-11") is None

    # Survives restart
    reloaded = BotState(temp_state_file)
    assert reloaded.get_morning_equity("2026-07-10") == 100500.0


def test_daily_pnl_is_keyed_by_trading_date(tmp_path):
    """Regression (2026-10): BotState.reset_daily was never called, so the
    persisted daily_pnl (dashboard Daily P&L / loss gauge) carried
    yesterday's realised P&L into today. It is now date-keyed: a restart the
    same day keeps the total, a new day starts from zero."""
    from datetime import datetime
    from unittest.mock import patch as _patch

    from alphalive import state as state_mod

    path = str(tmp_path / "pnl.json")
    s = state_mod.BotState(state_file=path)
    day1 = datetime(2023, 12, 15, 10, 0, tzinfo=state_mod.ET)
    with _patch.object(state_mod, "datetime") as dt:
        dt.now.return_value = day1
        s.add_daily_pnl(234.55)
        s.add_daily_pnl(280.71)
    assert s.state["daily_pnl"] == pytest.approx(515.26)
    s.roll_daily_pnl("2023-12-15")  # same-day restart: kept
    assert s.state["daily_pnl"] == pytest.approx(515.26)
    s.roll_daily_pnl("2023-12-18")  # next trading day
    assert s.state["daily_pnl"] == 0.0
    assert state_mod.BotState(state_file=path).state["daily_pnl_date"] == "2023-12-18"


def _is_folder(fd):
    return stat.S_ISDIR(os.fstat(fd).st_mode)


def test_state_is_on_disk_before_it_replaces_the_old_one(tmp_path, monkeypatch):
    """An order is sent once its record is saved. After a power cut a file that
    was only in memory comes back empty or old, and the order is forgotten."""
    path = str(tmp_path / "state.json")
    state = BotState(path)
    steps = []
    fsync, replace = os.fsync, os.replace

    def note_fsync(fd):
        steps.append("flush folder" if _is_folder(fd) else "flush file")
        fsync(fd)

    def note_replace(source, target):
        steps.append(f"replace {os.path.basename(target)}")
        replace(source, target)

    monkeypatch.setattr(os, "fsync", note_fsync)
    monkeypatch.setattr(os, "replace", note_replace)
    assert state.save() is True
    assert steps[:3] == ["flush file", "replace state.json", "flush folder"]


def test_state_that_cannot_reach_the_disk_is_not_saved(tmp_path, monkeypatch):
    path = str(tmp_path / "state.json")
    state = BotState(path)
    state.record_position_open("AAPL", 10, 100.0)

    def full(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    state.state["open_positions"]["AAPL"]["qty"] = 99
    assert state.save() is False
    monkeypatch.undo()
    assert BotState(path).get_open_positions()["AAPL"]["qty"] == 10


def test_folder_that_cannot_be_flushed_is_no_failure(tmp_path, monkeypatch):
    """Some network drives refuse this for folders; the file itself is safe."""
    path = str(tmp_path / "state.json")
    state = BotState(path)
    fsync = os.fsync

    def files_only(fd):
        if _is_folder(fd):
            raise OSError(22, "Invalid argument")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", files_only)
    assert state.save() is True


def test_the_whole_state_has_left_python_before_it_is_made_durable(
    tmp_path, monkeypatch
):
    """fsync only writes what the file object has already handed over."""
    path = tmp_path / "state.json"
    state = BotState(str(path))
    sizes = []
    fsync = os.fsync

    def note_size(fd):
        sizes.append(os.fstat(fd).st_size)
        fsync(fd)

    monkeypatch.setattr(os, "fsync", note_size)
    state.set_position_high("AAPL", 100.0)
    assert sizes[0] == path.stat().st_size > 0


def test_judged_bar_of_an_older_version_counts_as_unknown(tmp_path):
    """It named no strategy, so it cannot tell whose bar it was."""
    state = BotState(str(tmp_path / "state.json"))
    state.state["judged_bars"] = {"AAPL": "2024-01-09 00:00:00-05:00"}
    assert state.get_judged_bar("AAPL", "ma_crossover/1Day") is None
