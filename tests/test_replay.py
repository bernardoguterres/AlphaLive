"""
Tests for alphalive.replay.ReplaySimulator.

Runs the day-by-day replay loop against a small synthetic OHLCV DataFrame
with a mocked broker (get_historical_bars), signal engine, and risk
manager - no real network or Alpaca calls.
"""

from unittest.mock import Mock

import pandas as pd
import pytest
from zoneinfo import ZoneInfo

from alphalive.replay import ReplaySimulator

ET = ZoneInfo("America/New_York")


def _make_history(n=60, base=100.0):
    dates = pd.date_range("2023-01-02", periods=n, freq="B", tz=ET)
    rows = []
    for i, d in enumerate(dates):
        price = base + i * 0.1
        rows.append(
            {
                "open": price,
                "high": price + 1,
                "low": price - 1,
                "close": price + 0.5,
                "volume": 1000,
            }
        )
    return pd.DataFrame(rows, index=dates)


@pytest.fixture
def broker():
    b = Mock()
    b.get_historical_bars.return_value = _make_history()
    return b


@pytest.fixture
def simulator(broker):
    return ReplaySimulator(
        broker=broker,
        start_date="2023-01-01",
        end_date="2023-03-31",
        tickers=["AAPL"],
        speed_multiplier=0,
        starting_equity=100000.0,
    )


@pytest.fixture
def strategy_config():
    cfg = Mock()
    cfg.ticker = "AAPL"
    cfg.timeframe = "1Day"
    cfg.strategy.name = "test"
    cfg.strategy.parameters = {}
    return cfg


@pytest.fixture
def risk_manager():
    rm = Mock()
    rm.calculate_position_size.return_value = 10
    rm.can_trade.return_value = (True, "OK")
    rm.check_stop_loss.return_value = False
    rm.check_take_profit.return_value = False
    rm.check_trailing_stop.return_value = False
    return rm


# ---------------------------------------------------------------------------
# _load_historical_data() / _get_bars_up_to_date()
# ---------------------------------------------------------------------------


def test_load_historical_data_raises_on_empty_data(broker, simulator):
    broker.get_historical_bars.return_value = pd.DataFrame()

    with pytest.raises(ValueError, match="No historical data"):
        simulator._load_historical_data()


# ---------------------------------------------------------------------------
# _execute_entry() / _close_position() / _check_exit()
# ---------------------------------------------------------------------------


def test_execute_entry_zero_shares_skips(simulator, strategy_config, risk_manager):
    risk_manager.calculate_position_size.return_value = 0
    notifier = Mock()

    simulator._execute_entry(
        ticker="AAPL",
        signal={"signal": "BUY", "reason": "x"},
        current_date=pd.Timestamp("2023-01-05", tz=ET),
        current_price=100.0,
        config=strategy_config,
        risk_manager=risk_manager,
        notifier=notifier,
    )

    assert "AAPL" not in simulator.positions
    notifier.send_message.assert_not_called()


def test_check_exit_trailing_stop_triggers_close(simulator, risk_manager):
    simulator._load_historical_data()
    entry_date = simulator.trading_days[10]
    current_date = simulator.trading_days[20]
    simulator.positions["AAPL"] = {
        "qty": 10,
        "entry_price": 100.0,
        "entry_date": entry_date,
        "side": "BUY",
    }
    risk_manager.check_trailing_stop.return_value = True
    notifier = Mock()

    simulator._check_exit(
        ticker="AAPL",
        current_date=current_date,
        current_price=105.0,
        risk_manager=risk_manager,
        notifier=notifier,
    )

    assert "AAPL" not in simulator.positions


def test_check_exit_trailing_stop_does_not_peek_at_same_day_future_high(
    simulator, risk_manager
):
    """Verify trailing stop calculation ignores same-day future high at 9:35 AM."""
    simulator._load_historical_data()
    entry_date = simulator.trading_days[10]
    current_date = simulator.trading_days[20]
    # Artificially set an extreme intraday high on current_date
    simulator.historical_data["AAPL"].loc[current_date, "high"] = 500.0

    simulator.positions["AAPL"] = {
        "qty": 10,
        "entry_price": 100.0,
        "entry_date": entry_date,
        "side": "BUY",
    }
    notifier = Mock()

    simulator._check_exit(
        ticker="AAPL",
        current_date=current_date,
        current_price=105.0,
        risk_manager=risk_manager,
        notifier=notifier,
    )

    call_args = risk_manager.check_trailing_stop.call_args[0]
    highest_passed = call_args[1]
    assert highest_passed < 500.0
    assert highest_passed == pytest.approx(105.0)


# ---------------------------------------------------------------------------
# _simulate_trading_day() / run() / _send_final_summary()
# ---------------------------------------------------------------------------


def test_simulate_trading_day_sleeps_when_speed_multiplier_set(
    simulator, strategy_config, risk_manager
):
    simulator._load_historical_data()
    simulator.speed_multiplier = 1
    signal_engine = Mock()
    signal_engine.generate_signal.return_value = {
        "warmup_complete": True,
        "signal": "HOLD",
        "confidence": 0.5,
        "reason": "n/a",
    }
    day = simulator.trading_days[55]

    with pytest.MonkeyPatch.context() as mp:
        sleep_mock = Mock()
        mp.setattr("alphalive.replay.time.sleep", sleep_mock)
        simulator._simulate_trading_day(
            current_date=day,
            strategy_configs=[strategy_config],
            signal_engines={"AAPL": signal_engine},
            risk_managers={"AAPL": risk_manager},
            notifier=Mock(),
        )

    sleep_mock.assert_called_once_with(1)
