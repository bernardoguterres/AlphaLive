"""
Tests for alphalive.main helper functions.

main.py's main() function is a 24/7 orchestration loop that can't be run
end-to-end in a test. Instead this covers the extracted, individually
testable units: signal-check gating, EOD stat computation, startup
messaging/warmup, per-strategy signal checking, exit-condition checks,
and position reconciliation - all with the broker/notifier/order-manager
mocked out. No real network or Alpaca calls are made.
"""

import time
from datetime import datetime
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from alphalive import main as main_module
from alphalive.data.market_data import DataStaleError

ET = ZoneInfo("America/New_York")


# ---------------------------------------------------------------------------
# should_run_signal_check()
# ---------------------------------------------------------------------------


def test_should_run_signal_check_1day_always_false():
    assert main_module.should_run_signal_check("1Day", 0) is False


@patch("alphalive.main.datetime")
def test_should_run_signal_check_15min_at_boundary_and_elapsed(mock_dt):
    mock_dt.now.return_value = datetime(2024, 1, 2, 10, 15, tzinfo=ET)
    last_check = time.time() - (16 * 60)  # 16 minutes ago
    assert main_module.should_run_signal_check("15Min", last_check) is True


# ---------------------------------------------------------------------------
# _compute_daily_stats()
# ---------------------------------------------------------------------------


def test_compute_daily_stats_sell_without_matching_buy_ignored():
    orders = [
        {
            "ticker": "AAPL",
            "side": "SELL",
            "qty": 10,
            "price": 110.0,
            "timestamp": "2024-01-02T10:00:00",
        },
    ]
    stats = main_module._compute_daily_stats(
        orders, start_equity=100000.0, end_equity=100000.0
    )
    assert stats["win_rate"] == 0.0


# ---------------------------------------------------------------------------
# _send_eod_summary()
# ---------------------------------------------------------------------------


def test_daily_summary_counts_stops_and_survives_a_restart(tmp_path, monkeypatch):
    """A day whose only trade was a stop-loss was reported as "Trades: 0", and
    the win rate covered every day since the last restart."""
    from alphalive.state import BotState

    path = str(tmp_path / "state.json")
    clock = Mock(wraps=datetime)
    monkeypatch.setattr("alphalive.state.datetime", clock)
    monkeypatch.setattr(main_module, "datetime", clock)

    def trade(state, ticker, side, price):
        intent = state.create_submission_intent(ticker, side, 10, "market", "s")
        state.update_submission_intent(intent["intent_id"], status="submitted")
        state.apply_intent_fill_progress(intent["intent_id"], 10, price)
        state.update_submission_intent(intent["intent_id"], status="filled")

    def summary():
        broker, notifier = Mock(), Mock()
        broker.get_account.return_value = Mock(equity=990.0)
        state = BotState(path)
        main_module._send_eod_summary({}, broker, 1000.0, notifier, state)
        state.close()
        return notifier.send_daily_summary.call_args[0][0]

    clock.now.side_effect = lambda tz=None: datetime(2024, 6, 24, 10, tzinfo=ET)
    state = BotState(path)
    trade(state, "AAPL", "BUY", 100.0)
    trade(state, "MSFT", "BUY", 100.0)
    trade(state, "MSFT", "SELL", 101.0)
    state.close()
    assert (summary()["trades"], summary()["win_rate"]) == (3, 100.0)

    clock.now.side_effect = lambda tz=None: datetime(2024, 6, 25, 10, tzinfo=ET)
    state = BotState(path)
    trade(state, "AAPL", "CLOSE", 97.0)
    state.create_submission_intent("NVDA", "BUY", 10, "market", "s")
    state.close()
    report = summary()
    assert (report["trades"], report["win_rate"], report["pnl"]) == (1, 0.0, -10.0)


def test_close_ordered_overnight_counts_on_the_day_it_is_filled(tmp_path, monkeypatch):
    """/close_all after the close: the order belongs to the next session, and was
    in neither day's summary."""
    from alphalive.state import BotState

    clock = Mock(wraps=datetime)
    monkeypatch.setattr("alphalive.state.datetime", clock)
    monkeypatch.setattr(main_module, "datetime", clock)
    state = BotState(str(tmp_path / "state.json"))
    state.record_position_open("AAPL", 10, 100.0)
    clock.now.side_effect = lambda tz=None: datetime(2024, 6, 24, 18, 30, tzinfo=ET)
    intent = state.create_submission_intent("AAPL", "CLOSE", 10, "market", "s")
    assert main_module._daily_figures(state, 1000.0, 1000.0)["trades"] == 0
    clock.now.side_effect = lambda tz=None: datetime(2024, 6, 25, 9, 30, tzinfo=ET)
    state.apply_intent_fill_progress(intent["intent_id"], 10, 110.0)
    figures = main_module._daily_figures(state, 1000.0, 1100.0)
    assert (figures["trades"], figures["win_rate"]) == (1, 100.0)


# ---------------------------------------------------------------------------
# _run_startup_warmup()
# ---------------------------------------------------------------------------


def test_run_startup_warmup_success_single_strategy(sample_strategy_config):
    market_data = Mock()
    df = pd.DataFrame({"close": [1, 2, 3]})
    market_data.get_latest_bars.return_value = df

    signal_engine = Mock()
    signal_engine.generate_signal.return_value = {
        "warmup_complete": True,
        "signal": "HOLD",
        "confidence": 0.5,
    }
    signal_engine_map = {sample_strategy_config.ticker: signal_engine}
    notifier = Mock()

    main_module._run_startup_warmup(
        [sample_strategy_config], market_data, signal_engine_map, notifier
    )

    notifier.send_message.assert_called_once()
    notifier.send_alert.assert_not_called()
    notifier.send_error_alert.assert_not_called()


def test_run_startup_warmup_data_stale_exits(sample_strategy_config):
    market_data = Mock()
    market_data.get_latest_bars.side_effect = DataStaleError("stale data")
    signal_engine_map = {sample_strategy_config.ticker: Mock()}
    notifier = Mock()

    with pytest.raises(SystemExit) as exc_info:
        main_module._run_startup_warmup(
            [sample_strategy_config], market_data, signal_engine_map, notifier
        )

    assert exc_info.value.code == 1
    notifier.send_error_alert.assert_called_once()


def test_run_startup_warmup_generic_error_continues(sample_strategy_config):
    market_data = Mock()
    market_data.get_latest_bars.side_effect = RuntimeError("boom")
    signal_engine_map = {sample_strategy_config.ticker: Mock()}
    notifier = Mock()

    # Should not raise - errors other than DataStaleError are logged & alerted.
    main_module._run_startup_warmup(
        [sample_strategy_config], market_data, signal_engine_map, notifier
    )

    notifier.send_error_alert.assert_called_once()


# ---------------------------------------------------------------------------
# _check_signal_for_strategy()
# ---------------------------------------------------------------------------


def _make_ohlcv_df(n=5, base=100.0):
    rows = []
    for i in range(n):
        price = base + i
        rows.append(
            {
                "open": price,
                "high": price + 1,
                "low": price - 1,
                "close": price + 0.5,
                "volume": 1000,
            }
        )
    # Bars from Alpaca always carry their time.
    days = pd.bdate_range(end="2023-12-29", periods=n, tz=ET)
    return pd.DataFrame(rows, index=days)


def test_check_signal_for_strategy_1day_skips_outside_window(sample_strategy_config):
    now_et = datetime(2024, 1, 2, 9, 0, tzinfo=ET)  # before 9:35
    morning_checks_done = set()
    last_signal_check_map = {}
    market_data = Mock()

    main_module._check_signal_for_strategy(
        sample_strategy_config,
        now_et,
        morning_checks_done,
        last_signal_check_map,
        market_data,
        {},
        {},
        None,
        Mock(),
        Mock(),
        main_module.GlobalRiskManager(),
        Mock(),
    )

    market_data.get_latest_bars.assert_not_called()
    assert sample_strategy_config.ticker not in morning_checks_done


# ---------------------------------------------------------------------------
# Weekly scheduling (2026-09-11 pass 2): a 1Week strategy evaluates once per
# ISO calendar week, gated by BotState.get_weekly_eval_key /
# mark_weekly_eval_done - not once per trading day like 1Day.
# ---------------------------------------------------------------------------


def _order_manager():
    """An unset timeout is a Mock. Waiting on that fails, but only when the
    worker has not finished yet."""
    return Mock(risk=Mock(signal_timeout_seconds=5))


def _weekly_check(
    weekly_config,
    now_et,
    bot_state,
    morning_checks_done=None,
    signal_engine=None,
    market_data=None,
):
    if morning_checks_done is None:
        morning_checks_done = set()
    if market_data is None:
        market_data = Mock()
        market_data.get_latest_bars.return_value = _make_ohlcv_df()
    if signal_engine is None:
        signal_engine = Mock()
        signal_engine.generate_signal.return_value = {
            "signal": "HOLD",
            "reason": "n/a",
            "confidence": 0.5,
        }
        # get_state() must return a real (JSON-serializable) dict - an
        # unconfigured Mock().get_state() returns another Mock, which
        # bot_state.save_engine_state() would durably store and every
        # subsequent BotState.save() call would then fail to serialize.
        signal_engine.get_state.return_value = {}

    main_module._check_signal_for_strategy(
        weekly_config,
        now_et,
        morning_checks_done,
        {},
        market_data,
        {weekly_config.ticker: signal_engine},
        {weekly_config.ticker: _order_manager()},
        None,
        Mock(),
        Mock(),
        main_module.GlobalRiskManager(),
        bot_state,
    )
    return morning_checks_done, market_data


def test_weekly_strategy_never_evaluates_twice_same_week(
    sample_strategy_config, real_bot_state
):
    weekly_config = sample_strategy_config.model_copy(update={"timeframe": "1Week"})
    monday = datetime(2024, 1, 8, 9, 40, tzinfo=ET)
    _weekly_check(weekly_config, monday, real_bot_state)

    # Same week, later in the day / next loop tick.
    later_monday = datetime(2024, 1, 8, 9, 55, tzinfo=ET)
    _, market_data2 = _weekly_check(weekly_config, later_monday, real_bot_state)
    market_data2.get_latest_bars.assert_not_called()

    # Restart later in the SAME week (fresh in-memory morning_checks_done,
    # but BotState is durable) - Wednesday, must NOT re-evaluate.
    wednesday = datetime(2024, 1, 10, 9, 40, tzinfo=ET)
    _, market_data3 = _weekly_check(
        weekly_config, wednesday, real_bot_state, morning_checks_done=set()
    )
    market_data3.get_latest_bars.assert_not_called()


def test_concurrent_scheduler_ticks_cannot_evaluate_same_strategy_week_twice(
    sample_strategy_config, real_bot_state
):
    """try_begin_weekly_eval is the atomic claim primitive - even if two
    "ticks" call it for the exact same (ticker, week_key) without either
    having finished yet, only one may claim it."""
    weekly_config = sample_strategy_config.model_copy(update={"timeframe": "1Week"})
    week_key = "2024-W02"

    first_claim = real_bot_state.try_begin_weekly_eval(weekly_config.ticker, week_key)
    second_claim = real_bot_state.try_begin_weekly_eval(weekly_config.ticker, week_key)

    assert first_claim is True
    assert second_claim is False

    # After releasing, a fresh claim for the same week is still refused
    # once it's been marked done - end_weekly_eval alone doesn't un-do a
    # completion.
    real_bot_state.end_weekly_eval(weekly_config.ticker, week_key)
    real_bot_state.mark_weekly_eval_done(weekly_config.ticker, week_key)
    assert real_bot_state.try_begin_weekly_eval(weekly_config.ticker, week_key) is False


def test_daily_check_not_repeated_after_restart_same_day(
    sample_strategy_config, tmp_path
):
    """A restart inside 09:35-09:59 ET (fresh in-memory set, state reloaded
    from disk) must not re-run a completed 1Day evaluation; the next day
    evaluates normally."""
    from alphalive.state import BotState

    state_path = str(tmp_path / "daily_state.json")
    first_run = BotState(state_file=state_path)
    _, market_data = _weekly_check(
        sample_strategy_config, datetime(2024, 1, 8, 9, 36, tzinfo=ET), first_run
    )
    market_data.get_latest_bars.assert_called_once()
    first_run.close()

    restarted = BotState(state_file=state_path)
    assert restarted.get_daily_eval_date(sample_strategy_config.ticker) == "2024-01-08"
    done, market_data = _weekly_check(
        sample_strategy_config, datetime(2024, 1, 8, 9, 50, tzinfo=ET), restarted
    )
    market_data.get_latest_bars.assert_not_called()
    assert sample_strategy_config.ticker in done

    _, market_data = _weekly_check(
        sample_strategy_config, datetime(2024, 1, 9, 9, 36, tzinfo=ET), restarted
    )
    market_data.get_latest_bars.assert_called_once()
    assert restarted.get_daily_eval_date(sample_strategy_config.ticker) == "2024-01-09"


def test_weekly_persistence_failure_halts_trading_and_alerts(
    sample_strategy_config, real_bot_state, monkeypatch
):
    """Objective 3: a failed weekly-key persistence write must halt further
    automatic evaluation (TRADING_PAUSED) and surface an alert - not just
    rely on same-process in-memory protection."""
    weekly_config = sample_strategy_config.model_copy(update={"timeframe": "1Week"})
    monday = datetime(2024, 1, 8, 9, 40, tzinfo=ET)
    notifier = Mock()
    market_data = Mock()
    market_data.get_latest_bars.return_value = _make_ohlcv_df()
    signal_engine = Mock()
    signal_engine.get_state.return_value = {}
    signal_engine.generate_signal.return_value = {
        "signal": "HOLD",
        "reason": "n/a",
        "confidence": 0.5,
    }

    with patch.dict("os.environ", {}, clear=False):
        with patch("os.replace", side_effect=OSError("disk full")):
            main_module._check_signal_for_strategy(
                weekly_config,
                monday,
                set(),
                {},
                market_data,
                {weekly_config.ticker: signal_engine},
                {weekly_config.ticker: _order_manager()},
                None,
                Mock(),
                notifier,
                main_module.GlobalRiskManager(),
                real_bot_state,
            )
        import os as os_module

        assert os_module.environ.get("TRADING_PAUSED") == "true"

    notifier.send_error_alert.assert_called()
    alert_text = notifier.send_error_alert.call_args[0][0]
    assert "weekly evaluation marker" in alert_text.lower()


@pytest.fixture
def real_bot_state(tmp_path):
    from alphalive.state import BotState

    return BotState(state_file=str(tmp_path / "weekly_state.json"))


def test_check_signal_for_strategy_corporate_action_detected(sample_strategy_config):
    now_et = datetime(2024, 1, 2, 9, 40, tzinfo=ET)
    df = pd.DataFrame(
        {
            "open": [100.0, 130.0],
            "high": [101.0, 131.0],
            "low": [99.0, 129.0],
            "close": [100.5, 130.5],
            "volume": [1000, 1000],
        }
    )
    market_data = Mock()
    market_data.get_latest_bars.return_value = df
    signal_engine_map = {sample_strategy_config.ticker: Mock()}
    notifier = Mock()
    morning_checks_done = set()

    main_module._check_signal_for_strategy(
        sample_strategy_config,
        now_et,
        morning_checks_done,
        {},
        market_data,
        signal_engine_map,
        {},
        None,
        Mock(),
        notifier,
        main_module.GlobalRiskManager(),
        Mock(),
    )

    notifier.send_alert.assert_called_once()
    assert "CORPORATE ACTION" in notifier.send_alert.call_args[0][0]
    assert sample_strategy_config.ticker in morning_checks_done
    signal_engine_map[sample_strategy_config.ticker].generate_signal.assert_not_called()


def test_check_signal_for_strategy_data_stale_error(sample_strategy_config):
    now_et = datetime(2024, 1, 2, 9, 40, tzinfo=ET)
    market_data = Mock()
    market_data.get_latest_bars.side_effect = DataStaleError("stale")
    notifier = Mock()
    morning_checks_done = set()

    main_module._check_signal_for_strategy(
        sample_strategy_config,
        now_et,
        morning_checks_done,
        {},
        market_data,
        {},
        {},
        None,
        Mock(),
        notifier,
        main_module.GlobalRiskManager(),
        Mock(),
    )

    notifier.send_error_alert.assert_called_once()
    assert sample_strategy_config.ticker in morning_checks_done


# ---------------------------------------------------------------------------
# _run_exit_checks()
# ---------------------------------------------------------------------------


def _mock_position(
    symbol="AAPL", qty=10.0, side="long", avg_entry=100.0, current=105.0
):
    pos = Mock()
    pos.symbol = symbol
    pos.qty = qty
    pos.side = side
    pos.avg_entry_price = avg_entry
    pos.current_price = current
    return pos


    # No order manager for AAPL registered -> loop should skip without error


def test_run_exit_checks_exit_fires_and_closes_position():
    pos = _mock_position()
    broker = Mock()
    broker.get_all_positions.return_value = [pos]
    market_data = Mock()
    market_data.get_current_price.return_value = 105.0

    order_manager = Mock()
    order_manager.config.risk.commission_per_trade = 0.0
    order_manager.check_exits.return_value = [
        {"ticker": "AAPL", "reason": "stop_loss", "current_price": 105.0}
    ]
    order_manager.close_position.return_value = {"status": "success"}
    order_manager_map = {"AAPL": order_manager}

    bot_state = Mock()
    bot_state.get_position_high.return_value = 110.0
    app_config = Mock(dry_run=False)
    notifier = Mock()

    main_module._run_exit_checks(
        broker,
        market_data,
        order_manager_map,
        bot_state,
        app_config,
        notifier,
        main_module.GlobalRiskManager(),
    )

    order_manager.close_position.assert_called_once_with(
        ticker="AAPL", reason="stop_loss"
    )
    bot_state.clear_position_high.assert_called_once_with("AAPL")
    assert "Position closed by risk exit" in notifier.send_alert.call_args[0][0]
    # P&L is booked from the broker's fill report, never here.
    order_manager.risk.record_trade.assert_not_called()
    bot_state.add_daily_pnl.assert_not_called()


def test_run_exit_checks_dry_run_skips_close():
    pos = _mock_position()
    broker = Mock()
    broker.get_all_positions.return_value = [pos]
    market_data = Mock()
    market_data.get_current_price.return_value = 105.0

    order_manager = Mock()
    order_manager.check_exits.return_value = [
        {"ticker": "AAPL", "reason": "stop_loss", "current_price": 105.0}
    ]
    order_manager_map = {"AAPL": order_manager}

    bot_state = Mock()
    bot_state.get_position_high.return_value = 110.0
    app_config = Mock(dry_run=True)
    notifier = Mock()

    main_module._run_exit_checks(
        broker,
        market_data,
        order_manager_map,
        bot_state,
        app_config,
        notifier,
        main_module.GlobalRiskManager(),
    )

    order_manager.close_position.assert_not_called()


def test_run_exit_checks_price_fetch_failure_falls_back_to_position_price():
    pos = _mock_position()
    broker = Mock()
    broker.get_all_positions.return_value = [pos]
    market_data = Mock()
    market_data.get_current_price.side_effect = RuntimeError("no data")

    order_manager = Mock()
    order_manager.check_exits.return_value = []
    order_manager_map = {"AAPL": order_manager}

    bot_state = Mock()
    bot_state.get_position_high.return_value = None
    app_config = Mock(dry_run=False)
    notifier = Mock()

    main_module._run_exit_checks(
        broker,
        market_data,
        order_manager_map,
        bot_state,
        app_config,
        notifier,
        main_module.GlobalRiskManager(),
    )

    # check_exits still called with the fallback price map
    order_manager.check_exits.assert_called_once()
    _, current_prices = order_manager.check_exits.call_args[0]
    assert current_prices["AAPL"] == pos.current_price


def test_run_exit_checks_broker_error_caught_and_alerted():
    broker = Mock()
    broker.get_all_positions.side_effect = RuntimeError("broker down")
    market_data = Mock()
    bot_state = Mock()
    app_config = Mock(dry_run=False)
    notifier = Mock()

    # Should not raise
    main_module._run_exit_checks(
        broker,
        market_data,
        {},
        bot_state,
        app_config,
        notifier,
        main_module.GlobalRiskManager(),
    )

    notifier.send_error_alert.assert_called_once()


# ---------------------------------------------------------------------------
# _record_broker_call()
# ---------------------------------------------------------------------------


def test_record_broker_call_success_resets_and_exits_degraded_mode():
    order_manager_map = {"AAPL": Mock(), "MSFT": Mock()}

    main_module._record_broker_call(order_manager_map, success=True)

    for om in order_manager_map.values():
        om.risk.record_broker_success.assert_called_once()
        om.risk.exit_degraded_mode.assert_called_once()
        om.risk.record_broker_failure.assert_not_called()


# ---------------------------------------------------------------------------
# _run_position_reconciliation()
# ---------------------------------------------------------------------------


def _mock_bot_state(ledger=None, open_intents=None):
    bot_state = Mock()
    bot_state.get_open_positions.return_value = ledger or {}
    bot_state.list_open_intents.return_value = open_intents or []
    return bot_state


@pytest.mark.parametrize("in_flight,halted", [(True, False), (False, True)])
def test_reconciliation_skips_ticker_with_order_in_flight(in_flight, halted):
    """Regression (2026-10 review): the ledger moves only on confirmed fills,
    so a fill landing between the intent sync and this check (ledger 10,
    broker 13) looked like drift and auto-halted entries. A ticker with a
    working order is now left to intent reconciliation."""
    broker = Mock()
    broker.get_all_positions.return_value = [_mock_position(qty=13.0)]
    bot_state = _mock_bot_state(
        {"AAPL": {"qty": 10, "entry_price": 150.0}},
        open_intents=(
            [{"ticker": "AAPL", "status": "partially_filled"}] if in_flight else []
        ),
    )
    om = Mock()
    order_manager_map = {"AAPL": om}
    app_config = Mock(trading_paused=False)
    with patch.dict("os.environ", {}, clear=False):
        main_module._run_position_reconciliation(
            broker, order_manager_map, app_config, Mock(), bot_state
        )
    om.sync_open_intents.assert_called_once()
    assert app_config.trading_paused is halted


def test_run_position_reconciliation_alpaca_only_drift_pauses_trading():
    """Broker has a position the ledger never recorded - the first drift branch."""
    pos = _mock_position()
    broker = Mock()
    broker.get_all_positions.return_value = [pos]

    bot_state = _mock_bot_state({})
    order_manager_map = {"AAPL": Mock()}
    app_config = Mock(trading_paused=False)
    notifier = Mock()

    with patch.dict("os.environ", {}, clear=False):
        main_module._run_position_reconciliation(
            broker, order_manager_map, app_config, notifier, bot_state
        )

    assert app_config.trading_paused is True
    assert notifier.send_alert.call_count == 2  # per-ticker alert + halt alert


def test_run_position_reconciliation_internal_only_drift_pauses_trading():
    """Ledger tracks a position the broker no longer shows - the second drift branch."""
    broker = Mock()
    broker.get_all_positions.return_value = []

    bot_state = _mock_bot_state({"AAPL": {"qty": 10, "entry_price": 150.0}})
    order_manager_map = {"AAPL": Mock()}
    app_config = Mock(trading_paused=False)
    notifier = Mock()

    with patch.dict("os.environ", {}, clear=False):
        main_module._run_position_reconciliation(
            broker, order_manager_map, app_config, notifier, bot_state
        )

    assert app_config.trading_paused is True


def test_run_position_reconciliation_broker_error_caught():
    broker = Mock()
    broker.get_all_positions.side_effect = RuntimeError("boom")
    app_config = Mock(trading_paused=False)
    notifier = Mock()

    # Should not raise
    main_module._run_position_reconciliation(
        broker, {}, app_config, notifier, _mock_bot_state()
    )

    notifier.send_alert.assert_not_called()


def test_run_position_reconciliation_qty_mismatch_pauses_trading():
    """Objective 7: broker and ledger both know about the ticker, but the
    quantities disagree (e.g. a partial fill or manual trade outside the
    bot). Presence-only drift checks previously missed this entirely."""
    pos = _mock_position(qty=15.0)  # broker shows 15 shares
    broker = Mock()
    broker.get_all_positions.return_value = [pos]

    bot_state = _mock_bot_state(
        {"AAPL": {"qty": 10, "entry_price": 150.0}}
    )  # ledger: 10
    order_manager_map = {"AAPL": Mock()}
    app_config = Mock(trading_paused=False)
    notifier = Mock()

    with patch.dict("os.environ", {}, clear=False):
        main_module._run_position_reconciliation(
            broker, order_manager_map, app_config, notifier, bot_state
        )

    assert app_config.trading_paused is True
    assert notifier.send_alert.called
    first_alert_text = notifier.send_alert.call_args_list[0][0][0]
    assert "AAPL" in first_alert_text
    assert "mismatch" in first_alert_text.lower()


def test_reconcile_open_submission_intents_missing_order_manager_is_skipped():
    intent = {
        "intent_id": "i3",
        "ticker": "DELISTED",
        "side": "BUY",
        "client_order_id": "x",
        "status": "prepared",
    }
    bot_state = Mock()
    bot_state.list_open_intents.return_value = [intent]
    notifier = Mock()

    # Should not raise even though no OrderManager exists for this ticker.
    main_module._reconcile_open_submission_intents({}, bot_state, notifier)
    notifier.send_alert.assert_not_called()


# ---------------------------------------------------------------------------
# _sync_position_ledger()
# ---------------------------------------------------------------------------


def test_sync_position_ledger_broker_error_skips_quietly():
    broker = Mock()
    broker.get_all_positions.side_effect = RuntimeError("boom")
    bot_state = _mock_bot_state()
    notifier = Mock()

    # Should not raise, should not touch the ledger
    main_module._sync_position_ledger(broker, bot_state, notifier)

    bot_state.record_position_open.assert_not_called()
    bot_state.record_position_close.assert_not_called()


# ---------------------------------------------------------------------------
# Ledger updates from the signal path
# ---------------------------------------------------------------------------


def _run_signal_check_with_result(
    sample_strategy_config, signal, exec_result, dry_run=False
):
    now_et = datetime(2024, 1, 2, 9, 40, tzinfo=ET)
    market_data = Mock()
    market_data.get_latest_bars.return_value = _make_ohlcv_df()
    market_data.get_current_price.return_value = 150.0

    signal_engine = Mock()
    signal_engine.generate_signal.return_value = {
        "signal": signal,
        "confidence": 0.8,
        "reason": "test",
    }
    order_manager = _order_manager()
    order_manager.dry_run = dry_run
    order_manager.execute_signal.return_value = exec_result

    broker = Mock()
    broker.get_account.return_value = Mock(equity=100000.0)
    broker.get_all_positions.return_value = []
    bot_state = Mock()

    main_module._check_signal_for_strategy(
        sample_strategy_config,
        now_et,
        set(),
        {},
        market_data,
        {sample_strategy_config.ticker: signal_engine},
        {sample_strategy_config.ticker: order_manager},
        None,
        broker,
        Mock(),
        main_module.GlobalRiskManager(),
        bot_state,
    )
    return bot_state


def test_blocked_trade_does_not_touch_ledger(sample_strategy_config):
    bot_state = _run_signal_check_with_result(
        sample_strategy_config,
        "BUY",
        {"status": "blocked", "reason": "risk limit"},
    )
    bot_state.record_position_open.assert_not_called()


# ---------------------------------------------------------------------------
# _restore_engine_states()
# ---------------------------------------------------------------------------


def _restore_setup(sample_strategy_config, ledger=None, saved=None, position_high=None):
    engine = Mock()
    engine.get_state.return_value = {
        "in_position": True,
        "entry_price": 1.0,
        "peak_price": 1.0,
    }
    bot_state = Mock()
    bot_state.get_open_positions.return_value = ledger or {}
    bot_state.get_engine_state.return_value = saved
    bot_state.get_position_high.return_value = position_high
    main_module._restore_engine_states(
        [sample_strategy_config], {sample_strategy_config.ticker: engine}, bot_state
    )
    return engine, bot_state


def test_restore_engine_states_no_ledger_position_forces_flat(sample_strategy_config):
    """Saved in-position state with no ledger position (closed while bot was
    down) must be sanitized to flat - but position-free bookkeeping (vwap
    cooldown counters) survives the restart."""
    engine, bot_state = _restore_setup(
        sample_strategy_config,
        ledger={},
        saved={
            "in_position": True,
            "entry_price": 150.0,
            "peak_price": 160.0,
            "vwap_position": 0,
            "vwap_bars_since_signal": 2,
        },
    )
    restored = engine.restore_state.call_args[0][0]
    assert restored["in_position"] is False
    assert restored["entry_price"] == 0.0
    assert restored["vwap_bars_since_signal"] == 2  # bookkeeping preserved
    bot_state.save_engine_state.assert_called_once()


def test_restore_engine_states_drops_a_shadow_without_a_position(
    sample_strategy_config,
):
    """Earlier versions could save this after a restart. The next BUY, if it
    was blocked, then stayed in the engine as a position nobody holds."""
    engine, _ = _restore_setup(
        sample_strategy_config,
        ledger={},
        saved={"in_position": False, "shadow_position": True, "vwap_position": 0},
    )
    assert engine.restore_state.call_args[0][0]["shadow_position"] is False


def test_restore_engine_states_vwap_long_without_ledger_reset(sample_strategy_config):
    """vwap_position=1 implies a long the broker doesn't have."""
    engine, _ = _restore_setup(
        sample_strategy_config,
        ledger={},
        saved={"in_position": False, "vwap_position": 1, "vwap_bars_since_signal": 5},
    )
    restored = engine.restore_state.call_args[0][0]
    assert restored["vwap_position"] == 0


def test_restore_engine_states_ledger_and_saved_state_restores(sample_strategy_config):
    ticker = sample_strategy_config.ticker
    saved = {"in_position": True, "entry_price": 150.0, "peak_price": 172.0}
    engine, bot_state = _restore_setup(
        sample_strategy_config,
        ledger={ticker: {"qty": 10, "entry_price": 150.0}},
        saved=saved,
    )
    engine.restore_state.assert_called_once_with(saved)
    bot_state.save_engine_state.assert_called_once()


# ---------------------------------------------------------------------------
# _build_screener() / _run_monthly_screener()
# ---------------------------------------------------------------------------


def test_build_screener_parses_universe(monkeypatch):
    monkeypatch.setenv("SCREENER_UNIVERSE", "aapl, msft ,NVDA,")
    monkeypatch.setenv("SCREENER_TOP_N", "7")
    screener = main_module._build_screener()
    assert screener.universe == ["AAPL", "MSFT", "NVDA"]
    assert screener.top_n == 7


def _screener_candidate(ticker="AAPL"):
    c = Mock()
    c.ticker = ticker
    c.combined_rank = 3
    c.earnings_yield = 0.05
    c.return_on_capital = 0.30
    return c


def test_run_monthly_screener_runs_once_per_month():
    screener = Mock()
    screener.run.return_value = [_screener_candidate()]
    bot_state = Mock()
    bot_state.get_last_screener_month.return_value = None
    notifier = Mock()
    now_et = datetime(2026, 7, 15, 10, 0, tzinfo=ET)  # mid-month: still runs

    main_module._run_monthly_screener(screener, bot_state, notifier, now_et)

    screener.run.assert_called_once()
    bot_state.set_last_screener_month.assert_called_once_with("2026-07")
    notifier.send_message.assert_called_once()


def test_run_monthly_screener_skips_same_month():
    screener = Mock()
    bot_state = Mock()
    bot_state.get_last_screener_month.return_value = "2026-07"
    now_et = datetime(2026, 7, 15, 10, 0, tzinfo=ET)

    main_module._run_monthly_screener(screener, bot_state, Mock(), now_et)

    screener.run.assert_not_called()


def test_run_monthly_screener_failure_alerts_and_skips_month():
    """A failed run must alert and NOT retry every 30s for the rest of the
    month - the month is recorded before the attempt."""
    screener = Mock()
    screener.run.side_effect = RuntimeError("yfinance down")
    bot_state = Mock()
    bot_state.get_last_screener_month.return_value = None
    notifier = Mock()
    now_et = datetime(2026, 8, 1, 9, 0, tzinfo=ET)

    main_module._run_monthly_screener(screener, bot_state, notifier, now_et)  # no raise

    bot_state.set_last_screener_month.assert_called_once_with("2026-08")
    notifier.send_error_alert.assert_called_once()
    notifier.send_message.assert_not_called()


# ---------------------------------------------------------------------------
# Small-fix regression tests: EOD restart guard, qty-aware FIFO, fill-price P&L
# ---------------------------------------------------------------------------


def test_compute_daily_stats_zero_start_equity_reports_zero_pnl():
    """Restart after 4 PM with no persisted morning equity: P&L must be 0,
    not the entire account equity."""
    stats = main_module._compute_daily_stats([], start_equity=0.0, end_equity=100000.0)
    assert stats["pnl"] == 0.0


def test_compute_daily_stats_qty_aware_fifo():
    """One sell consuming two buy lots: win/loss judged against the
    weighted-average cost of the matched shares, not lot-per-lot."""
    orders = [
        {"ticker": "AAPL", "side": "BUY", "qty": 10, "price": 100.0, "timestamp": "t1"},
        {"ticker": "AAPL", "side": "BUY", "qty": 10, "price": 120.0, "timestamp": "t2"},
        # Sells all 20 @ 111: avg cost = 110 -> win (old price-only FIFO would
        # have judged against the first lot only)
        {
            "ticker": "AAPL",
            "side": "SELL",
            "qty": 20,
            "price": 111.0,
            "timestamp": "t3",
        },
    ]
    stats = main_module._compute_daily_stats(orders, 100000.0, 100020.0)
    assert stats["win_rate"] == 100.0


def test_compute_daily_stats_partial_sell_leaves_remaining_lot():
    orders = [
        {"ticker": "AAPL", "side": "BUY", "qty": 10, "price": 100.0, "timestamp": "t1"},
        {
            "ticker": "AAPL",
            "side": "SELL",
            "qty": 4,
            "price": 90.0,
            "timestamp": "t2",
        },  # loss
        {
            "ticker": "AAPL",
            "side": "SELL",
            "qty": 6,
            "price": 110.0,
            "timestamp": "t3",
        },  # win
    ]
    stats = main_module._compute_daily_stats(orders, 100000.0, 100000.0)
    assert stats["win_rate"] == 50.0


def test_sell_signal_is_never_sentiment_gated(sample_strategy_config):
    """The AlphaSignal gate is an ENTRY filter. Pre-repair every SELL was sent
    as direction 0 ('short') and blocked by positive sentiment."""
    with patch("alphalive.main.run_pre_execution_checks") as gate:
        gate.return_value = (False, {"gate_status": "available_block"})
        now_et = datetime(2024, 1, 2, 9, 40, tzinfo=ET)
        market_data = Mock()
        market_data.get_latest_bars.return_value = _make_ohlcv_df()
        market_data.get_current_price.return_value = 150.0
        engine = Mock()
        engine.generate_signal.return_value = {
            "signal": "SELL",
            "confidence": 1.0,
            "reason": "x",
        }
        om = _order_manager()
        om.execute_signal.return_value = {"status": "success", "order_id": "o"}
        broker = Mock()
        broker.get_account.return_value = Mock(equity=100000.0)
        broker.get_all_positions.return_value = []
        main_module._check_signal_for_strategy(
            sample_strategy_config,
            now_et,
            set(),
            {},
            market_data,
            {sample_strategy_config.ticker: engine},
            {sample_strategy_config.ticker: om},
            Mock(),
            broker,
            Mock(),
            main_module.GlobalRiskManager(),
            Mock(),
        )
        gate.assert_not_called()
        om.execute_signal.assert_called_once()


@pytest.mark.parametrize("signal,executed", [("SELL", True), ("BUY", False)])
def test_global_daily_loss_halt_blocks_entries_but_not_strategy_sells(
    sample_strategy_config, signal, executed
):
    """Regression (2026-10 review): once the global daily-loss halt latched,
    a strategy SELL was reported "Trade blocked (global)" and the position
    stayed open. The halt is entry-only, like every other risk gate."""
    market_data = Mock()
    market_data.get_latest_bars.return_value = _make_ohlcv_df()
    market_data.get_current_price.return_value = 150.0
    signal_engine = Mock()
    signal_engine.get_state.return_value = {}
    signal_engine.generate_signal.return_value = {
        "signal": signal,
        "confidence": 0.8,
        "reason": "x",
    }
    order_manager = _order_manager()
    order_manager.execute_signal.return_value = {"status": "success"}
    broker = Mock()
    broker.get_account.return_value = Mock(equity=100000.0)
    broker.get_all_positions.return_value = []
    global_risk = main_module.GlobalRiskManager()
    global_risk.global_daily_stats["strategies_halted"] = True
    global_risk.global_daily_stats["halt_reason"] = "global daily loss"
    global_risk._check_daily_reset = lambda: None

    main_module._check_signal_for_strategy(
        sample_strategy_config,
        datetime(2024, 1, 2, 9, 40, tzinfo=ET),
        set(),
        {},
        market_data,
        {sample_strategy_config.ticker: signal_engine},
        {sample_strategy_config.ticker: order_manager},
        None,
        broker,
        Mock(),
        global_risk,
        Mock(),
    )
    assert order_manager.execute_signal.called is executed


def test_compute_daily_stats_uses_confirmed_fills_not_submit_prices():
    """L5 (Nov 2026 audit): order_history stores price=None when the submit
    response had no fill yet (normal for market orders); the EOD summary
    crashed with float * None after a same-day round trip. Win rate now comes
    from broker-confirmed round trips."""
    from datetime import datetime

    orders = [
        {
            "ticker": "AAPL",
            "side": "BUY",
            "qty": 1.0,
            "price": None,
            "timestamp": datetime(2026, 1, 2, 9, 35),
        },
        {
            "ticker": "AAPL",
            "side": "SELL",
            "qty": 1.0,
            "price": None,
            "timestamp": datetime(2026, 1, 2, 11, 0),
        },
    ]
    fills = [
        {
            "ticker": "AAPL",
            "side": "BUY",
            "round_trip_closed": False,
            "round_trip_pnl": None,
        },
        {
            "ticker": "AAPL",
            "side": "SELL",
            "round_trip_closed": True,
            "round_trip_pnl": 4.2,
        },
        {
            "ticker": "MSFT",
            "side": "SELL",
            "round_trip_closed": True,
            "round_trip_pnl": -1.0,
        },
    ]
    stats = main_module._compute_daily_stats(orders, 100.0, 103.2, fill_events=fills)
    assert abs(stats["pnl"] - 3.2) < 1e-9
    assert stats["win_rate"] == 50.0
    # Legacy path (no fills passed) must not crash on unfilled orders either.
    assert main_module._compute_daily_stats(orders, 100.0, 103.2)["win_rate"] == 0.0


# ---------------------------------------------------------------------------
# Sentiment gate outcome is logged at INFO for every gated BUY (E2E 2026-11-23:
# a BUY that passed, or went through on a fail-open bypass, was only visible
# at DEBUG, so the logs could not show why an entry was allowed).
# ---------------------------------------------------------------------------


def _gated_buy(sample_strategy_config, real_bot_state, gate_result, notifier=None):
    weekly_config = sample_strategy_config.model_copy(update={"timeframe": "1Week"})
    signal_engine = Mock()
    signal_engine.get_state.return_value = {}
    signal_engine.generate_signal.return_value = {
        "signal": "BUY",
        "reason": "n/a",
        "confidence": 0.5,
    }
    market_data = Mock()
    market_data.get_latest_bars.return_value = _make_ohlcv_df()
    market_data.get_current_price.return_value = 105.0
    order_manager = _order_manager()
    order_manager.execute_signal.return_value = {"status": "blocked", "reason": "x"}
    broker = Mock()
    broker.get_account.return_value = Mock(equity=100000.0)
    broker.get_all_positions.return_value = []

    async def fake_gate(**_kwargs):
        return gate_result

    with patch.object(main_module, "run_pre_execution_checks", fake_gate):
        main_module._check_signal_for_strategy(
            weekly_config,
            datetime(2024, 1, 8, 9, 40, tzinfo=ET),
            set(),
            {},
            market_data,
            {weekly_config.ticker: signal_engine},
            {weekly_config.ticker: order_manager},
            Mock(),  # alphasignal_client
            broker,
            notifier or Mock(),
            main_module.GlobalRiskManager(),
            real_bot_state,
        )
    return weekly_config.ticker, order_manager


@pytest.mark.parametrize(
    "allowed, status, expected",
    [
        (True, "error_bypass", "bought without a sentiment check"),
        (False, "error_bypass", "not bought"),
        (True, "full_degraded_bypass", "bought without a sentiment check"),
        (False, "misconfigured_block", "not bought"),
        (True, "available_pass", None),
        (False, "available_block", None),
        (True, "no_data_bypass", None),
    ],
)
def test_buy_during_an_alphasignal_failure_is_reported(
    sample_strategy_config, real_bot_state, allowed, status, expected
):
    """For days every BUY was dropped, or sent unchecked, and only the log
    file said so."""
    notifier = Mock()
    ticker, _ = _gated_buy(
        sample_strategy_config,
        real_bot_state,
        (allowed, {"gate_status": status, "sentiment_score": None}),
        notifier,
    )
    alerts = [c.args[0] for c in notifier.send_error_alert.call_args_list]
    if expected is None:
        assert alerts == []
    else:
        (alert,) = alerts
        assert ticker in alert and expected in alert and status in alert


@pytest.mark.parametrize("timeframe", ["15Min", "1Hour"])
def test_run_startup_warmup_intraday_stale_while_closed_continues(
    sample_strategy_config, timeframe
):
    """A restart outside market hours must not stop an intraday bot: its
    last bar is legitimately hours old (found on the first paper run)."""
    cfg = sample_strategy_config.model_copy(update={"timeframe": timeframe})
    market_data = Mock()
    market_data.get_latest_bars.side_effect = DataStaleError("790 minutes past")
    notifier = Mock()

    main_module._run_startup_warmup(
        [cfg], market_data, {cfg.ticker: Mock()}, notifier, market_open=False
    )

    notifier.send_error_alert.assert_not_called()


def test_run_startup_warmup_daily_stale_while_closed_still_exits(
    sample_strategy_config,
):
    cfg = sample_strategy_config.model_copy(update={"timeframe": "1Day"})
    market_data = Mock()
    market_data.get_latest_bars.side_effect = DataStaleError("sessions missing")
    with pytest.raises(SystemExit):
        main_module._run_startup_warmup(
            [cfg], market_data, {cfg.ticker: Mock()}, Mock(), market_open=False
        )


@pytest.mark.parametrize("timeframe", ["15Min", "1Day"])
def test_stale_data_of_one_stock_does_not_leave_positions_without_stops(
    sample_strategy_config, timeframe
):
    """A halted stock has no new bars. The bot ended at every start, and the
    stops of all other positions with it."""
    halted = sample_strategy_config.model_copy(update={"timeframe": timeframe})
    other = halted.model_copy(update={"ticker": "MSFT", "timeframe": "1Day"})
    market_data, notifier = Mock(), Mock()
    bars = pd.DataFrame({"close": [1.0] * 300})
    market_data.get_latest_bars.side_effect = [DataStaleError("stale"), bars]
    engine = Mock()
    engine.generate_signal.return_value = {
        "signal": "HOLD",
        "reason": "x",
        "confidence": 0.0,
    }
    main_module._run_startup_warmup(
        [halted, other],
        market_data,
        {halted.ticker: Mock(), "MSFT": engine},
        notifier,
        market_open=True,
        positions_open=True,
    )
    assert market_data.get_latest_bars.call_count == 2
    (alert,) = notifier.send_error_alert.call_args_list
    assert "no signal check until its data is current" in alert[0][0]


def test_startup_reports_positions_and_orders_without_a_strategy(real_bot_state):
    """A strategy taken out of the configuration left its position behind. The
    bot adopted it, but nothing watched its stop-loss and nobody was told."""
    notifier = Mock()
    real_bot_state.record_position_open("AAPL", 5, 100.0)
    main_module._warn_about_unmanaged({"AAPL": Mock()}, real_bot_state, notifier)
    notifier.send_error_alert.assert_not_called()

    real_bot_state.record_position_open("MSFT", 5, 100.0)
    real_bot_state.create_submission_intent("KO", "BUY", 5, "market", "s")
    main_module._warn_about_unmanaged({"AAPL": Mock()}, real_bot_state, notifier)
    (alert,) = [c.args[0] for c in notifier.send_error_alert.call_args_list]
    assert "KO, MSFT" in alert and "AAPL" not in alert and "stop-loss" in alert
