"""
Tests for alphalive.main.main() - the orchestration entry point.

Everything I/O-bound (broker, market data, Telegram, AlphaSignal
clients, state file) is mocked out via patching the names imported into
alphalive.main. The infinite `while True` loop is exited deterministically
by making time.sleep() raise KeyboardInterrupt after a bounded number of
calls - main() treats KeyboardInterrupt as a clean shutdown signal, so this
lets each test exercise exactly one loop iteration (or a chosen error path)
without hanging or touching any real network/broker.
"""

from unittest.mock import AsyncMock, Mock, patch, MagicMock
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from alphalive import main as main_module
from alphalive.config import AppConfig, BrokerConfig, TelegramConfig
from alphalive.execution.risk_manager import RiskManager as RealRiskManager

ET = ZoneInfo("America/New_York")


def _make_app_config(**overrides):
    cfg = AppConfig(
        broker=BrokerConfig(api_key="test_key", secret_key="test_secret", paper=True),
        telegram=TelegramConfig(enabled=False),
    )
    cfg.alphasignal.url = "http://alphasignal.test"
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


class _StopLoop(KeyboardInterrupt):
    """Distinct subclass so we can tell "test ended the loop on purpose" apart
    from a real bug that raises KeyboardInterrupt for some other reason."""


def _sleep_raises_after(n_calls):
    """Return a side_effect list: allow n_calls sleeps, then stop the loop."""
    calls = {"n": 0}

    def _side_effect(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= n_calls:
            raise _StopLoop()

    return _side_effect


@pytest.fixture
def main_mocks(sample_strategy_config):
    """Patch every external dependency main() touches."""
    with patch("alphalive.main.load_config_path") as m_load_cfg, patch(
        "alphalive.main.load_env"
    ) as m_load_env, patch("alphalive.main.validate_all") as m_validate, patch(
        "alphalive.main.BotState"
    ) as m_state_cls, patch(
        "alphalive.main.AlpacaBroker"
    ) as m_broker_cls, patch(
        "alphalive.main.MarketDataFetcher"
    ) as m_md_cls, patch(
        "alphalive.main.SignalEngine"
    ) as m_signal_cls, patch(
        "alphalive.main.RiskManager"
    ) as m_risk_cls, patch(
        "alphalive.main.OrderManager"
    ) as m_om_cls, patch(
        "alphalive.main.TelegramNotifier"
    ) as m_notifier_cls, patch(
        "alphalive.main.TelegramCommandListener"
    ) as m_cmd_cls, patch(
        "alphalive.main.signal.signal"
    ), patch(
        "alphalive.main.time.sleep"
    ) as m_sleep, patch(
        "alphalive.main.AlphaSignalClient.check_identity",
        new=AsyncMock(return_value=("verified", "AlphaSignal 0.1.0, contract 2")),
    ) as m_identity:

        m_load_cfg.return_value = [sample_strategy_config]
        m_load_env.return_value = _make_app_config()
        m_validate.return_value = True

        m_state = m_state_cls.return_value
        m_state.check_dashboard_paused.return_value = False
        m_state.get_morning_equity.return_value = None
        m_state.get_open_positions.return_value = {}
        m_state.list_all_intents.return_value = []
        m_state.get_engine_state.return_value = None
        m_state.get_last_screener_month.return_value = None

        m_broker = m_broker_cls.return_value
        m_broker.connect.return_value = True
        m_broker.is_market_open.return_value = False  # default: closed, weekend path
        m_broker.get_account.return_value = Mock(equity=100000.0)
        m_broker.get_all_positions.return_value = []

        m_md = m_md_cls.return_value
        import pandas as pd

        m_md.get_latest_bars.return_value = pd.DataFrame(
            {
                "open": [100.0] * 5,
                "high": [101.0] * 5,
                "low": [99.0] * 5,
                "close": [100.5] * 5,
                "volume": [1000] * 5,
            }
        )

        m_signal_engine = m_signal_cls.return_value
        m_signal_engine.generate_signal.return_value = {
            "warmup_complete": True,
            "signal": "HOLD",
            "confidence": 0.5,
            "reason": "n/a",
        }

        m_notifier = m_notifier_cls.return_value

        m_cmd_listener = m_cmd_cls.return_value
        m_cmd_listener.thread = Mock(is_alive=Mock(return_value=True))

        yield {
            "load_config_path": m_load_cfg,
            "load_env": m_load_env,
            "validate_all": m_validate,
            "BotState": m_state_cls,
            "state": m_state,
            "AlpacaBroker": m_broker_cls,
            "broker": m_broker,
            "MarketDataFetcher": m_md_cls,
            "market_data": m_md,
            "SignalEngine": m_signal_cls,
            "signal_engine": m_signal_engine,
            "RiskManager": m_risk_cls,
            "OrderManager": m_om_cls,
            "TelegramNotifier": m_notifier_cls,
            "notifier": m_notifier,
            "TelegramCommandListener": m_cmd_cls,
            "cmd_listener": m_cmd_listener,
            "sleep": m_sleep,
        }


# ---------------------------------------------------------------------------
# Startup failure paths
# ---------------------------------------------------------------------------


def test_main_exits_when_validation_fails(main_mocks):
    main_mocks["validate_all"].return_value = False

    with pytest.raises(SystemExit) as exc_info:
        main_module.main(config_path="dummy.json")

    assert exc_info.value.code == 1
    main_mocks["AlpacaBroker"].assert_not_called()


def test_main_exits_when_broker_connect_fails(main_mocks):
    main_mocks["broker"].connect.return_value = False

    with pytest.raises(SystemExit) as exc_info:
        main_module.main(config_path="dummy.json")

    assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# Successful startup + weekend / pre-market / after-hours loop bodies
# ---------------------------------------------------------------------------


def test_main_weekend_sleep_path(main_mocks):
    main_mocks["broker"].is_market_open.return_value = False
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    # Saturday
    with patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(2024, 1, 6, 10, 0, tzinfo=ET)  # Sat
        main_module.main(
            config_path="dummy.json"
        )  # returns after KeyboardInterrupt break

    main_mocks["notifier"].send_message.assert_called()  # startup message sent


def test_main_dashboard_pause_blocks_entries_but_keeps_exits_running(main_mocks):
    """Pause policy (2026-10): the dashboard kill switch has the same
    entry-only semantics as Telegram /pause and TRADING_PAUSED - exit checks
    and fill sync keep running, open entry orders are cancelled. (It used
    to `continue` the whole loop, freezing exits and fill booking too.)"""
    main_mocks["state"].check_dashboard_paused.return_value = True
    main_mocks["state"].get_telegram_pause.return_value = False
    main_mocks["state"].list_open_intents.return_value = []
    main_mocks["broker"].is_market_open.return_value = True
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    with patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(2024, 1, 2, 10, 0, tzinfo=ET)
        main_module.main(config_path="dummy.json")

    om = main_mocks["OrderManager"].return_value
    om.sync_open_intents.assert_called()
    om.cancel_open_entry_orders.assert_called()
    assert "dashboard" in om.cancel_open_entry_orders.call_args[0][0]
    assert main_mocks["broker"].get_all_positions.called  # exit checks ran


@pytest.mark.parametrize("held", [{}, {"AAPL": {"qty": 5, "entry_price": 100.0}}])
def test_main_tells_the_warmup_about_open_positions(main_mocks, held):
    main_mocks["state"].get_open_positions.return_value = held
    main_mocks["state"].get_position_high.return_value = 100.0
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)
    with patch("alphalive.main._run_startup_warmup") as warmup:
        main_module.main(config_path="dummy.json")
    assert warmup.call_args.kwargs["positions_open"] is bool(held)


@pytest.mark.parametrize("dry_run", [False, True])
def test_main_tells_the_state_about_a_dry_run(main_mocks, dry_run):
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)
    with patch.dict("os.environ"):
        main_module.main(config_path="dummy.json", dry_run=dry_run)
    assert main_mocks["state"].dry_run is dry_run


def test_main_loop_syncs_the_orders_on_every_pass(main_mocks):
    main_mocks["broker"].is_market_open.return_value = True
    main_mocks["sleep"].side_effect = _sleep_raises_after(3)
    with patch("alphalive.main.datetime") as m_dt, patch(
        "alphalive.main._sync_orders", return_value=[]
    ) as sync, patch("alphalive.main._run_position_reconciliation"):
        m_dt.now.return_value = datetime(2024, 1, 2, 10, 0, tzinfo=ET)
        main_module.main(config_path="dummy.json")
    assert sync.call_count >= 3


def test_main_market_open_runs_signal_and_exit_checks(main_mocks):
    main_mocks["broker"].is_market_open.return_value = True
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    with patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(
            2024, 1, 2, 9, 40, tzinfo=ET
        )  # Tue, market open
        main_module.main(config_path="dummy.json")

    # Exit checks and signal checks should have touched the broker
    assert main_mocks["broker"].get_all_positions.called
    assert main_mocks["broker"].get_account.called


def test_main_cmd_listener_thread_died_alerts(main_mocks):
    main_mocks["broker"].is_market_open.return_value = False
    main_mocks["cmd_listener"].thread.is_alive.return_value = False
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    # Enable telegram so cmd_listener is created
    main_mocks["load_env"].return_value = _make_app_config(
        telegram=TelegramConfig(bot_token="tok", chat_id="123")
    )

    with patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(2024, 1, 6, 10, 0, tzinfo=ET)
        main_module.main(config_path="dummy.json")

    alerts = [c.args[0] for c in main_mocks["notifier"].send_error_alert.call_args_list]
    assert any("Command listener offline" in a for a in alerts)


def test_main_generic_loop_exception_is_caught_and_continues(main_mocks):
    # Force an exception inside the loop body (is_market_open raises)
    main_mocks["broker"].is_market_open.side_effect = RuntimeError("broker exploded")
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    # The generic `except Exception` handler's own time.sleep(60) call is not
    # itself guarded against KeyboardInterrupt, so our _StopLoop sentinel
    # propagates out of main() here rather than being caught by the loop's
    # `except KeyboardInterrupt: break`. That's a real (minor) quirk of the
    # error-handling path, not a test bug - assert on it explicitly.
    with pytest.raises(_StopLoop):
        main_module.main(config_path="dummy.json")

    main_mocks["sleep"].assert_called_with(60)  # error path sleeps 60s
    main_mocks["notifier"].send_error_alert.assert_called()


def test_main_dry_run_and_paper_flags_override_config(main_mocks):
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    main_module.main(config_path="dummy.json", dry_run=True, paper=False)

    app_config = main_mocks["load_env"].return_value
    assert app_config.dry_run is True
    assert app_config.broker.paper is False


def test_main_premarket_sleep_path(main_mocks):
    main_mocks["broker"].is_market_open.return_value = False
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    with patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(2024, 1, 2, 8, 0, tzinfo=ET)  # Tue, pre-market
        main_module.main(config_path="dummy.json")

    main_mocks["sleep"].assert_called_with(300)


def test_main_after_hours_sends_eod_summary_then_sleeps(main_mocks):
    main_mocks["broker"].is_market_open.return_value = False
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    with patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(
            2024, 1, 2, 16, 30, tzinfo=ET
        )  # Tue, after hours
        main_module.main(config_path="dummy.json")

    main_mocks["notifier"].send_daily_summary.assert_called_once()
    main_mocks["sleep"].assert_called_with(1800)


@pytest.mark.parametrize("sent", [True, False])
def test_restart_after_the_close_does_not_repeat_the_summary(main_mocks, sent):
    main_mocks["state"].already_sent_eod.return_value = sent
    main_mocks["broker"].is_market_open.return_value = False
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)
    with patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(2024, 1, 2, 18, 0, tzinfo=ET)
        main_module.main(config_path="dummy.json")
    main_mocks["state"].already_sent_eod.assert_called_with("2024-01-02")
    assert main_mocks["notifier"].send_daily_summary.call_count == (0 if sent else 1)
    if not sent:
        main_mocks["state"].mark_eod_sent.assert_called_once_with("2024-01-02")


def test_every_pass_leaves_a_sign_of_life(main_mocks):
    main_mocks["broker"].is_market_open.side_effect = RuntimeError("down")
    main_mocks["sleep"].side_effect = _sleep_raises_after(2)
    with patch("alphalive.health.create_health_server") as health:
        with pytest.raises(KeyboardInterrupt):
            main_module.main(config_path="dummy.json")
    assert main_mocks["state"].mark_alive.call_count == 2
    reports = [c.args[0] for c in health.return_value.update_health_data.mock_calls]
    assert sum("last_loop" in report for report in reports) == 2


def test_main_holiday_closure_sleeps_5_minutes(main_mocks):
    """Weekday, within normal trading hours, but broker reports market closed
    (e.g. a market holiday) - falls through to the generic 5-minute sleep."""
    main_mocks["broker"].is_market_open.return_value = False
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    with patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(2024, 1, 2, 12, 0, tzinfo=ET)  # Tue midday
        main_module.main(config_path="dummy.json")

    main_mocks["sleep"].assert_called_with(300)


def test_main_eod_summary_window_at_355pm(main_mocks):
    main_mocks["broker"].is_market_open.return_value = True
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    with (
        patch("alphalive.main.datetime") as m_dt,
        patch("alphalive.health.create_health_server") as health,
        patch.dict("os.environ", {"TRADING_PAUSED": "true"}),
        patch("alphalive.main._warn_about_unmanaged") as unmanaged,
    ):
        m_dt.now.return_value = datetime(2024, 1, 2, 15, 57, tzinfo=ET)
        main_module.main(config_path="dummy.json")

    main_mocks["notifier"].send_daily_summary.assert_called_once()
    main_mocks["state"].mark_eod_sent.assert_called_once_with("2024-01-02")
    health.return_value.update_health_data.assert_called_with({"trading_paused": True})
    unmanaged.assert_called_once()


def test_main_multi_strategy_setup(main_mocks, sample_strategy_config):
    cfg2 = sample_strategy_config.model_copy(deep=True)
    cfg2.ticker = "MSFT"
    main_mocks["load_config_path"].return_value = [sample_strategy_config, cfg2]
    main_mocks["broker"].is_market_open.return_value = False
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    with patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(2024, 1, 6, 10, 0, tzinfo=ET)
        main_module.main(config_path="dummy_dir")

    # SignalEngine/OrderManager/RiskManager constructed once per strategy
    assert main_mocks["SignalEngine"].call_count == 2
    assert main_mocks["OrderManager"].call_count == 2


def test_main_alphasignal_enabled(main_mocks):
    cfg = _make_app_config()
    cfg.alphasignal.enabled = True
    main_mocks["load_env"].return_value = cfg
    main_mocks["broker"].is_market_open.return_value = False
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    with patch("alphalive.main.AlphaSignalClient") as m_alphasignal_cls, patch(
        "alphalive.main.datetime"
    ) as m_dt:
        m_alphasignal_cls.return_value.check_identity = AsyncMock(
            return_value=("verified", "AlphaSignal 0.1.0, contract 2")
        )
        m_dt.now.return_value = datetime(2024, 1, 6, 10, 0, tzinfo=ET)
        main_module.main(config_path="dummy.json")

        # one probe for the startup identity check, one gate client
        assert m_alphasignal_cls.call_count == 2
        assert m_alphasignal_cls.call_args.kwargs["verify_identity"] is True


@pytest.mark.parametrize(
    "url, identity, exits",
    [
        ("", None, True),
        ("http://jarvis.test", ("wrong_service", "HTTP 200, not JSON"), True),
        ("http://alphasignal.test", ("unreachable", "ConnectError"), False),
    ],
    ids=["missing-url", "wrong-service", "outage"],
)
def test_alphasignal_preflight_stops_before_the_broker_on_misconfiguration(
    main_mocks, url, identity, exits
):
    cfg = _make_app_config()
    cfg.alphasignal.enabled = True
    cfg.alphasignal.url = url
    main_mocks["load_env"].return_value = cfg
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)
    with patch(
        "alphalive.main.AlphaSignalClient.check_identity",
        new=AsyncMock(return_value=identity),
    ), patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(2024, 1, 6, 10, 0, tzinfo=ET)
        if exits:
            with pytest.raises(SystemExit) as exc:
                main_module.main(config_path="dummy.json")
            assert exc.value.code == 1
            main_mocks["AlpacaBroker"].assert_not_called()
        else:
            main_module.main(config_path="dummy.json")  # outage: keeps running
            main_mocks["AlpacaBroker"].assert_called_once()


def test_wrong_alphasignal_answer_does_not_leave_positions_without_stops(main_mocks):
    """The host answers with its own 404 page while AlphaSignal is not deployed.
    The bot ended at every start, and nothing watched the stops. Entries stay
    blocked by the gate, whatever the fail policy."""
    cfg = _make_app_config()
    cfg.alphasignal.enabled = True
    cfg.alphasignal.url = "http://alphasignal.test"
    main_mocks["load_env"].return_value = cfg
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)
    held = {"AAPL": {"qty": 5, "entry_price": 100.0}}
    main_mocks["BotState"].return_value.get_open_positions.return_value = held
    main_mocks["BotState"].return_value.get_position_high.return_value = 100.0
    answer = AsyncMock(return_value=("wrong_service", "HTTP 404, service=None"))
    with patch(
        "alphalive.main.AlphaSignalClient.check_identity", new=answer
    ), patch("alphalive.main.datetime") as m_dt:
        m_dt.now.return_value = datetime(2024, 1, 6, 10, 0, tzinfo=ET)
        main_module.main(config_path="dummy.json")
    main_mocks["AlpacaBroker"].assert_called_once()
    alerts = [
        c.args[0] for c in main_mocks["notifier"].send_error_alert.call_args_list
    ]
    assert len([a for a in alerts if "every entry is blocked" in a]) == 1


def test_main_sigterm_handler_sends_shutdown_notification(main_mocks):
    """The SIGTERM handler is registered via signal.signal(); capture and
    invoke it directly to verify it aggregates stats and notifies cleanly."""
    main_mocks["broker"].is_market_open.return_value = False
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)

    captured_handler = {}

    def _capture_signal(sig, handler):
        captured_handler[sig] = handler

    with patch("alphalive.main.signal.signal", side_effect=_capture_signal):
        with patch("alphalive.main.datetime") as m_dt:
            m_dt.now.return_value = datetime(2024, 1, 6, 10, 0, tzinfo=ET)
            main_module.main(config_path="dummy.json")

    import signal as signal_mod

    handler = captured_handler[signal_mod.SIGTERM]

    with pytest.raises(SystemExit) as exc_info:
        handler(signal_mod.SIGTERM, None)

    assert exc_info.value.code == 0
    main_mocks["notifier"].send_shutdown_notification.assert_called_once()
    # Sends happen on a daemon thread that dies with the process.
    calls = [c[0] for c in main_mocks["notifier"].method_calls]
    assert calls.index("flush") > calls.index("send_shutdown_notification")


def test_risk_manager_alerts_reach_telegram(main_mocks):
    """RiskManager was built without the notifier, so circuit-breaker,
    degraded-mode and trade-limit alerts were only ever logged."""
    main_mocks["sleep"].side_effect = _sleep_raises_after(1)
    with (
        patch("alphalive.main.RiskManager", RealRiskManager),
        patch("alphalive.main.OrderManager") as order_manager_cls,
    ):
        order_manager_cls.return_value.fill_events = []
        main_module.main(config_path="dummy.json")
    risk = order_manager_cls.call_args.kwargs["risk_manager"]
    main_mocks["notifier"].send_alert.reset_mock()
    risk.enter_degraded_mode("broker down")
    main_mocks["notifier"].send_alert.assert_called_once()


def test_main_replay_mode_runs_simulator_and_exits(main_mocks):
    with patch("alphalive.replay.ReplaySimulator") as m_sim_cls:
        m_sim = m_sim_cls.return_value

        with pytest.raises(SystemExit) as exc_info:
            main_module.main(config_path="dummy.json", replay_mode=True)

        assert exc_info.value.code == 0
        m_sim.run.assert_called_once()

    # Live loop should never have started
    main_mocks["sleep"].assert_not_called()
