"""Bars that ended while no signal check could run.

A daily strategy is judged once, between 09:35 and 09:59. Most strategies report
an exit only on the bar it falls on. When the bot was off in that window the exit
was gone: on real prices the position was then held for months, or never sold.
"""

from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from alphalive.strategy.signal_engine import SignalEngine
from tests.test_signal_check_retry import ET, OPEN, Rig
from tests.test_signal_history import _config

# OPEN is Tuesday 9 January 2024, 09:35.
DAYS = pd.date_range("2022-06-01", "2024-02-28", freq="B", tz=ET)


class Days:
    """A bot that runs on some mornings only, over bars that grow daily."""

    def __init__(self, sample, tmp_path, signals=None, held=True, **config):
        self.rig = Rig(sample, tmp_path, held=held, **config)
        self.close = pd.Series(100.0, index=DAYS)
        self.seen = []
        signals = signals or {}

        def bars(ticker, timeframe, lookback_bars):
            return self.frame(self.today).tail(lookback_bars)

        def decide(df, **_):
            day = f"{df.index[-1]:%m-%d}"
            self.seen.append(day)
            signal = signals.get(day, "HOLD")
            if isinstance(signal, dict):
                return signal
            return {"signal": signal, "reason": f"bar {day}", "confidence": 1.0}

        self.rig.market_data.get_latest_bars.side_effect = bars
        self.rig.engines[self.rig.ticker].generate_signal.side_effect = decide

    def frame(self, today):
        close = self.close[self.close.index < pd.Timestamp(today.date(), tz=ET)]
        return pd.DataFrame(
            {"open": close, "high": close, "low": close, "close": close, "volume": 1e6}
        )

    def morning(self, day):
        self.today = OPEN.replace(day=day)
        self.rig.done.clear()  # as the main loop does each day
        for minute in (0, 3):
            self.rig.tick(self.today + timedelta(minutes=minute))
        return self.rig.orders_sent


def test_exit_on_a_day_the_bot_was_off_is_made_up_for(sample_strategy_dict, tmp_path):
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL"})
    bot.morning(10)
    # Off on the 11th, when the bar of the 10th said sell.
    assert bot.morning(12) == 1
    assert bot.seen == ["01-09", "01-10", "01-11"]
    sold = bot.rig.orders.execute_signal.call_args.kwargs["signal"]
    assert sold["signal"] == "SELL" and "2024-01-10" in sold["reason"]


def test_missed_bars_survive_a_restart(sample_strategy_dict, tmp_path):
    from alphalive.state import BotState

    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL"})
    bot.morning(10)
    bot.rig.state = BotState(bot.rig.state.state_file)
    bot.rig.last_checks.clear()
    assert bot.morning(12) == 1


def test_no_bar_is_judged_twice(sample_strategy_dict, tmp_path):
    bot = Days(sample_strategy_dict, tmp_path)
    for day in (10, 11, 12, 16):
        assert bot.morning(day) == 0
    assert bot.seen == ["01-09", "01-10", "01-11", "01-12", "01-15"]


def test_missed_entry_is_not_bought_later(sample_strategy_dict, tmp_path):
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "BUY"}, held=False)
    bot.morning(10)
    assert bot.morning(12) == 0


def test_missed_exit_before_a_new_entry_keeps_the_position(
    sample_strategy_dict, tmp_path
):
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL", "01-11": "BUY"})
    bot.morning(10)
    assert bot.morning(16) == 0


def test_missed_exit_without_a_position_sells_nothing(sample_strategy_dict, tmp_path):
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL"}, held=False)
    bot.morning(10)
    assert bot.morning(12) == 0


def test_failure_while_catching_up_is_repeated(sample_strategy_dict, tmp_path):
    broken = {"signal": "HOLD", "reason": "x", "confidence": 0.0, "failed": True}
    signals = {"01-10": broken}
    bot = Days(sample_strategy_dict, tmp_path, signals)
    bot.morning(10)
    assert bot.morning(12) == 0
    signals["01-10"] = "SELL"
    assert bot.morning(16) == 1


def test_first_check_ever_judges_only_the_newest_bar(sample_strategy_dict, tmp_path):
    bot = Days(sample_strategy_dict, tmp_path)
    bot.morning(10)
    assert bot.seen == ["01-09"]


def test_real_death_cross_on_a_missed_day_is_sold(sample_strategy_dict, tmp_path):
    """The same with the real engine: the averages cross on the bar of the 10th."""
    config = {
        "strategy": {
            "name": "ma_crossover",
            "parameters": {"fast_period": 5, "slow_period": 20, "cooldown_days": 0},
        }
    }
    bot = Days(sample_strategy_dict, tmp_path, **config)
    rise = bot.close.index < pd.Timestamp("2024-01-10", tz=ET)
    bot.close[rise] = 100 + np.arange(rise.sum()) * 0.1
    bot.close[~rise] = 60.0
    engine = SignalEngine(bot.rig.config)
    bot.rig.engines[bot.rig.ticker] = engine
    assert bot.morning(10) == 0
    assert bot.morning(12) == 1


@pytest.mark.parametrize("bars_held, sells", [(118, 0), (119, 0), (120, 1), (121, 1)])
def test_position_is_not_held_beyond_the_holding_limit(
    sample_strategy_dict, tmp_path, bars_held, sells
):
    """The RSI strategy works out its position from a window of bars. When that
    window tells another story than the real entry, the holding limit was never
    applied to the position."""
    bot = Days(sample_strategy_dict, tmp_path, held=False)
    bot.rig.config = _config(
        "rsi_mean_reversion", {"period": 14, "max_holding_days": 120}
    )
    bot.rig.state.record_position_open(bot.rig.ticker, 10, 100.0)
    newest = DAYS.get_loc(pd.Timestamp("2024-01-09", tz=ET))
    # Bought at the open after the signal bar: that day is the first bar held.
    entry = DAYS[newest - bars_held + 1] + timedelta(hours=9, minutes=35)
    bot.rig.state.state["open_positions"][bot.rig.ticker]["opened_at"] = (
        entry.isoformat()
    )
    assert bot.morning(10) == sells


def test_trailing_stop_message_names_the_peak():
    """It said "20% below peak 0.00"."""
    weeks = pd.date_range("2020-01-06", periods=120, freq="W-MON", tz=ET)
    close = pd.Series([100.0] * 118 + [200.0, 120.0], index=weeks)
    bars = pd.DataFrame(
        {"open": close, "high": close, "low": close, "close": close, "volume": 1e6}
    )
    config = _config("greenblatt_weekly", {}, "1Week", bear_market_filter=False)
    engine = SignalEngine(config)
    engine.sync_position(True, entry_price=100.0, peak_price=200.0)
    result = engine.generate_signal(bars)
    assert result["signal"] == "SELL" and "below peak 200.00" in result["reason"]
