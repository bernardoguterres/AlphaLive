"""A signal check that fails must be repeated in the same session.

Many exits signal on a single bar. If one failed request ends the check for the
day, the exit is lost and the position stays open.
"""

import threading
from datetime import datetime, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from alphalive import main as main_module
from alphalive.execution.risk_manager import GlobalRiskManager
from alphalive.state import BotState
from alphalive.strategy.signal_engine import SignalEngine
from alphalive.strategy_schema import StrategySchema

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
        self.orders.execute_signal.side_effect = self._execute
        self.outcomes = []
        self.notifier = Mock()
        self.done, self.last_checks = set(), {}

    def _execute(self, **_):
        outcome = self.outcomes.pop(0) if self.outcomes else SOLD
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is SOLD:
            self.state.record_position_close(self.ticker)
        return outcome

    def tick(self, now):
        main_module._check_signal_for_strategy(
            self.config,
            now,
            self.done,
            self.last_checks,
            self.market_data,
            self.engines,
            {self.ticker: self.orders},
            None,
            self.broker,
            self.notifier,
            GlobalRiskManager(),
            self.state,
        )

    def morning(self):
        for minute in range(25):
            self.tick(OPEN + timedelta(minutes=minute))

    @property
    def orders_sent(self):
        return self.orders.execute_signal.call_count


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


def test_sell_that_keeps_failing_is_bounded_and_reported(
    sample_strategy_dict, tmp_path
):
    rig = Rig(sample_strategy_dict, tmp_path)
    rig.outcomes = [REFUSED] * 99
    rig.morning()
    assert rig.orders_sent == 5
    last_alert = rig.notifier.send_error_alert.call_args[0][0]
    assert "position is still open" in last_alert
    # Not a completed evaluation: a restart may try again.
    assert rig.state.get_daily_eval_date(rig.ticker) is None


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
