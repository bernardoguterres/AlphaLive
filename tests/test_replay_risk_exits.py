"""ReplaySimulator must evaluate stop-loss / take-profit / trailing-stop exits.

Regression: the replay passed side.lower() ("buy") to RiskManager, which only
accepts "long"/"short", so every exit check logged "Invalid side" and returned
False - risk exits never fired in replay. Offline only (no broker, no network).
"""

from unittest.mock import MagicMock

import pandas as pd
import pytest

from alphalive.execution.risk_manager import RiskManager
from alphalive.replay import ET, ReplaySimulator
from alphalive.strategy_schema import Execution, Risk
from tests.conftest import sample_strategy_config  # noqa: F401  (fixture)


@pytest.fixture
def rm(sample_strategy_config):  # noqa: F811
    risk = Risk(
        stop_loss_pct=2.0,
        take_profit_pct=5.0,
        max_position_size_pct=10.0,
        max_daily_loss_pct=3.0,
        max_open_positions=5,
        portfolio_max_positions=10,
        trailing_stop_enabled=False,
    )
    return RiskManager(
        risk_config=risk,
        execution_config=Execution(order_type="market", cooldown_bars=1),
        strategy_name="replay_test",
        safety_limits=sample_strategy_config.safety_limits,
    )


def _sim(entry_side, entry_price=100.0, qty=10):
    sim = ReplaySimulator(
        broker=MagicMock(),
        start_date="2024-01-01",
        end_date="2024-01-31",
        tickers=["AAPL"],
    )
    days = pd.date_range("2024-01-02", periods=3, freq="D", tz=ET)
    sim.historical_data["AAPL"] = pd.DataFrame(
        {
            "high": [entry_price] * 3,
            "low": [entry_price] * 3,
            "close": [entry_price] * 3,
        },
        index=days,
    )
    sim.positions["AAPL"] = {
        "qty": qty,
        "entry_price": entry_price,
        "entry_date": days[0],
        "side": entry_side,
    }
    return sim, days[2]


@pytest.mark.parametrize(
    "price,reason,wins,losses",
    [(97.0, "Stop Loss", 0, 1), (106.0, "Take Profit", 1, 0)],
)
def test_long_position_exits_on_stop_and_target(rm, price, reason, wins, losses):
    sim, day = _sim("BUY")
    sim._check_exit("AAPL", day, price, rm, MagicMock())
    assert "AAPL" not in sim.positions, f"{reason} did not close the position"
    assert sim.results["trades"][-1]["action"] == "EXIT"
    assert (sim.results["wins"], sim.results["losses"]) == (wins, losses)


def test_long_position_holds_inside_the_bands(rm, caplog):
    sim, day = _sim("BUY")
    sim._check_exit("AAPL", day, 101.0, rm, MagicMock())
    assert "AAPL" in sim.positions
    assert "Invalid side" not in caplog.text


def test_short_position_uses_inverted_bands(rm):
    sim, day = _sim("SELL")
    sim._check_exit("AAPL", day, 103.0, rm, MagicMock())  # price up 3% on a short: stop
    assert "AAPL" not in sim.positions


@pytest.mark.parametrize(
    "strategy_name,shadow",
    [("trend_adaptive_rsi", True), ("rsi_mean_reversion", False)],
)
def test_protective_exit_keeps_stateful_strategy_position(
    rm, sample_strategy_config, strategy_name, shadow  # noqa: F811
):
    """After a stop-loss, replay must leave a stateful strategy "in position"
    (as the live loop and AlphaLab do) so it cannot re-buy before its own exit.

    Regression: replay called sync_position(False) first, which reset the
    engine to flat, so stop-outs were followed by immediate re-entries.
    """
    from alphalive.strategy.signal_engine import SignalEngine

    config = sample_strategy_config.model_copy(deep=True)
    config.strategy.name = strategy_name
    engine = SignalEngine(config)
    engine.sync_position(True, 100.0)
    hold = {"signal": "HOLD", "confidence": 0.0, "reason": "test", "warmup_complete": True}
    engine.generate_signal = MagicMock(return_value=hold)

    sim, today = _sim("buy")
    ticker = config.ticker
    sim.historical_data[ticker] = sim.historical_data["AAPL"].assign(open=90.0)
    sim.positions = {ticker: sim.positions["AAPL"]}
    sim._get_bars_up_to_date = MagicMock(return_value=sim.historical_data[ticker].iloc[[0] * 60])

    sim._simulate_trading_day(today, [config], {ticker: engine}, {ticker: rm}, MagicMock())

    assert ticker not in sim.positions, "stop-loss should have closed the position"
    assert engine._shadow_position is shadow
    assert engine._in_position is shadow
