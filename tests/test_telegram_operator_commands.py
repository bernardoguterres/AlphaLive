"""Telegram commands against the real order manager and the broker simulator."""

import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from alphalive.notifications import telegram_commands
from alphalive.notifications.telegram_commands import TelegramCommandListener
from tests.broker_sim.alpaca_sim import AlpacaSim
from tests.test_execution_lifecycle_sim import (
    BUY,
    _minutes_later,
    _sells,
    build,
    ctl,
    last_coid,
    ledger_qty,
    submit,
)

CHAT = "123456"


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PAUSED", "false")
    monkeypatch.setenv("ALPHALIVE_BROKER_READ_ONLY", "false")  # simulator only
    with AlpacaSim() as sim:
        monkeypatch.setenv("ALPACA_DATA_URL", sim.url)
        ctl(sim, "price", symbol="AAPL", price=100.0)

        def start(overrides=None):
            om, rm, state = build(sim, tmp_path / "state.json", overrides)
            notifier = Mock()
            listener = TelegramCommandListener(
                "token",
                CHAT,
                om,
                rm,
                om.broker,
                notifier,
                om.config,
                global_risk=rm.global_risk,
                order_manager_map={"AAPL": om},
                strategy_configs={"AAPL": om.config},
            )
            return SimpleNamespace(
                sim=sim, om=om, rm=rm, state=state, listener=listener, notifier=notifier
            )

        yield start


def said(b):
    return [c.args[0] for c in b.notifier.send_message.call_args_list]


def deliver(b, monkeypatch, *messages):
    """Hand (text, seconds ago) pairs to the real poll loop in one update."""
    result = [
        {
            "update_id": i,
            "message": {
                "chat": {"id": int(CHAT)},
                "text": text,
                "date": int(time.time() - ago),
            },
        }
        for i, (text, ago) in enumerate(messages, 1)
    ]
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True, "result": result}
    monkeypatch.setattr(telegram_commands.httpx, "get", lambda *a, **k: response)

    def one_round(_):
        b.listener._running = False

    monkeypatch.setattr(
        telegram_commands, "time", SimpleNamespace(time=time.time, sleep=one_round)
    )
    b.listener._running = True
    b.listener._poll_loop()


def hold(b, qty=100):
    submit(b.om, BUY)
    ctl(b.sim, "fill", client_order_id=last_coid(b.sim), qty=qty, price=100)
    b.om.sync_open_intents()
    assert ledger_qty(b.state) == qty


def test_old_close_all_is_not_carried_out_after_a_restart(bot, monkeypatch):
    """Telegram keeps messages for a day. A bot that was down must not sell on
    a request from hours ago."""
    b = bot()
    hold(b)
    deliver(
        b, monkeypatch, ("/close_all", 8 * 3600), ("/confirm_close", 8 * 3600 - 20)
    )
    assert _sells(b.sim) == []
    assert "not carried out" in said(b)[-1]


def test_fresh_close_all_sells(bot, monkeypatch):
    b = bot()
    hold(b)
    deliver(b, monkeypatch, ("/close_all", 20), ("/confirm_close", 5))
    assert len(_sells(b.sim)) == 1


def test_confirmation_window_counts_from_the_messages(bot, monkeypatch):
    b = bot()
    hold(b)
    deliver(b, monkeypatch, ("/close_all", 200), ("/confirm_close", 100))
    assert _sells(b.sim) == []
    assert "expired" in said(b)[-1]


def test_old_resume_does_not_restart_trading_but_an_old_pause_counts(bot, monkeypatch):
    b = bot()
    deliver(b, monkeypatch, ("/pause", 7200), ("/resume", 7100))
    assert b.rm.global_risk.is_manual_paused()
    assert "not carried out" in said(b)[-1]


def test_pause_is_never_rate_limited(bot):
    b = bot()
    for _ in range(12):
        b.listener._handle_command("/help")
    b.listener._handle_command("/pause")
    assert b.rm.global_risk.is_manual_paused()


def test_closing_everything_is_never_rate_limited(bot):
    """Ten queued /status messages held back a request to sell."""
    b = bot()
    hold(b)
    for _ in range(12):
        b.listener._handle_command("/help")
    b.listener._handle_command("/close_all")
    b.listener._handle_command("/confirm_close")
    assert len(_sells(b.sim)) == 1


def test_command_addressed_to_the_bot_in_a_group(bot):
    b = bot()
    b.listener._handle_command("/pause@my_trading_bot")
    assert b.rm.global_risk.is_manual_paused()


@pytest.mark.parametrize("filled", [0, 40])
def test_close_all_cancels_a_buy_that_is_still_open(bot, filled):
    """Otherwise the bot reports it is flat and buys afterwards."""
    b = bot({"execution": {"order_type": "limit"}})
    submit(b.om, BUY)
    buy = last_coid(b.sim)
    if filled:
        ctl(b.sim, "fill", client_order_id=buy, qty=filled, price=100)
    b.listener._handle_command("/close_all")
    assert "AAPL" in said(b)[-1] and "/confirm_close" in said(b)[-1]
    assert b.sim.order(buy)["status"] != "canceled"  # only asked so far

    b.listener._handle_command("/confirm_close")
    assert b.sim.order(buy)["status"] == "canceled"
    assert [float(o["qty"]) for o in _sells(b.sim)] == ([filled] if filled else [])
    assert "buy order cancelled" in said(b)[-1].lower()


def test_close_all_says_when_a_buy_could_not_be_cancelled(bot, monkeypatch):
    b = bot({"execution": {"order_type": "limit"}})
    submit(b.om, BUY)
    monkeypatch.setattr(b.om.broker, "cancel_order", lambda _id: False)
    b.listener._handle_command("/close_all")
    b.listener._handle_command("/confirm_close")
    assert "Incomplete" in said(b)[-1]
    assert "buy order may still be open" in said(b)[-1].lower()


def _pause_line(text):
    return next(line for line in text.splitlines() if "Trading Paused" in line)


@pytest.mark.parametrize("halt", ["env", "dashboard", "breaker", "degraded", "daily"])
def test_status_names_every_halt(bot, monkeypatch, halt):
    b = bot()
    b.listener._handle_command("/status")
    assert "No" in _pause_line(said(b)[-1])

    if halt == "env":
        monkeypatch.setenv("TRADING_PAUSED", "true")
        expected = "TRADING_PAUSED"
    elif halt == "dashboard":
        b.state.set_dashboard_pause(True)
        expected = "dashboard"
    elif halt == "breaker":
        b.rm.trading_paused_by_circuit_breaker = True
        expected = "circuit breaker"
    elif halt == "degraded":
        b.rm.degraded_mode = True
        expected = "degraded"
    else:
        b.rm.global_risk.global_daily_stats["strategies_halted"] = True
        expected = "daily loss"
    b.listener._handle_command("/status")
    line = _pause_line(said(b)[-1])
    assert "Yes" in line and expected.lower() in said(b)[-1].lower()


def test_resume_reports_the_dashboard_kill_switch(bot):
    b = bot()
    b.state.set_dashboard_pause(True)
    b.listener._handle_command("/pause")
    b.listener._handle_command("/resume")
    assert "Trading Resumed" not in said(b)[-1]
    assert "dashboard" in said(b)[-1].lower()


def test_fractional_shares_are_shown(bot):
    b = bot()
    b.listener.broker = Mock(paper=True)
    b.listener.broker.get_account.return_value = SimpleNamespace(
        equity=1000.0, buying_power=500.0
    )
    b.listener.broker.get_all_positions.return_value = [
        SimpleNamespace(symbol="AAPL", qty=0.4567, unrealized_pl=1.0, unrealized_plpc=2)
    ]
    b.listener._handle_command("/status")
    b.listener._handle_command("/close_all")
    assert all("0.4567 shares" in text for text in said(b))


def _paused_line(b):
    b.listener._handle_command("/status")
    return _pause_line(said(b)[-1])


def test_status_shows_the_daily_loss_limit_before_a_buy_runs_into_it(bot):
    """It said "No" with a 4 % loss and a 3 % limit, until a BUY was refused."""
    b = bot({"risk": {"max_daily_loss_pct": 3.0}})
    b.rm.daily_pnl = -2900.0
    assert "No" in _paused_line(b)
    b.rm.daily_pnl = -4000.0
    assert "daily loss limit" in _paused_line(b)
    assert submit(b.om, BUY)["status"] == "blocked"
    b.listener._handle_command("/resume")
    assert "halted for other reasons" in said(b)[-1]


def test_status_does_not_repeat_yesterdays_halt(bot, monkeypatch):
    b = bot({"risk": {"max_daily_loss_pct": 3.0}})
    b.rm.daily_pnl = -4000.0
    b.rm.global_risk.check_global_daily_loss(100_000.0, 3.0)
    assert b.rm.global_risk.global_daily_stats["strategies_halted"]
    assert "loss" in _paused_line(b)
    b.rm.daily_pnl = 0.0  # as the daily reset does
    b.rm.global_risk.global_daily_stats["date"] -= timedelta(days=1)
    assert "No" in _paused_line(b)


def test_status_shows_a_loss_limit_of_one_strategy(bot):
    """Another strategy's gain hid it, and the next BUY was refused."""
    b = bot({"risk": {"max_daily_loss_pct": 3.0}})
    b.rm.daily_pnl = -4000.0
    other = SimpleNamespace(
        daily_pnl=3000.0,
        risk_config=b.rm.risk_config,
        trading_paused_by_circuit_breaker=False,
        degraded_mode=False,
        _maybe_reset_api_hour=lambda: None,
    )
    b.rm.global_risk.strategy_managers["MSFT"] = other
    assert submit(b.om, BUY)["status"] == "blocked"
    line = _paused_line(b)
    assert "AAPL: daily loss limit" in line and "MSFT" not in line


def test_status_does_not_repeat_last_hours_api_limit(bot):
    b = bot()
    b.rm.api_calls_this_hour = b.rm.max_api_calls_per_hour
    assert "API call budget" in _paused_line(b)
    b.rm.last_hour_reset -= timedelta(hours=1)
    assert "No" in _paused_line(b)


def test_status_and_resume_show_a_ticker_locked_by_an_unknown_order(bot):
    b = bot()
    hold(b)
    intent = b.state.create_submission_intent(
        ticker="AAPL", side="CLOSE", qty=5.0, order_type="market"
    )
    b.state.update_submission_intent(
        intent["intent_id"], status="uncertain", is_quarantine=True
    )
    assert "AAPL" in _paused_line(b)
    b.listener._handle_command("/resume")
    assert "AAPL" in said(b)[-1] and "New signals will be" not in said(b)[-1]


@pytest.mark.parametrize("dry_run", [False, True])
def test_close_all_does_not_call_it_closed_when_nothing_was_sold(
    bot, monkeypatch, dry_run
):
    b = bot()
    hold(b)
    b.om.dry_run = dry_run
    if not dry_run:
        b.sim.state.positions.clear()  # sold by hand at Alpaca
    with _minutes_later(monkeypatch, 60):
        b.listener._handle_command("/close_all")
        b.listener._handle_command("/confirm_close")
    assert _sells(b.sim) == []
    assert "nothing was sold" in said(b)[-1] and "Positions Closed" not in said(b)[-1]


def test_status_names_a_dry_run(bot):
    b = bot()
    b.om.dry_run = True
    b.listener._handle_command("/status")
    assert "DRY RUN" in said(b)[-1]
