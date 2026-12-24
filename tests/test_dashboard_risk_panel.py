"""What the dashboard says about pauses, limits and missing data."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import dashboard.server as dashboard_server
from alphalive.state import ET, BotState


@pytest.fixture
def setup(monkeypatch, tmp_path):
    state_file = tmp_path / "state.json"
    state = BotState(state_file=str(state_file))
    state.mark_startup()
    broker = Mock()
    broker.get_account.return_value = SimpleNamespace(
        equity=10_000.0,
        cash=1.0,
        buying_power=1.0,
        portfolio_value=10_000.0,
        long_market_value=0.0,
        short_market_value=0.0,
        daytrade_count=0,
        pattern_day_trader=False,
        account_status="ACTIVE",
    )
    broker.get_all_positions.return_value = []
    broker.trading_client.get_orders.return_value = []
    broker._retry_with_backoff.side_effect = lambda call, *a: call(*a)
    monkeypatch.setenv("STATE_FILE", str(state_file))
    monkeypatch.setenv("TRADING_PAUSED", "false")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(dashboard_server, "_get_broker", lambda: broker)
    monkeypatch.setattr(dashboard_server, "_PASSWORD", "")
    limits = [5.0, 2.0]
    monkeypatch.setattr(
        dashboard_server,
        "_strategies",
        [
            SimpleNamespace(risk=SimpleNamespace(max_daily_loss_pct=limit))
            for limit in limits
        ],
    )
    return SimpleNamespace(
        state=state,
        broker=broker,
        client=TestClient(dashboard_server.app),
        file=state_file,
    )


def _risk(s):
    """The feed and the REST endpoint must agree."""
    feed = dashboard_server._build_payload()["risk"]
    assert s.client.get("/api/risk").json() == feed
    return feed


def _breaker(state, day):
    state.set_risk_counters("SPY", {"date": day.isoformat(), "circuit_breaker": True})
    state.save()


def test_nothing_paused(setup):
    risk = _risk(setup)
    assert (risk["trading_paused"], risk["halts"]) == (False, [])


@pytest.mark.parametrize("cause", ["env", "garbled env", "dashboard", "telegram"])
def test_every_pause_is_shown(setup, monkeypatch, cause):
    if "env" in cause:
        monkeypatch.setenv("TRADING_PAUSED", "true" if cause == "env" else "maybe")
        expected = ["TRADING_PAUSED setting"]
    elif cause == "dashboard":
        setup.state.set_dashboard_pause(True)
        expected = ["dashboard pause"]
    else:
        setup.state.set_telegram_pause(True, reason="test")
        expected = ["Telegram /pause"]
    risk = _risk(setup)
    assert (risk["trading_paused"], risk["halts"]) == (True, expected)


def test_loss_streak_counts_for_its_own_day_only(setup):
    today = datetime.now(ET).date()
    _breaker(setup.state, today)
    assert _risk(setup)["halts"] == ["SPY loss streak"]
    _breaker(setup.state, today - timedelta(days=1))
    assert _risk(setup)["halts"] == []


def test_the_strictest_daily_loss_limit_counts(setup):
    """Limits of 5% and 2%: a loss of 2% stops entries for every strategy."""
    setup.state.roll_daily_pnl(datetime.now(ET).date().isoformat())
    setup.state.add_daily_pnl(-150.0)
    risk = _risk(setup)
    assert risk["daily_loss_limit_dollars"] == pytest.approx(200.0)
    assert risk["daily_loss_used_pct"] == pytest.approx(75.0)
    assert risk["halts"] == []
    setup.state.add_daily_pnl(-50.0)
    assert _risk(setup)["halts"] == ["daily loss limit"]


@pytest.mark.parametrize(
    "damage, message",
    [
        (None, "State file not found"),
        ("{", "State file cannot be read"),
        ("[]", "State file cannot be read"),
    ],
)
def test_unreadable_state_is_not_a_quiet_day(setup, damage, message):
    setup.state.close()
    setup.file.unlink()
    if damage is not None:
        setup.file.write_text(damage)
    assert dashboard_server._build_payload()["health"]["state_error"] == message
    assert setup.client.get("/api/health").json()["state_error"] == message


def test_server_time_has_an_offset(setup):
    for shown in (
        dashboard_server._build_payload()["health"]["server_time"],
        setup.client.get("/api/health").json()["server_time"],
    ):
        assert datetime.fromisoformat(shown).utcoffset() is not None
