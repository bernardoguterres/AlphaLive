"""A signal check that fails must be repeated in the same session, and a sell
the strategy decided on must be carried out.

Many exits signal on a single bar. If one failed request ends the check for the
day, or one refused order ends the exit, the position stays open.
"""

import threading
from datetime import datetime, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from alphalive import main as main_module
from alphalive.data.market_data import MarketDataFetcher
from alphalive.execution.risk_manager import GlobalRiskManager
from alphalive.state import BotState
from alphalive.strategy.signal_engine import SignalEngine
from alphalive.strategy_schema import StrategySchema
from alphalive.utils.market_holidays import is_nyse_holiday

ET = ZoneInfo("America/New_York")
OPEN = datetime(2024, 1, 9, 9, 35, tzinfo=ET)
SOLD = {"status": "success", "order_id": "o1", "order_status": "filled"}
REFUSED = {"status": "error", "reason": "insufficient qty available"}


class Rig:
    """One strategy, one held position, and a clock that ticks each minute."""

    def __init__(self, config_dict, tmp_path, signal="SELL", held=True, **config):
        config_dict.update(config)
        self.config = StrategySchema(**config_dict)
        self.ticker = self.config.ticker
        self.state = BotState(str(tmp_path / "state.json"))
        if held:
            self.state.record_position_open(self.ticker, 10, 100.0)
        bars = pd.DataFrame(
            {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1e6},
            index=pd.date_range("2023-10-02", periods=60, freq="B", tz=ET),
        )
        self.market_data = Mock()
        self.market_data.get_latest_bars.return_value = bars
        self.market_data.get_current_price.return_value = 100.0
        self.broker = Mock()
        self.broker.get_account.return_value = Mock(equity=100_000.0)
        self.broker.get_all_positions.return_value = []
        engine = Mock()
        engine.get_state.return_value = {}
        engine.generate_signal.return_value = {
            "signal": signal,
            "reason": "test",
            "confidence": 1.0,
        }
        self.engines = {self.ticker: engine}
        self.orders = Mock()
        self.orders.risk.signal_timeout_seconds = 5
        self.orders.risk.can_trade.return_value = (True, "OK")
        self.orders.execute_signal.side_effect = self._execute
        self.orders.close_position.side_effect = self._execute
        self.outcomes = []
        self.notifier = Mock()
        self.done, self.last_checks = set(), {}
        self.alphasignal, self.global_risk = None, GlobalRiskManager()

    def _execute(self, **_):
        outcome = self.outcomes.pop(0) if self.outcomes else SOLD
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is SOLD:
            self.state.record_position_close(self.ticker)
        return outcome

    def tick(self, now):
        """The part of a main loop iteration that decides and sells."""
        main_module._carry_out_pending_exits(
            {self.ticker: self.orders},
            self.state,
            self.notifier,
            now,
            self.last_checks,
        )
        main_module._check_signal_for_strategy(
            self.config,
            now,
            self.done,
            self.last_checks,
            self.market_data,
            self.engines,
            {self.ticker: self.orders},
            self.alphasignal,
            self.broker,
            self.notifier,
            self.global_risk,
            self.state,
        )

    def morning(self):
        for minute in range(25):
            self.tick(OPEN + timedelta(minutes=minute))

    @property
    def orders_sent(self):
        return (
            self.orders.execute_signal.call_count
            + self.orders.close_position.call_count
        )

    @property
    def checks(self):
        return self.market_data.get_latest_bars.call_count


@pytest.mark.parametrize("failing", ["bars", "account", "positions", "order"])
def test_sell_survives_one_failure(sample_strategy_dict, tmp_path, failing):
    rig = Rig(sample_strategy_dict, tmp_path)
    if failing == "order":
        rig.outcomes = [REFUSED]
    else:
        call = {
            "bars": rig.market_data.get_latest_bars,
            "account": rig.broker.get_account,
            "positions": rig.broker.get_all_positions,
        }[failing]
        call.side_effect = [RuntimeError("connection reset"), call.return_value]

    rig.morning()

    assert rig.orders_sent == (2 if failing == "order" else 1)
    assert rig.state.get_open_positions() == {}
    assert rig.state.get_daily_eval_date(rig.ticker) == "2024-01-09"


def test_weekly_sell_survives_one_failure(sample_strategy_dict, tmp_path):
    rig = Rig(sample_strategy_dict, tmp_path, timeframe="1Week")
    rig.outcomes = [REFUSED]
    rig.morning()
    assert rig.orders_sent == 2 and rig.state.get_open_positions() == {}
    assert rig.state.get_weekly_eval_key(rig.ticker) == "2024-W02"


def test_intraday_sell_is_repeated_before_the_next_bar(
    sample_strategy_dict, tmp_path, monkeypatch
):
    rig = Rig(sample_strategy_dict, tmp_path, timeframe="1Hour")
    rig.outcomes = [REFUSED]
    monkeypatch.setattr(main_module, "should_run_signal_check", lambda *_: True)
    rig.tick(OPEN.replace(hour=11, minute=0))
    monkeypatch.setattr(main_module, "should_run_signal_check", lambda *_: False)
    rig.tick(OPEN.replace(hour=11, minute=1))
    assert rig.orders_sent == 1  # not before the wait is over
    rig.tick(OPEN.replace(hour=11, minute=2))
    rig.tick(OPEN.replace(hour=11, minute=30))
    assert rig.orders_sent == 2 and rig.state.get_open_positions() == {}


def test_sell_that_keeps_failing_goes_on_slowly_and_is_reported(
    sample_strategy_dict, tmp_path
):
    rig = Rig(sample_strategy_dict, tmp_path)
    rig.outcomes = [REFUSED] * 99
    for minute in range(120):
        rig.tick(OPEN + timedelta(minutes=minute))
    # 9:35, then after 2, 4, 8 and 15 minutes, then every 15 minutes.
    assert rig.orders_sent == 1 + 3 + 7
    alerts = [c[0][0] for c in rig.notifier.send_alert.call_args_list]
    assert len(alerts) == 1 and "still open" in alerts[0]
    urgent = [c[0][0] for c in rig.notifier.send_error_alert.call_args_list]
    assert len(urgent) == 1 and "by hand" in urgent[0]


def test_sell_without_a_broker_position_is_final(sample_strategy_dict, tmp_path):
    rig = Rig(sample_strategy_dict, tmp_path)
    rig.outcomes = [{"status": "blocked", "reason": "none", "nothing_held": True}]
    rig.morning()
    assert rig.orders_sent == 1


def test_working_sell_order_is_not_repeated(sample_strategy_dict, tmp_path):
    rig = Rig(sample_strategy_dict, tmp_path)
    rig.state.create_submission_intent(rig.ticker, "SELL", 10, "market")
    rig.outcomes = [{"status": "blocked", "reason": "order in flight"}]
    rig.morning()
    assert rig.orders_sent == 1


@pytest.mark.parametrize("outcome", [REFUSED, RuntimeError("boom")])
def test_buy_that_was_handed_over_is_not_repeated(
    sample_strategy_dict, tmp_path, outcome
):
    rig = Rig(sample_strategy_dict, tmp_path, signal="BUY", held=False)
    rig.outcomes = [outcome]
    rig.morning()
    assert rig.orders_sent == 1


def test_buy_that_was_never_sent_is_repeated(sample_strategy_dict, tmp_path):
    rig = Rig(sample_strategy_dict, tmp_path, signal="BUY", held=False)
    rig.outcomes = [{**REFUSED, "retryable_before_submission": True}, REFUSED]
    rig.morning()
    assert rig.orders_sent == 2


def test_failed_vwap_exit_does_not_start_its_cooldown(sample_strategy_dict, tmp_path):
    """The VWAP engine starts a cooldown when it signals. If that signal was not
    executed, the cooldown would hide the exit from every later attempt."""
    sample_strategy_dict["strategy"] = {
        "name": "vwap_reversion",
        "parameters": {"cooldown_days": 3},
        "description": "test",
    }
    rig = Rig(sample_strategy_dict, tmp_path)
    engine = SignalEngine(rig.config)
    engine.sync_position(True, entry_price=100.0)
    rig.engines[rig.ticker] = engine
    rig.outcomes = [REFUSED]
    rig.morning()
    assert rig.orders_sent == 2 and rig.state.get_open_positions() == {}


def test_timed_out_signal_cannot_change_the_live_engine(
    sample_strategy_dict, tmp_path, monkeypatch
):
    """The worker behind a timeout keeps running. What it does to its engine
    later must not reach the engine used for the next attempt."""
    rig = Rig(sample_strategy_dict, tmp_path)
    engine = SignalEngine(rig.config)
    engine.min_hold_checker = lambda: False
    release, finished = threading.Event(), threading.Event()

    def hang(*_, **__):
        release.wait(5)
        engine._protective_exit_ts = "2024-01-01T00:00:00-05:00"
        finished.set()

    monkeypatch.setattr(engine, "generate_signal", hang)
    rig.engines[rig.ticker] = engine
    rig.orders.risk.signal_timeout_seconds = 0.05
    rig.tick(OPEN)
    release.set()
    assert finished.wait(5)

    live = rig.engines[rig.ticker]
    assert live is not engine
    assert live.get_state()["protective_exit_ts"] is None
    assert live.min_hold_checker is engine.min_hold_checker


@pytest.mark.parametrize("final_status", ["rejected", "cancelled", "abandoned"])
def test_sell_order_that_dies_later_is_sent_again(
    sample_strategy_dict, tmp_path, final_status
):
    """The order was accepted, so the check is complete, but it never sold."""
    rig = Rig(sample_strategy_dict, tmp_path)
    intent = rig.state.create_submission_intent(rig.ticker, "SELL", 10, "market")
    rig.outcomes = [{"status": "success", "order_status": "submitted"}]
    for minute in range(10):
        rig.tick(OPEN + timedelta(minutes=minute))
    assert rig.orders_sent == 1  # still working at the broker

    rig.state.update_submission_intent(intent["intent_id"], status=final_status)
    rig.tick(OPEN + timedelta(minutes=10))
    assert rig.orders_sent == 2 and rig.state.get_open_positions() == {}
    rig.tick(OPEN + timedelta(minutes=11))
    assert rig.state.get_pending_exits() == {}


def test_sell_decision_survives_a_restart(sample_strategy_dict, tmp_path):
    rig = Rig(sample_strategy_dict, tmp_path)
    rig.outcomes = [REFUSED]
    rig.tick(OPEN)
    rig.state = BotState(str(tmp_path / "state.json"))
    rig.done, rig.last_checks = set(), {}
    rig.morning()
    assert rig.orders_sent == 2 and rig.state.get_open_positions() == {}


def test_sell_decision_does_not_apply_to_a_later_position(
    sample_strategy_dict, tmp_path
):
    rig = Rig(sample_strategy_dict, tmp_path)
    rig.outcomes = [REFUSED]
    rig.tick(OPEN)
    rig.state.record_position_close(rig.ticker)
    rig.state.record_position_open(rig.ticker, 5, 90.0)
    rig.morning()
    assert rig.orders_sent == 1 and rig.ticker in rig.state.get_open_positions()


def test_new_buy_signal_cancels_the_sell_decision(sample_strategy_dict, tmp_path):
    rig = Rig(sample_strategy_dict, tmp_path)
    rig.outcomes = [REFUSED, {"status": "blocked", "reason": "already held"}]
    rig.tick(OPEN)
    rig.engines[rig.ticker].generate_signal.return_value["signal"] = "BUY"
    rig.done.clear()
    rig.state.state["daily_eval_dates"] = {}
    rig.tick(OPEN + timedelta(minutes=1))
    assert rig.state.get_pending_exits() == {}


def test_stop_loss_after_a_strategy_sell_does_not_wait_for_another_exit_signal(
    sample_strategy_dict, tmp_path
):
    """bollinger_rsi_combo stays "long" after a stop-loss until it signals its
    own exit. If it has done so already, there is nothing left to wait for."""
    sample_strategy_dict["strategy"] = {
        "name": "bollinger_rsi_combo",
        "parameters": {},
        "description": "test",
    }
    rig = Rig(sample_strategy_dict, tmp_path)
    engine = SignalEngine(rig.config)
    engine.sync_position(True, entry_price=100.0)
    rig.state.set_pending_exit(rig.ticker, "strategy exit", OPEN.isoformat())
    rig.orders.check_exits.return_value = [
        {"ticker": rig.ticker, "reason": "stop loss"}
    ]
    main_module._check_position_exits(
        Mock(
            symbol=rig.ticker,
            qty=10,
            side="long",
            avg_entry_price=100.0,
            current_price=90.0,
            unrealized_pl=-100.0,
            unrealized_plpc=-10.0,
        ),
        {rig.ticker: 90.0},
        {rig.ticker: rig.orders},
        rig.state,
        Mock(dry_run=False),
        rig.notifier,
        {rig.ticker: engine},
    )
    assert rig.orders_sent == 1
    assert engine.get_state()["shadow_position"] is False


class Clock:
    """Drives datetime.now and time.time in alphalive.main."""

    def __init__(self, monkeypatch, now):
        self.now = now
        clock = self

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now.astimezone(tz)

        monkeypatch.setattr(main_module, "datetime", FakeDatetime)
        monkeypatch.setattr(
            main_module, "time", Mock(time=lambda: clock.now.timestamp())
        )


@pytest.mark.parametrize("timeframe,step", [("1Hour", 60), ("15Min", 15)])
def test_late_attempt_does_not_swallow_the_next_bar(
    sample_strategy_dict, tmp_path, monkeypatch, timeframe, step
):
    """The time of the last check was taken from the repeated attempt, so the
    next bar's check looked too early and was skipped."""
    rig = Rig(sample_strategy_dict, tmp_path, signal="HOLD", timeframe=timeframe)
    bars = rig.market_data.get_latest_bars.return_value
    failure = RuntimeError("connection reset")
    rig.market_data.get_latest_bars.side_effect = [failure, failure] + [bars] * 99
    start = OPEN.replace(hour=11, minute=0, second=5)
    clock = Clock(monkeypatch, start)
    checked = []
    while clock.now < start + timedelta(minutes=2 * step + 1):
        before = rig.checks
        rig.tick(clock.now)
        if rig.checks != before:
            checked.append((clock.now.hour - 11) * 60 + clock.now.minute)
        clock.now += timedelta(seconds=31)
    assert len([m for m in checked if m < step]) == 3  # two failures, one result
    assert [m // step for m in checked if m >= step] == [1, 2]


def test_split_found_by_a_repeated_check_is_reported_once(
    sample_strategy_dict, tmp_path, monkeypatch
):
    rig = Rig(sample_strategy_dict, tmp_path, signal="HOLD", timeframe="1Hour")
    split = rig.market_data.get_latest_bars.return_value.copy()
    split.iloc[-1] = [25.0, 25.0, 25.0, 25.0, 1e6]
    failure = RuntimeError("connection reset")
    rig.market_data.get_latest_bars.side_effect = [failure, failure] + [split] * 99
    clock = Clock(monkeypatch, OPEN.replace(hour=11, minute=0, second=5))
    for _ in range(100):
        rig.tick(clock.now)
        clock.now += timedelta(seconds=31)
    alerts = [c[0][0] for c in rig.notifier.send_alert.call_args_list]
    assert len([a for a in alerts if "CORPORATE ACTION" in a]) == 1


@pytest.mark.parametrize("problem", [{"failed": True}, {"warmup_complete": False}])
def test_hold_that_is_not_a_decision_is_repeated(
    sample_strategy_dict, tmp_path, problem
):
    """An error inside the strategy, or a truncated answer from the data feed,
    comes back as HOLD. It must not complete the check for the day."""
    rig = Rig(sample_strategy_dict, tmp_path)
    sell = rig.engines[rig.ticker].generate_signal.return_value
    rig.engines[rig.ticker].generate_signal.side_effect = [
        {**sell, "signal": "HOLD", **problem},
        sell,
    ]
    rig.morning()
    assert rig.orders_sent == 1 and rig.state.get_open_positions() == {}


def test_engine_marks_a_hold_caused_by_an_error(sample_strategy_dict, monkeypatch):
    engine = SignalEngine(StrategySchema(**sample_strategy_dict))

    def broken(_):
        raise ValueError("bad bar")

    monkeypatch.setitem(engine._dispatch, engine.strategy_name, broken)
    bars = pd.DataFrame(
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1e6},
        index=pd.date_range("2022-01-03", periods=300, freq="B", tz=ET),
    )
    result = engine.generate_signal(bars)
    assert (result["signal"], result["failed"]) == ("HOLD", True)


def test_position_closed_between_attempts_is_not_bought_back(
    sample_strategy_dict, tmp_path
):
    rig = Rig(sample_strategy_dict, tmp_path, signal="BUY")
    bars = rig.market_data.get_latest_bars.return_value
    rig.market_data.get_latest_bars.side_effect = [RuntimeError("reset"), bars]
    rig.tick(OPEN)
    rig.state.record_position_close(rig.ticker)  # stop-loss or /close_all
    rig.morning()
    assert rig.checks == 2 and rig.orders_sent == 0


def test_intraday_buy_that_was_handed_over_is_not_repeated(
    sample_strategy_dict, tmp_path, monkeypatch
):
    rig = Rig(
        sample_strategy_dict, tmp_path, signal="BUY", held=False, timeframe="1Hour"
    )
    rig.outcomes = [RuntimeError("boom")]
    clock = Clock(monkeypatch, OPEN.replace(hour=11, minute=0, second=3))
    for _ in range(4):
        rig.tick(clock.now)
        clock.now += timedelta(seconds=15)
    assert rig.orders_sent == 1


@pytest.mark.parametrize("entry_fills", [False, True])
def test_sell_decided_while_the_entry_is_open_is_not_lost(
    sample_strategy_dict, tmp_path, entry_fills
):
    """A limit BUY can rest for hours. The SELL was refused because of it and
    forgotten, and the position the BUY opened later was kept."""
    rig = Rig(sample_strategy_dict, tmp_path, held=False)
    entry = rig.state.create_submission_intent(rig.ticker, "BUY", 10, "limit")
    rig.outcomes = [{"status": "blocked", "reason": "Order in flight/unresolved"}]
    rig.tick(OPEN)
    rig.tick(OPEN + timedelta(minutes=1))
    rig.orders.cancel_open_entry_orders.assert_called_with("strategy exit")
    rig.orders.close_position.assert_not_called()

    if entry_fills:  # before the cancellation arrived
        rig.state.record_position_open(rig.ticker, 10, 100.0)
    rig.state.update_submission_intent(
        entry["intent_id"],
        status="filled" if entry_fills else "cancelled",
        filled_qty_applied=10.0 if entry_fills else 0.0,
    )
    rig.tick(OPEN + timedelta(minutes=3))
    assert rig.orders.close_position.call_count == entry_fills
    assert rig.state.get_open_positions() == {}
    rig.tick(OPEN + timedelta(minutes=4))
    assert rig.state.get_pending_exits() == {}


def test_slow_check_does_not_swallow_the_next_bar(
    sample_strategy_dict, tmp_path, monkeypatch
):
    rig = Rig(sample_strategy_dict, tmp_path, signal="HOLD", timeframe="1Hour")
    start = OPEN.replace(hour=11, minute=0, second=5)
    clock = Clock(monkeypatch, start)
    bars = rig.market_data.get_latest_bars.return_value

    def slow(**_):
        clock.now += timedelta(seconds=90)
        return bars

    rig.market_data.get_latest_bars.side_effect = slow
    checked = []
    while clock.now < start + timedelta(hours=3):
        before, now = rig.checks, clock.now
        rig.tick(now)
        if rig.checks != before:
            checked.append((now.hour, now.minute))
        clock.now += timedelta(seconds=31)
    assert checked == [(11, 0), (12, 0), (13, 0)]


@pytest.mark.parametrize("outcome", [REFUSED, RuntimeError("connection reset")])
def test_dry_run_leaves_no_sell_for_a_later_live_start(
    sample_strategy_dict, tmp_path, outcome
):
    rig = Rig(sample_strategy_dict, tmp_path)
    rig.orders.dry_run = True
    rig.outcomes = [outcome]
    rig.tick(OPEN)
    assert rig.state.get_pending_exits() == {}


def test_strategy_exit_during_a_stop_order_stands_if_that_order_dies(
    sample_strategy_dict, tmp_path
):
    """The engine already counts as flat, so it reports its exit as a HOLD."""
    rig = Rig(sample_strategy_dict, tmp_path)
    rig.engines[rig.ticker].generate_signal.return_value = {
        "signal": "HOLD",
        "reason": "Strategy exit while already flat",
        "confidence": 0.0,
        "shadow_exit": True,
        "strategy_reason": "RSI overbought",
    }
    stop = rig.state.create_submission_intent(rig.ticker, "CLOSE", 10, "market")
    rig.tick(OPEN)
    rig.tick(OPEN + timedelta(minutes=3))
    rig.orders.close_position.assert_not_called()  # still working
    rig.state.update_submission_intent(stop["intent_id"], status="rejected")
    rig.tick(OPEN + timedelta(minutes=4))
    assert rig.orders.close_position.call_args.kwargs["reason"] == "RSI overbought"
    assert rig.state.get_open_positions() == {}


def test_repeated_check_does_not_reuse_the_incomplete_bars(
    sample_strategy_dict, tmp_path
):
    """Weekly bars are cached for a day, so every repeat saw the same short
    answer and the week went without a decision."""
    rig = Rig(sample_strategy_dict, tmp_path, timeframe="1Week", signal="HOLD")
    full, cache = rig.market_data.get_latest_bars.return_value, {}
    answers = [full.iloc[:3], full]
    rig.market_data.get_latest_bars.side_effect = lambda **_: cache.setdefault(
        rig.ticker, answers[0] if len(answers) == 1 else answers.pop(0)
    )
    rig.market_data.clear_cache.side_effect = lambda ticker: cache.pop(ticker, None)
    rig.engines[rig.ticker].generate_signal.side_effect = lambda df, **_: {
        "signal": "HOLD",
        "reason": "test",
        "confidence": 0.0,
        "warmup_complete": len(df) > 10,
    }
    rig.morning()
    assert rig.state.get_weekly_eval_key(rig.ticker) == "2024-W02"


def test_entry_after_a_stored_sell_completed_is_allowed(sample_strategy_dict, tmp_path):
    """The position was open at the first attempt, but its sale was decided the
    day before."""
    rig = Rig(sample_strategy_dict, tmp_path, signal="BUY")
    rig.state.set_pending_exit(
        rig.ticker, "yesterday's exit", (OPEN + timedelta(minutes=1)).isoformat()
    )
    bars = rig.market_data.get_latest_bars.return_value
    rig.market_data.get_latest_bars.side_effect = [RuntimeError("timeout"), bars]
    rig.outcomes = [SOLD, {"status": "success", "order_status": "submitted"}]
    rig.morning()
    rig.orders.execute_signal.assert_called_once()


@pytest.mark.parametrize("timeframe, minutes", [("1Hour", 60), ("15Min", 15)])
def test_each_bar_is_checked_once_whenever_the_loop_starts(
    sample_strategy_dict, tmp_path, monkeypatch, timeframe, minutes
):
    """The bar was recorded from the start of the loop pass, but whether it was
    due was read from the clock a moment later. A pass that started just before
    a boundary checked the next bar twice, and could buy back right after a
    stop-loss."""
    for offset in range(0, 31, 3):
        path = tmp_path / f"{offset}"
        path.mkdir()
        rig = Rig(dict(sample_strategy_dict), path, signal="HOLD", timeframe=timeframe)
        start = OPEN.replace(hour=10, minute=59, second=0) + timedelta(seconds=offset)
        clock = Clock(monkeypatch, start)
        checked = []
        while clock.now < OPEN.replace(hour=14, minute=5):
            before, now = rig.checks, clock.now
            clock.now += timedelta(seconds=2)  # sync, exits, other strategies
            rig.tick(now)
            if rig.checks != before:
                checked.append((now.hour * 60 + now.minute) // minutes)
            clock.now += timedelta(seconds=29)
        assert checked == list(range(660 // minutes, 840 // minutes + 1)), offset


def test_a_bar_missed_by_a_slow_pass_is_checked_afterwards(
    sample_strategy_dict, tmp_path, monkeypatch
):
    rig = Rig(sample_strategy_dict, tmp_path, signal="HOLD", timeframe="1Hour")
    clock = Clock(monkeypatch, OPEN.replace(hour=11, minute=59, second=50))
    checked = []
    for wait in (70, 31, 31, 31):  # the first pass waits for a slow broker
        before, now = rig.checks, clock.now
        rig.tick(now)
        if rig.checks != before:
            checked.append(f"{now:%H:%M}")
        clock.now += timedelta(seconds=wait)
    assert checked == ["12:01"]


def test_repeated_check_does_not_buy_back_after_a_stop_with_a_sell_waiting(
    sample_strategy_dict, tmp_path
):
    """A stored sell was waiting for its next attempt when the check failed.
    The stop-loss sold the position before the check was repeated."""
    rig = Rig(sample_strategy_dict, tmp_path, signal="BUY")
    rig.state.set_pending_exit(
        rig.ticker, "yesterday's exit", (OPEN + timedelta(minutes=15)).isoformat()
    )
    bars = rig.market_data.get_latest_bars.return_value
    rig.market_data.get_latest_bars.side_effect = [RuntimeError("timeout"), bars]
    rig.tick(OPEN)
    rig.state.record_position_close(rig.ticker)  # stop-loss
    rig.morning()
    assert rig.checks == 2
    rig.orders.execute_signal.assert_not_called()


def test_sell_decided_for_an_entry_does_not_sell_shares_from_elsewhere(
    sample_strategy_dict, tmp_path
):
    """The entry order never filled. Shares that were bought by hand meanwhile
    are not what the strategy decided to sell."""
    rig = Rig(sample_strategy_dict, tmp_path, held=False)
    entry = rig.state.create_submission_intent(rig.ticker, "BUY", 10, "limit")
    rig.outcomes = [{"status": "blocked", "reason": "Order in flight/unresolved"}]
    rig.tick(OPEN)
    rig.state.update_submission_intent(entry["intent_id"], status="expired")
    rig.state.record_position_open(rig.ticker, 500, 80.0)
    rig.morning()
    rig.orders.close_position.assert_not_called()
    assert rig.state.get_open_positions()[rig.ticker]["qty"] == 500
    assert rig.state.get_pending_exits() == {}


def test_dry_run_buy_leaves_a_waiting_sell_alone(sample_strategy_dict, tmp_path):
    rig = Rig(sample_strategy_dict, tmp_path, signal="BUY")
    rig.orders.dry_run = True
    due = (OPEN + timedelta(hours=5)).isoformat()
    rig.state.set_pending_exit(rig.ticker, "yesterday's exit", due)
    rig.outcomes = [{"status": "success", "order_status": "dry_run"}]
    rig.tick(OPEN)
    assert rig.ticker in rig.state.get_pending_exits()


class _Provider:
    """Daily or intraday bars that arrive some time after the bar has ended."""

    def __init__(self, rig, monkeypatch, clock, freq, delay):
        self.rig, self.clock, self.delay = rig, clock, delay
        self.step = pd.Timedelta(freq) if freq else None
        fetcher = MarketDataFetcher("K", "S")
        monkeypatch.setattr(
            "alphalive.data.market_data.datetime", main_module.datetime
        )
        fetcher.client = Mock()
        fetcher.client.get_stock_bars.side_effect = lambda _: Mock(df=self.bars())
        rig.market_data = fetcher
        self.seen = []
        engine = rig.engines[rig.ticker]
        engine.generate_signal.side_effect = self.decide

    def bars(self):
        now = pd.Timestamp(self.clock.now)
        if self.step is None:
            days = pd.date_range(end=now.normalize(), periods=300, freq="B", tz=ET)
            days = [d for d in days if not is_nyse_holiday(d.date())]
            index = pd.DatetimeIndex(
                [d for d in days if d + pd.Timedelta(hours=16) + self.delay <= now]
            )
        else:
            index = pd.date_range(end=now.floor(self.step), periods=400, freq=self.step)
            index = index[index + self.step + self.delay <= now]
        return pd.DataFrame(
            {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1e6},
            index=index,
        )

    def decide(self, df, **_):
        self.seen.append(df.index[-1])
        return {"signal": "HOLD", "reason": "test", "confidence": 0.0}


def test_daily_check_waits_for_the_newest_session(
    sample_strategy_dict, tmp_path, monkeypatch
):
    """The bar of 8 January arrives late. The check used the one of 5 January,
    marked the day as done, and a sell on the bar of the 8th was lost: one
    missing weekday was taken for a holiday."""
    rig = Rig(sample_strategy_dict, tmp_path)
    clock = Clock(monkeypatch, OPEN)
    late = pd.Timedelta(hours=17, minutes=40)  # after 16:00: 09:40 the next day
    provider = _Provider(rig, monkeypatch, clock, None, late)
    while clock.now < OPEN.replace(minute=59):
        rig.tick(clock.now)
        clock.now += timedelta(seconds=30)
    assert [f"{t:%m-%d}" for t in provider.seen] == ["01-08"]
    rig.notifier.send_error_alert.assert_not_called()


def test_daily_check_after_an_unplanned_closure_still_decides(
    sample_strategy_dict, tmp_path, monkeypatch
):
    """9 January 2025 was a day of mourning, which no rule knows."""
    rig = Rig(sample_strategy_dict, tmp_path)
    clock = Clock(monkeypatch, datetime(2025, 1, 10, 9, 35, tzinfo=ET))
    provider = _Provider(rig, monkeypatch, clock, None, pd.Timedelta(0))
    real = provider.bars
    provider.bars = lambda: real()[lambda df: df.index.strftime("%m-%d") != "01-09"]
    while clock.now.hour == 9:
        rig.tick(clock.now)
        clock.now += timedelta(seconds=30)
    assert [f"{t:%m-%d}" for t in provider.seen] == ["01-08"]
    (alert,) = rig.notifier.send_error_alert.call_args_list
    assert "2025-01-09" in alert[0][0]


@pytest.mark.parametrize("day, last", [(2, "12-29"), (16, "01-12")])
def test_daily_check_after_a_holiday_does_not_wait(
    sample_strategy_dict, tmp_path, monkeypatch, day, last
):
    rig = Rig(sample_strategy_dict, tmp_path)
    clock = Clock(monkeypatch, OPEN.replace(day=day))
    provider = _Provider(rig, monkeypatch, clock, None, pd.Timedelta(0))
    rig.tick(clock.now)
    assert [f"{t:%m-%d}" for t in provider.seen] == [last]


@pytest.mark.parametrize("timeframe, freq", [("1Hour", "1h"), ("15Min", "15min")])
def test_intraday_check_waits_for_the_bar_that_just_ended(
    sample_strategy_dict, tmp_path, monkeypatch, timeframe, freq
):
    """The check runs seconds after the bar has ended. If the provider is a
    little later, it decided on the bar before that one a second time and never
    on the new one."""
    rig = Rig(sample_strategy_dict, tmp_path, timeframe=timeframe)
    clock = Clock(monkeypatch, OPEN.replace(hour=11, minute=0, second=3))
    provider = _Provider(rig, monkeypatch, clock, freq, pd.Timedelta(seconds=50))
    while clock.now < OPEN.replace(hour=13, minute=10):
        rig.tick(clock.now)
        clock.now += timedelta(seconds=30)
    step = pd.Timedelta(freq)
    first = pd.Timestamp(OPEN.replace(hour=11, minute=0)) - step
    expected = [first + i * step for i in range(len(provider.seen))]
    assert provider.seen == expected and len(expected) == (3 if freq == "1h" else 9)
    rig.notifier.send_error_alert.assert_not_called()


def test_bars_cached_just_before_the_hour_are_not_reused_after_it(
    sample_strategy_dict, tmp_path, monkeypatch
):
    """A start at 10:58 loads the bars for the warm-up. They stayed in the cache
    for five minutes, so the check at 11:00 did not see the bar of 10:00."""
    rig = Rig(sample_strategy_dict, tmp_path, timeframe="1Hour")
    clock = Clock(monkeypatch, OPEN.replace(hour=10, minute=58))
    provider = _Provider(rig, monkeypatch, clock, "1h", pd.Timedelta(0))
    rig.market_data.get_latest_bars(rig.ticker, "1Hour", 400)
    clock.now = OPEN.replace(hour=11, minute=0, second=3)
    rig.tick(clock.now)
    assert [f"{t:%H:%M}" for t in provider.seen] == ["10:00"]


def test_interval_without_a_trade_is_waited_for_only_briefly(
    sample_strategy_dict, tmp_path, monkeypatch
):
    rig = Rig(sample_strategy_dict, tmp_path, timeframe="15Min")
    clock = Clock(monkeypatch, OPEN.replace(hour=11, minute=0, second=3))
    provider = _Provider(rig, monkeypatch, clock, "15min", pd.Timedelta(0))
    real = provider.bars
    provider.bars = lambda: real()[lambda df: df.index != OPEN.replace(hour=10, minute=45)]
    while clock.now < OPEN.replace(hour=11, minute=14):
        rig.tick(clock.now)
        clock.now += timedelta(seconds=30)
    assert [f"{t:%H:%M}" for t in provider.seen] == ["10:30"]
    assert rig.market_data.client.get_stock_bars.call_count == 5


@pytest.mark.parametrize("slow_minute", [36, 41, 48, 53, 56])
def test_slow_pass_does_not_swallow_the_decision_of_the_day(
    sample_strategy_dict, tmp_path, monkeypatch, slow_minute
):
    """While it waited for a bar that never came, one slow pass (retries during
    a broker outage) jumped over the end of the window: no decision, no message."""
    rig = Rig(sample_strategy_dict, tmp_path)
    clock = Clock(monkeypatch, datetime(2025, 1, 10, 9, 35, tzinfo=ET))
    provider = _Provider(rig, monkeypatch, clock, None, pd.Timedelta(0))
    real = provider.bars
    provider.bars = lambda: real()[lambda df: df.index.strftime("%m-%d") != "01-09"]
    while clock.now.hour < 11:
        rig.tick(clock.now)
        slow = clock.now.hour == 9 and clock.now.minute == slow_minute
        clock.now += timedelta(seconds=290 if slow else 30)
    assert [f"{t:%m-%d}" for t in provider.seen] == ["01-08"]


def test_planned_repeat_that_never_ran_is_reported(
    sample_strategy_dict, tmp_path, monkeypatch
):
    rig = Rig(sample_strategy_dict, tmp_path)
    clock = Clock(monkeypatch, datetime(2025, 1, 10, 9, 35, tzinfo=ET))
    provider = _Provider(rig, monkeypatch, clock, None, pd.Timedelta(0))
    real = provider.bars
    provider.bars = lambda: real()[lambda df: df.index.strftime("%m-%d") != "01-09"]
    rig.tick(clock.now)
    rig.notifier.send_error_alert.assert_not_called()
    for minute in (5, 6):
        clock.now = clock.now.replace(hour=10, minute=minute)
        rig.tick(clock.now)
    assert provider.seen == []
    (alert,) = rig.notifier.send_error_alert.call_args_list
    assert rig.ticker in alert[0][0] and "no signal check" in alert[0][0]


def _regular_hours(index, step):
    """Only the bars of the regular session, as they are labelled by Alpaca."""
    first = "09:00" if step == pd.Timedelta(hours=1) else "09:30"
    return index[index.indexer_between_time(first, "15:59")]


def _run_sessions(rig, clock, days, seconds=30):
    """Every pass of the main loop from 09:30 to 16:00. Returns when a check
    asked for bars."""
    asked = []
    for day in days:
        clock.now = datetime.fromisoformat(f"{day}T09:30:02").replace(tzinfo=ET)
        rig.last_checks.clear()  # the main loop does this for a new day
        while clock.now.hour < 16:
            before = rig.engines[rig.ticker].generate_signal.call_count
            rig.tick(clock.now)
            if rig.engines[rig.ticker].generate_signal.call_count > before:
                asked.append(f"{clock.now:%d %H:%M}")
            clock.now += timedelta(seconds=seconds)
    return asked


@pytest.mark.parametrize("timeframe, freq", [("1Hour", "1h"), ("15Min", "15min")])
def test_last_bar_of_the_day_is_decided_on_at_the_next_open(
    sample_strategy_dict, tmp_path, monkeypatch, timeframe, freq
):
    """It was refused as old at the open, judged as a missed bar one bar later, and
    a BUY on it was lost."""
    rig = Rig(sample_strategy_dict, tmp_path, timeframe=timeframe)
    clock = Clock(monkeypatch, OPEN)
    provider = _Provider(rig, monkeypatch, clock, freq, pd.Timedelta(0))
    real = provider.bars
    provider.bars = lambda: real().loc[
        lambda df: _regular_hours(df.index, provider.step)
    ]
    asked = _run_sessions(rig, clock, ["2024-01-09", "2024-01-10"])
    second_day = [f"{t:%d %H:%M}" for t in provider.seen if t.day == 10]
    first = "09:00" if freq == "1h" else "09:30"
    last = "15:00" if freq == "1h" else "15:45"
    # Not before 09:35: until a stock trades, its price is yesterday's.
    assert asked[[a[:2] for a in asked].index("10")] == "10 09:35"
    assert provider.seen.count(pd.Timestamp(f"2024-01-09 {last}", tz=ET)) == 1
    assert second_day[0] == f"10 {first}"
    assert len(provider.seen) == len(set(provider.seen))
    rig.notifier.send_error_alert.assert_not_called()


@pytest.mark.parametrize("timeframe, freq", [("1Hour", "1h"), ("15Min", "15min")])
def test_restart_after_the_open_does_not_judge_the_last_bar_again(
    sample_strategy_dict, tmp_path, monkeypatch, timeframe, freq
):
    """Bought at the open and stopped out, the stock was bought again after a
    restart, on the same bar of the day before."""
    rig = Rig(sample_strategy_dict, tmp_path, timeframe=timeframe)
    clock = Clock(monkeypatch, OPEN)
    provider = _Provider(rig, monkeypatch, clock, freq, pd.Timedelta(0))
    real = provider.bars
    provider.bars = lambda: real().loc[
        lambda df: _regular_hours(df.index, provider.step)
    ]
    before = pd.Timestamp("2024-01-08 16:00", tz=ET) - 2 * provider.step
    key = main_module._strategy_key(rig.config)
    rig.state.set_judged_bar(rig.ticker, key, str(before))
    for start in (OPEN, OPEN.replace(minute=38)):
        rig.last_checks, clock.now = {}, start  # a new process
        while clock.now < start + timedelta(minutes=3):
            rig.tick(clock.now)
            clock.now += timedelta(seconds=30)
    assert [f"{t:%d}" for t in provider.seen] == ["08"]


@pytest.mark.parametrize("bar", ["garbage", "", "NaT", None, 5, "2024-01-09 11:00"])
def test_damaged_time_of_the_last_bar_does_not_stop_the_checks(
    sample_strategy_dict, tmp_path, monkeypatch, bar
):
    """It raised on every pass of the main loop, before the stops were checked."""
    rig = Rig(sample_strategy_dict, tmp_path, timeframe="15Min")
    clock = Clock(monkeypatch, OPEN)
    provider = _Provider(rig, monkeypatch, clock, "15min", pd.Timedelta(0))
    key = main_module._strategy_key(rig.config)
    rig.state.state["judged_bars"] = {rig.ticker: {"strategy": key, "bar": bar}}
    clock.now = OPEN.replace(hour=11, minute=0, second=3)
    rig.tick(clock.now)
    assert [f"{t:%H:%M}" for t in provider.seen] == ["10:45"]


@pytest.mark.parametrize(
    "restart, asked", [("10:20", []), ("11:20", ["11:20"]), ("11:59", ["11:59"])]
)
def test_restart_in_the_middle_of_a_bar_checks_only_what_is_new(
    sample_strategy_dict, tmp_path, monkeypatch, restart, asked
):
    """The bar of 09:00 was judged at 10:00. A bot that was off at 11:00 waited
    until 12:00 with the bar of 10:00."""
    rig = Rig(sample_strategy_dict, tmp_path, timeframe="1Hour")
    clock = Clock(monkeypatch, OPEN)
    provider = _Provider(rig, monkeypatch, clock, "1h", pd.Timedelta(0))
    clock.now = OPEN.replace(hour=10, minute=0, second=3)
    rig.tick(clock.now)
    assert [f"{t:%H:%M}" for t in provider.seen] == ["09:00"]
    hour, minute = map(int, restart.split(":"))
    clock.now = OPEN.replace(hour=hour, minute=minute, second=0)
    rig.last_checks = {}  # a new process
    checked = []
    while clock.now < OPEN.replace(hour=hour + 1, minute=0):
        before = len(provider.seen)
        rig.tick(clock.now)
        if len(provider.seen) > before:
            checked.append(f"{clock.now:%H:%M}")
        clock.now += timedelta(seconds=30)
    assert checked == asked
    assert [f"{t:%H:%M}" for t in provider.seen[1:]] == ["10:00"] * len(asked)


@pytest.mark.parametrize("timeframe, freq", [("1Day", None), ("15Min", "15min")])
def test_bar_that_was_judged_before_is_not_judged_again(
    sample_strategy_dict, tmp_path, monkeypatch, timeframe, freq
):
    """The newest bar never comes, so the bar before it is the last one. A BUY
    on it was carried out in the check before; the position may have been
    stopped out since."""
    rig = Rig(sample_strategy_dict, tmp_path, timeframe=timeframe)
    clock = Clock(monkeypatch, OPEN.replace(day=8))
    provider = _Provider(rig, monkeypatch, clock, freq, pd.Timedelta(0))
    real, gap = provider.bars, "2024-01-08" if freq is None else "2024-01-09 11:00"
    provider.bars = lambda: real()[
        lambda df: df.index != pd.Timestamp(gap, tz=ET)
    ]
    if freq is None:
        rig.tick(clock.now)  # Monday, on the bar of Friday
        clock.now, end = OPEN, OPEN.replace(minute=59)
        rig.done, rig.last_checks = set(), {}
    else:
        clock.now = OPEN.replace(hour=11, minute=0, second=3)
        rig.tick(clock.now)
        clock.now, end = OPEN.replace(hour=11, minute=15), OPEN.replace(hour=11, minute=29)
    assert len(provider.seen) == 1
    while clock.now < end:
        rig.tick(clock.now)
        clock.now += timedelta(seconds=30)
    assert len(provider.seen) == 1
    alerts = [c[0][0] for c in rig.notifier.send_error_alert.call_args_list]
    if freq is None:
        assert len(alerts) == 1 and "no new decision today" in alerts[0]
        assert rig.state.get_daily_eval_date(rig.ticker) == "2024-01-09"
    else:
        assert alerts == []


def test_last_attempt_for_a_bar_is_the_last_before_the_next_one(sample_strategy_dict):
    """Each 15-minute bar has its own attempts. A check that failed every time
    never reached its last attempt, which leaves out what cannot be judged, so
    the strategy stopped deciding for good."""
    sample_strategy_dict["timeframe"] = "15Min"
    config = StrategySchema(**sample_strategy_dict)
    at = OPEN.replace(hour=10, minute=0, second=5)
    attempts = [at]
    while due := main_module._next_check_attempt(config, attempts[-1], len(attempts) - 1):
        attempts.append(due)
    assert [f"{a:%H:%M}" for a in attempts] == ["10:00", "10:02", "10:06", "10:14"]


@pytest.mark.parametrize(
    "timeframe, late, failures",
    [("15Min", 0, 1), ("15Min", 4, 1), ("1Hour", 4, 2), ("1Day", 2, 1)],
)
def test_waiting_for_a_late_bar_does_not_use_up_the_attempts(
    sample_strategy_dict, tmp_path, monkeypatch, timeframe, late, failures
):
    sample_strategy_dict["timeframe"] = timeframe
    config = StrategySchema(**sample_strategy_dict)
    state = BotState(str(tmp_path / "state.json"))
    checks, now = {}, OPEN
    for late_bar in [True] * late + [False] * failures:
        due = main_module._schedule_check_retry(config, now, checks, state, late_bar)
        assert due is not None and due > now
        now = due


def test_first_attempt_just_before_the_next_bar_keeps_a_missed_exit(
    sample_strategy_dict, tmp_path, monkeypatch
):
    """After a restart a minute before the next bar, one failed request made the
    bot give up the exit on a bar it had missed."""
    rig = Rig(sample_strategy_dict, tmp_path, timeframe="15Min")
    clock = Clock(monkeypatch, OPEN)
    provider = _Provider(rig, monkeypatch, clock, "15min", pd.Timedelta(0))
    exit_bar = pd.Timestamp("2024-01-09 10:15", tz=ET)

    def decide(df, **_):
        signal = "SELL" if df.index[-1] == exit_bar else "HOLD"
        return {"signal": signal, "reason": "x", "confidence": 1.0}

    rig.engines[rig.ticker].generate_signal.side_effect = decide
    key = main_module._strategy_key(rig.config)
    rig.state.set_judged_bar(rig.ticker, key, str(exit_bar - 2 * provider.step))
    position = rig.state.state["open_positions"][rig.ticker]
    position["opened_at"] = "2024-01-02T09:35:00-05:00"
    real, calls = rig.market_data.get_latest_bars, []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:  # the history of the missed bars
            raise ConnectionError("down")
        return real(*args, **kwargs)

    rig.market_data.get_latest_bars = flaky
    clock.now = OPEN.replace(hour=10, minute=59, second=5)
    while clock.now < OPEN.replace(hour=11, minute=10) and not rig.orders_sent:
        rig.tick(clock.now)
        clock.now += timedelta(seconds=30)
    assert rig.orders_sent == 1


def test_very_first_intraday_check_uses_the_last_bar_of_yesterday(
    sample_strategy_dict, tmp_path, monkeypatch
):
    rig = Rig(sample_strategy_dict, tmp_path, timeframe="15Min")
    clock = Clock(monkeypatch, OPEN)
    provider = _Provider(rig, monkeypatch, clock, "15min", pd.Timedelta(0))
    real = provider.bars
    provider.bars = lambda: real().loc[
        lambda df: _regular_hours(df.index, provider.step)
    ]
    clock.now = OPEN.replace(minute=30, second=2)
    while clock.now < OPEN.replace(minute=44):
        rig.tick(clock.now)
        clock.now += timedelta(seconds=30)
    assert [f"{t:%d %H:%M}" for t in provider.seen] == ["08 15:45"]
