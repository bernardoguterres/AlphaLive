"""Bars that ended while no signal check could run.

A daily strategy is judged once, between 09:35 and 09:59. Most strategies report
an exit only on the bar it falls on. When the bot was off in that window the exit
was gone: on real prices the position was then held for months, or never sold.
"""

from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import timedelta

from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

import alphalive.main as main_module
from alphalive.state import BotState
from alphalive.strategy.signal_engine import SignalEngine
from tests.test_signal_check_retry import ET, OPEN, REFUSED, Rig
from tests.test_signal_history import _config

# OPEN is Tuesday 9 January 2024, 09:35.
DAYS = pd.date_range("2022-06-01", "2024-02-28", freq="B", tz=ET)


class Days:
    """A bot that runs on some mornings only, over bars that grow daily."""

    def __init__(self, sample, tmp_path, signals=None, held=True, **config):
        self.rig = Rig(sample, tmp_path, held=held, **config)
        if held:
            self.opened("2024-01-02 09:35")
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

    def opened(self, when):
        position = self.rig.state.state["open_positions"][self.rig.ticker]
        position["opened_at"] = pd.Timestamp(when, tz=ET).isoformat()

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
    bot = Days(sample_strategy_dict, tmp_path)
    bot.rig.config = _config(
        "rsi_mean_reversion", {"period": 14, "max_holding_days": 120}
    )
    newest = DAYS.get_loc(pd.Timestamp("2024-01-09", tz=ET))
    # Bought at the open after the signal bar: that day is the first bar held.
    bot.opened(f"{DAYS[newest - bars_held + 1]:%Y-%m-%d} 09:35")
    assert bot.morning(10) == sells


def test_exit_from_before_the_purchase_is_ignored(sample_strategy_dict, tmp_path):
    """Bought by hand on the 12th: the sell signal of the 10th is not about it.
    The bar of the 12th itself is."""
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL", "01-11": "SELL"})
    bot.morning(10)
    bot.opened("2024-01-12 09:35")
    assert bot.morning(16) == 0
    assert bot.seen == ["01-09", "01-10", "01-11", "01-12", "01-15"]


def test_exit_on_the_day_of_the_purchase_counts(sample_strategy_dict, tmp_path):
    bot = Days(sample_strategy_dict, tmp_path, {"01-11": "SELL"})
    bot.morning(10)
    bot.opened("2024-01-11 09:35")
    assert bot.morning(16) == 1


def test_other_strategy_for_the_ticker_starts_anew(sample_strategy_dict, tmp_path):
    """The bars were judged by the old strategy; the new one missed none."""
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL"})
    bot.morning(10)
    bot.rig.config = _config("rsi_mean_reversion", {})
    assert bot.morning(12) == 0
    assert bot.seen == ["01-09", "01-11"]


def test_position_sold_and_bought_again_meanwhile_is_kept(
    sample_strategy_dict, tmp_path
):
    """The engine was flat after the missed exit, so the newest bar said BUY and
    more shares were bought on top. AlphaLab is simply in the position again."""
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL", "01-11": "BUY"})
    bot.rig.outcomes = []
    bot.morning(10)
    assert bot.morning(12) == 0
    position = bot.rig.state.get_open_positions()[bot.rig.ticker]
    assert position["qty"] == 10
    assert position["held_since"].startswith("2024-01-12")
    # The holding limit counts from the new entry.
    limited = _config("rsi_mean_reversion", {"max_holding_days": 1})
    df = bot.frame(OPEN.replace(day=12))
    assert main_module._holding_limit_reached(limited, df, bot.rig.state) is None
    df = bot.frame(OPEN.replace(day=13))
    assert main_module._holding_limit_reached(limited, df, bot.rig.state)


@pytest.mark.parametrize(
    "refusal", ["sentiment", "pause", "daily loss", None]
)
def test_position_is_kept_only_if_the_new_entry_is_allowed(
    sample_strategy_dict, tmp_path, monkeypatch, refusal
):
    """On time the missed exit had been carried out, and the entry that follows
    has to pass the sentiment gate, the pauses and the loss limits."""
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL", "01-11": "BUY"})
    asked = []

    async def gate(**question):
        asked.append((question["ticker"], question["signal_direction"]))
        return refusal != "sentiment", {"gate_status": "blocked_negative"}

    monkeypatch.setattr(main_module, "run_pre_execution_checks", gate)
    bot.rig.alphasignal = Mock()
    risk = bot.rig.orders.risk
    bot.morning(10)
    if refusal == "pause":
        risk.can_trade.return_value = (False, "Kill switch active")
    if refusal == "daily loss":
        risk.daily_pnl = -50_000.0
        bot.rig.global_risk.register_strategy("s", risk)
    sold = bot.morning(12)
    held = bot.rig.ticker in bot.rig.state.get_open_positions()
    if refusal is None:
        assert (sold, held) == (0, True)
        assert asked == [(bot.rig.ticker, 2)]
        return
    assert (sold, held) == (1, False)
    signal = bot.rig.orders.execute_signal.call_args.kwargs["signal"]
    assert signal["signal"] == "SELL"
    assert signal["reason"].startswith("bar 01-10 (bar of 2024-01-10")


def test_new_entry_among_missed_bars_restarts_the_holding_limit(
    sample_strategy_dict, tmp_path
):
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL", "01-11": "BUY"})
    bot.morning(10)
    assert bot.morning(16) == 0
    position = bot.rig.state.get_open_positions()[bot.rig.ticker]
    assert position["held_since"].startswith("2024-01-12")


def test_failed_attempt_does_not_move_the_start_of_the_time_held(
    sample_strategy_dict, tmp_path
):
    """The next attempt judged the missed bars with the moved start: a minimum
    hold then hid the strategy's own exit, and a position to keep was sold."""
    broken = {"signal": "HOLD", "reason": "x", "confidence": 0.0, "failed": True}
    signals = {"01-10": "SELL", "01-11": "BUY", "01-15": broken}
    bot = Days(sample_strategy_dict, tmp_path, signals)
    bot.morning(10)
    state, ticker = bot.rig.state, bot.rig.ticker
    before = state.get_held_since(ticker)
    assert bot.morning(16) == 0
    assert state.get_held_since(ticker) == before
    signals["01-15"] = "HOLD"
    assert bot.morning(17) == 0
    held_since = state.get_open_positions()[ticker]["held_since"]
    assert held_since.startswith("2024-01-12")
    assert state.state["entry_timestamps"][ticker] == held_since


def test_kept_position_has_no_sell_waiting_any_more(sample_strategy_dict, tmp_path):
    """The refused sell of an older bar went out a few minutes after the
    strategy had bought again."""
    signals = {"01-09": "SELL", "01-10": "SELL", "01-11": "BUY"}
    bot = Days(sample_strategy_dict, tmp_path, signals)
    bot.rig.orders.dry_run = False
    bot.rig.outcomes = [REFUSED] * 99
    bot.morning(10)
    assert bot.rig.state.has_pending_exit(bot.rig.ticker)
    bot.morning(12)
    decision = bot.rig.state.state["last_signals"][bot.rig.ticker]
    assert decision["reason"].startswith("Position kept")
    assert not bot.rig.state.has_pending_exit(bot.rig.ticker)


def test_dry_run_leaves_the_missed_bars_for_the_live_bot(
    sample_strategy_dict, tmp_path
):
    """One day with DRY_RUN=true on the state file of the live bot used up the
    exit of that day: the live bot kept the position."""
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL"})
    bot.morning(10)
    bot.rig.state.dry_run = True
    bot.rig.outcomes = [{"status": "success", "order_status": "dry_run"}]
    bot.morning(11)
    assert bot.rig.ticker in bot.rig.state.get_open_positions()
    assert bot.seen == ["01-09", "01-10"]
    bot.rig.state.dry_run = False
    bot.morning(12)
    assert bot.rig.ticker not in bot.rig.state.get_open_positions()
    assert bot.seen == ["01-09", "01-10", "01-10", "01-11"]


def test_taking_the_start_back_leaves_a_later_position_alone(tmp_path):
    state = BotState(str(tmp_path / "state.json"))
    state.record_position_open("AAPL", 10, 100.0)
    before = state.get_held_since("AAPL")
    state.record_position_close("AAPL")
    state.restore_held_since("AAPL", before)
    assert state.get_open_positions() == {}
    state.record_position_open("AAPL", 5, 90.0)
    state.set_held_since("AAPL", "2024-01-12T00:00:00-05:00")
    after = state.get_held_since("AAPL")
    state.restore_held_since("AAPL", before)
    assert state.get_held_since("AAPL") == after


def test_purchase_booked_after_an_outage_dates_from_its_decision(tmp_path):
    """The bot died before it saw the fill of its BUY. Dated on the day it came
    back, the position seemed newer than the exits missed meanwhile, and the
    strategy's sell was ignored."""
    state = BotState(str(tmp_path / "state.json"))
    intent = state.create_submission_intent("AAPL", "BUY", 10, "market")
    intent = state.state["submission_intents"][intent["intent_id"]]
    intent["created_at"] = "2024-01-02T09:35:04-05:00"
    state.apply_intent_fill_progress(intent["intent_id"], 10, 100.0)
    position = state.get_open_positions()["AAPL"]
    assert position["opened_at"] == "2024-01-02T09:35:04-05:00"
    # A minimum hold counts from there too.
    assert state.is_min_hold_met("AAPL", 52) is True

    # An add-on does not make the position younger or older.
    more = state.create_submission_intent("AAPL", "BUY", 5, "market")
    state.apply_intent_fill_progress(more["intent_id"], 5, 110.0)
    assert state.get_open_positions()["AAPL"]["opened_at"] == position["opened_at"]


def test_missed_entry_signal_alone_does_not_restart_the_time_held(
    sample_strategy_dict, tmp_path
):
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "BUY"})
    bot.morning(10)
    bot.morning(12)
    position = bot.rig.state.get_open_positions()[bot.rig.ticker]
    assert "held_since" not in position


@pytest.mark.parametrize("missed, synced", [("HOLD", 1), ("SELL", 0)])
def test_engine_stays_out_after_a_missed_exit(
    sample_strategy_dict, tmp_path, missed, synced
):
    """Set back to "long" by the ledger, it could not see the new entry on the
    newest bar, and the position was sold although the strategy was in again."""
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": missed})
    bot.morning(10)
    engine = bot.rig.engines[bot.rig.ticker]
    judge = engine.generate_signal.side_effect
    syncs = []

    def decide(df, **kwargs):
        if f"{df.index[-1]:%m-%d}" == "01-11":
            syncs.append(engine.sync_position.call_count)
        return judge(df, **kwargs)

    engine.generate_signal.side_effect = decide
    engine.sync_position.reset_mock()
    bot.morning(12)
    assert syncs[0] == synced


def test_split_does_not_forget_that_the_strategy_bought_again(tmp_path):
    state = BotState(str(tmp_path / "state.json"))
    state.record_position_open("AAPL", 10, 100.0)
    state.set_held_since("AAPL", "2024-01-12T00:00:00-05:00")
    state.record_position_open("AAPL", 40, 25.0)  # 4-for-1
    position = state.get_open_positions()["AAPL"]
    assert (position["qty"], position["entry_price"]) == (40, 25.0)
    assert position["held_since"] == "2024-01-12T00:00:00-05:00"


@pytest.mark.parametrize("missed", [False, True])
def test_minimum_hold_counts_from_the_new_entry(tmp_path, missed):
    """Sold and bought again while the bot was off. On time, the 52 weeks would
    have started with the second purchase."""
    weeks = pd.date_range("2021-01-01", "2024-04-12", freq="W-FRI", tz=ET)
    close = pd.Series(100.0, index=weeks)
    bars = pd.DataFrame(
        {"open": close, "high": close, "low": close, "close": close, "volume": 1e6}
    )
    config = _config("greenblatt_weekly", {}, "1Week", bear_market_filter=False)
    state = BotState(str(tmp_path / "state.json"))
    state.record_position_open("AAPL", 10, 100.0)
    old = "2023-01-03T09:35:00-05:00"
    state.state["open_positions"]["AAPL"]["opened_at"] = old
    state.state["entry_timestamps"]["AAPL"] = old
    state.set_judged_bar("AAPL", "greenblatt_weekly/1Week", str(weeks[-6]))
    plan = {weeks[-5]: "SELL", weeks[-3 if missed else -1]: "BUY"}

    def generate(window, **_):
        signal = plan.get(window.index[-1], "HOLD")
        return {"signal": signal, "reason": "x", "confidence": 1.0}

    market_data = Mock()
    market_data.get_latest_bars.return_value = bars
    engine = SignalEngine(config)
    engine.sync_position(True, entry_price=100.0)
    exit_ = main_module._judge_missed_bars(
        config, market_data, bars, engine, generate, state, Mock()
    )
    if not missed:
        assert exit_["signal"] == "SELL"
        return
    assert exit_ is None
    # The bar of Friday 29 March is acted on in the week of 5 April.
    assert state.state["entry_timestamps"]["AAPL"].startswith("2024-04-05")
    monday = pd.Timestamp("2025-03-24 09:35", tz=ET)
    assert state.is_min_hold_met("AAPL", 52, as_of=monday) is False
    assert state.is_min_hold_met("AAPL", 52, as_of=monday + timedelta(days=7)) is True


def test_missed_entry_does_not_hide_the_newest_one(sample_strategy_dict, tmp_path):
    """A strategy that keeps its own state was "long" after the missed BUY."""
    bot = Days(sample_strategy_dict, tmp_path, held=False)
    engine = bot.rig.engines[bot.rig.ticker]
    flat = []
    engine.sync_position.side_effect = lambda held, **_: flat.append(not held)
    judge = engine.generate_signal.side_effect

    def decide(df, **kwargs):
        day = f"{df.index[-1]:%m-%d}"
        seen_flat = bool(flat) and flat[-1]
        flat.clear()
        result = judge(df, **kwargs)
        buys = day == "01-10" or (day == "01-11" and seen_flat)
        return {**result, "signal": "BUY"} if buys else result

    engine.generate_signal.side_effect = decide
    bot.morning(10)
    assert bot.morning(12) == 1


def test_missed_exit_survives_the_split_guard(sample_strategy_dict, tmp_path):
    """A gap of more than 20% on the newest bar skips the check of the day. The
    exit missed two days earlier was forgotten with it."""
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL"})
    bot.close[bot.close.index >= pd.Timestamp("2024-01-11", tz=ET)] = 70.0
    bot.morning(10)
    assert bot.morning(12) == 0
    assert bot.morning(16) == 1


def test_split_bar_itself_is_not_judged_later(sample_strategy_dict, tmp_path):
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL"})
    bot.close[bot.close.index >= pd.Timestamp("2024-01-10", tz=ET)] = 70.0
    bot.morning(10)
    assert bot.morning(11) == 0
    assert bot.morning(12) == 0
    assert bot.seen == ["01-09", "01-11"]


def test_missed_bar_that_always_fails_does_not_block_the_newest(
    sample_strategy_dict, tmp_path
):
    broken = {"signal": "HOLD", "reason": "x", "confidence": 0.0, "failed": True}
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": broken, "01-11": "SELL"})
    bot.morning(10)
    bot.today = OPEN.replace(day=12)
    bot.rig.done.clear()
    for minute in range(25):
        bot.rig.tick(bot.today + timedelta(minutes=minute))
    assert bot.rig.orders_sent == 1
    assert bot.seen.count("01-10") == 5


def test_only_so_many_missed_bars_are_judged(
    sample_strategy_dict, tmp_path, monkeypatch
):
    monkeypatch.setattr(main_module, "MAX_MISSED_BARS", 2)
    bot = Days(sample_strategy_dict, tmp_path)
    bot.morning(10)
    bot.rig.notifier.send_error_alert.assert_not_called()
    bot.morning(17)
    assert bot.seen == ["01-09", "01-12", "01-15", "01-16"]
    (alert,) = bot.rig.notifier.send_error_alert.call_args_list
    assert "4 price bars" in alert[0][0] and "last 2" in alert[0][0]


def test_exit_older_than_the_loaded_bars_is_found(
    sample_strategy_dict, tmp_path, monkeypatch
):
    """A check loads some 220 bars, 6 trading days of 15-minute bars. After a
    longer outage the older exits were lost without an alert."""
    monkeypatch.setattr(main_module, "_signal_lookback", lambda *_: 5)
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL"})
    bot.morning(10)
    assert bot.morning(31) == 1
    assert bot.seen[:3] == ["01-09", "01-10", "01-11"] and bot.seen[-1] == "01-30"
    bot.rig.notifier.send_error_alert.assert_not_called()


def test_outage_longer_than_the_available_history_is_reported(
    sample_strategy_dict, tmp_path, monkeypatch
):
    monkeypatch.setattr(main_module, "_signal_lookback", lambda *_: 5)
    monkeypatch.setattr(main_module, "MAX_MISSED_BARS", 6)
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL"})
    bot.morning(10)
    assert bot.morning(31) == 0
    assert bot.seen == ["01-09"] + [f"01-{d}" for d in (22, 23, 24, 25, 26, 29, 30)]
    (alert,) = bot.rig.notifier.send_error_alert.call_args_list
    assert "last 6" in alert[0][0]


def test_long_outage_without_a_position_loads_no_more_bars(
    sample_strategy_dict, tmp_path, monkeypatch
):
    monkeypatch.setattr(main_module, "_signal_lookback", lambda *_: 5)
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL"}, held=False)
    bot.morning(10)
    assert bot.morning(31) == 0
    sizes = [
        c.kwargs["lookback_bars"]
        for c in bot.rig.market_data.get_latest_bars.call_args_list
    ]
    assert max(sizes) == 9
    bot.rig.notifier.send_error_alert.assert_not_called()


def test_missed_bar_without_enough_history_is_repeated(sample_strategy_dict, tmp_path):
    """The feed can answer with too few bars. The newest bar is tried again then;
    a missed one was ticked off, and its exit was lost."""
    short = {"signal": "HOLD", "reason": "y", "confidence": 0, "warmup_complete": False}
    signals = {"01-10": short}
    bot = Days(sample_strategy_dict, tmp_path, signals)
    bot.morning(10)
    assert bot.morning(12) == 0
    bot.rig.notifier.send_error_alert.assert_not_called()
    signals["01-10"] = "SELL"
    assert bot.morning(16) == 1


def _whole_morning(bot, day):
    bot.today = OPEN.replace(day=day)
    bot.rig.done.clear()
    bot.rig.last_checks.clear()
    for minute in range(25):
        bot.rig.tick(bot.today + timedelta(minutes=minute))
    return bot.rig.orders_sent


@pytest.mark.parametrize("problem", ["timeout", "download", "short", "failed"])
def test_trouble_with_missed_bars_does_not_block_the_newest_one(
    sample_strategy_dict, tmp_path, problem
):
    """Every morning ended without a decision, with five alerts."""
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL", "01-11": "SELL"})
    bot.morning(10)
    engine = bot.rig.engines[bot.rig.ticker]
    engine.copy_with_state.return_value = engine
    judge = engine.generate_signal.side_effect
    load = bot.rig.market_data.get_latest_bars.side_effect
    usual = main_module._signal_lookback(bot.rig.config, 200)

    def decide(df, **kwargs):
        result = judge(df, **kwargs)
        if f"{df.index[-1]:%m-%d}" == "01-10":
            if problem == "timeout":
                raise FutureTimeoutError()
            result = {**result, "signal": "HOLD"}
            result["warmup_complete"] = problem != "short"
            result["failed"] = problem == "failed"
        return result

    def bars(ticker, timeframe, lookback_bars):
        if problem == "download" and lookback_bars > usual:
            raise ValueError("no bars that far back")
        return load(ticker, timeframe, lookback_bars)

    engine.generate_signal.side_effect = decide
    bot.rig.market_data.get_latest_bars.side_effect = bars
    assert _whole_morning(bot, 12) == 1
    last = bot.rig.notifier.send_error_alert.call_args_list[-1][0][0]
    assert "could not be checked for an exit" in last


def test_missed_exit_during_the_sale_by_a_stop_is_remembered(
    sample_strategy_dict, tmp_path
):
    """The stop's order can still fail. Then the strategy's own exit stands."""
    exit_ = {
        "signal": "HOLD",
        "reason": "stop is selling",
        "confidence": 1.0,
        "shadow_exit": True,
        "strategy_reason": "RSI overbought",
    }
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": exit_})
    bot.rig.orders.dry_run = False
    bot.morning(10)
    order = bot.rig.state.create_submission_intent(bot.rig.ticker, "CLOSE", 10, "market")
    bot.rig.state.update_submission_intent(order["intent_id"], status="submitted")
    assert bot.morning(12) == 0
    pending = bot.rig.state.get_pending_exits()[bot.rig.ticker]
    assert pending["reason"].startswith("RSI overbought (bar of 2024-01-10")


def test_missed_bars_are_judged_on_the_history_of_their_day(
    sample_strategy_dict, tmp_path
):
    """As many bars as on time, ending with the bar in question."""
    bot = Days(sample_strategy_dict, tmp_path)
    lengths = []
    engine = bot.rig.engines[bot.rig.ticker]
    judge = engine.generate_signal.side_effect

    def decide(df, **kwargs):
        lengths.append(len(df))
        return judge(df, **kwargs)

    engine.generate_signal.side_effect = decide
    for day in (10, 16):
        bot.morning(day)
    assert bot.seen == ["01-09", "01-10", "01-11", "01-12", "01-15"]
    assert len(set(lengths)) == 1


@pytest.mark.parametrize(
    "newest", [{"warmup_complete": False}, {"signal": "SELL", "reason": "own"}]
)
def test_missed_exit_does_not_replace_a_result(sample_strategy_dict, tmp_path, newest):
    result = {"signal": "HOLD", "reason": "y", "confidence": 0.0, **newest}
    bot = Days(sample_strategy_dict, tmp_path, {"01-10": "SELL", "01-11": result})
    bot.morning(10)
    sells = newest.get("signal") == "SELL"
    assert bot.morning(12) == int(sells)
    if sells:
        sold = bot.rig.orders.execute_signal.call_args.kwargs["signal"]
        assert sold["reason"] == "own"


def test_weekly_hold_and_peak_are_those_of_the_missed_week(tmp_path):
    """Bought at 100, bot off for six weeks, price now 131. The close of the first
    missed week (101) was compared with today's high and the winner was sold."""
    weeks = pd.date_range("2021-01-01", "2024-04-12", freq="W-FRI", tz=ET)
    close = pd.Series(100.0, index=weeks)
    close.iloc[-6:] = [101.0, 104.0, 112.0, 120.0, 126.0, 131.0]
    bars = pd.DataFrame(
        {"open": close, "high": close, "low": close, "close": close, "volume": 1e6}
    )
    config = _config("greenblatt_weekly", {}, "1Week", bear_market_filter=False)
    state = BotState(str(tmp_path / "state.json"))
    state.record_position_open("AAPL", 10, 100.0)
    position = state.state["open_positions"]["AAPL"]
    position["opened_at"] = "2024-02-20T09:35:00-05:00"
    state.set_judged_bar("AAPL", "greenblatt_weekly/1Week", str(weeks[-7]))
    engine = SignalEngine(config)
    engine.sync_position(True, entry_price=100.0, peak_price=131.0)
    engine.min_hold_checker = checker = Mock()
    asked = []
    judge = engine.generate_signal

    def generate(window, **kwargs):
        engine.min_hold_checker()
        return judge(window, **kwargs)

    state.is_min_hold_met = lambda t, weeks, as_of: asked.append(f"{as_of:%m-%d}")
    market_data = Mock()
    market_data.get_latest_bars.return_value = bars
    args = (config, market_data, bars, engine, generate, state, Mock())
    assert main_module._judge_missed_bars(*args) is None
    assert asked == ["03-15", "03-22", "03-29", "04-05", "04-12"]
    assert engine.min_hold_checker is checker
    assert engine.get_state()["peak_price"] == 126.0


@pytest.mark.parametrize(
    "timeframe, freq, opened, held",
    [
        ("1Day", "B", "2024-01-05 09:35", 3),
        ("1Hour", "h", "2024-01-09 20:00", 4),
        ("15Min", "15min", "2024-01-09 23:00", 4),
        ("1Week", "W-FRI", "2024-01-02 09:35", 1),
    ],
)
def test_holding_limit_counts_bars_that_end_after_the_entry(
    tmp_path, timeframe, freq, opened, held
):
    index = pd.date_range(end="2024-01-10", periods=60, freq=freq, tz=ET)
    index = index[index < pd.Timestamp("2024-01-10", tz=ET)]
    df = pd.DataFrame({"close": 100.0}, index=index)
    state = BotState(str(tmp_path / "state.json"))
    state.record_position_open("AAPL", 10, 100.0)
    position = state.state["open_positions"]["AAPL"]
    position["opened_at"] = pd.Timestamp(opened, tz=ET).isoformat()

    def reached(limit, name="rsi_mean_reversion"):
        config = _config(name, {}, timeframe)
        if limit:
            config.strategy.parameters["max_holding_days"] = limit
        return main_module._holding_limit_reached(config, df, state)

    assert reached(held) and not reached(held + 1)
    assert not reached(held, "bollinger_breakout")


def test_holding_limit_defaults_to_forty_bars(tmp_path):
    state = BotState(str(tmp_path / "state.json"))
    state.record_position_open("AAPL", 10, 100.0)
    config = _config("rsi_mean_reversion", {})
    config.strategy.parameters.pop("max_holding_days", None)
    for bars, reached in ((39, False), (40, True)):
        index = pd.bdate_range("2030-01-01", periods=bars, tz=ET)
        df = pd.DataFrame({"close": 100.0}, index=index)
        assert bool(main_module._holding_limit_reached(config, df, state)) is reached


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
