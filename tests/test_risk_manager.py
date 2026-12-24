"""
Test Risk Manager (B5)

Tests for the RiskManager and GlobalRiskManager classes.
"""

import os
import pandas as pd
import pytest
from datetime import datetime, date, timedelta
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from alphalive.execution.risk_manager import RiskManager, GlobalRiskManager
from alphalive.state import BotState
from alphalive.strategy_schema import Risk, Execution

ET = ZoneInfo("America/New_York")


@pytest.fixture
def sample_risk_config():
    """Sample risk configuration."""
    return Risk(
        stop_loss_pct=2.0,
        take_profit_pct=5.0,
        max_position_size_pct=10.0,
        max_daily_loss_pct=3.0,
        max_open_positions=5,
        portfolio_max_positions=10,
        trailing_stop_enabled=False,
    )


@pytest.fixture
def sample_execution_config():
    """Sample execution configuration."""
    return Execution(order_type="market", cooldown_bars=1)


@pytest.fixture
def risk_manager(sample_risk_config, sample_execution_config, sample_strategy_config):
    """Create a RiskManager instance."""
    return RiskManager(
        risk_config=sample_risk_config,
        execution_config=sample_execution_config,
        strategy_name="test_strategy",
        safety_limits=sample_strategy_config.safety_limits,
    )


def test_risk_manager_initialization(risk_manager, sample_risk_config):
    """Test RiskManager initialization."""
    assert risk_manager.strategy_name == "test_strategy"
    assert risk_manager.risk_config == sample_risk_config
    assert risk_manager.daily_pnl == 0.0
    assert risk_manager.consecutive_losses == 0
    assert risk_manager.max_consecutive_losses == 3
    assert risk_manager.trading_paused_by_circuit_breaker is False


def test_calculate_position_size(risk_manager):
    """Test position size calculation (market orders: fractional, 3 dp floor)."""
    # max_position_size_pct = 10%, equity = 100000
    # Max position value = 10000
    # At $150/share: 10000/150 = 66.666... -> 66.666 (floored to 3 dp)
    shares = risk_manager.calculate_position_size(
        ticker="AAPL", signal="BUY", current_price=150.0, account_equity=100000.0
    )

    assert shares == 66.666

    # Exact division stays exact
    shares = risk_manager.calculate_position_size(
        ticker="AAPL", signal="BUY", current_price=200.0, account_equity=100000.0
    )

    assert shares == 50.0


def test_calculate_position_size_fractional_small_account(risk_manager):
    """A $1,000 account with 10% sizing must be able to buy expensive tickers -
    integer sizing rounded $100/$600 to 0 shares and the strategy never traded."""
    shares = risk_manager.calculate_position_size(
        ticker="SPY", signal="BUY", current_price=600.0, account_equity=1000.0
    )

    assert shares == 0.166  # floor(100/600 * 1000) / 1000
    assert shares * 600.0 >= 1.0  # above Alpaca's $1 minimum notional


def test_calculate_position_size_below_min_notional_returns_zero(risk_manager):
    # 10% of $8 equity = $0.80 -> below Alpaca's $1 fractional minimum
    shares = risk_manager.calculate_position_size(
        ticker="SPY", signal="BUY", current_price=600.0, account_equity=8.0
    )

    assert shares == 0


def test_calculate_position_size_limit_orders_whole_shares(
    sample_risk_config, sample_strategy_config
):
    """Alpaca does not support fractional limit orders - sizing must floor to
    whole shares when order_type is limit."""
    rm = RiskManager(
        risk_config=sample_risk_config,
        execution_config=Execution(order_type="limit", cooldown_bars=1),
        strategy_name="test_strategy",
        safety_limits=sample_strategy_config.safety_limits,
    )
    shares = rm.calculate_position_size(
        ticker="AAPL", signal="BUY", current_price=150.0, account_equity=100000.0
    )

    assert shares == 66


def test_calculate_position_size_invalid_inputs(risk_manager):
    """Test position size calculation with invalid inputs."""
    # Invalid price
    shares = risk_manager.calculate_position_size(
        ticker="AAPL", signal="BUY", current_price=0.0, account_equity=100000.0
    )
    assert shares == 0

    # Invalid equity
    shares = risk_manager.calculate_position_size(
        ticker="AAPL", signal="BUY", current_price=150.0, account_equity=0.0
    )
    assert shares == 0


def test_check_stop_loss_long(risk_manager):
    """Test stop loss check for long positions."""
    # stop_loss_pct = 2.0%
    # Entry: $100, Stop: $98

    # Should NOT trigger at $98.01
    assert risk_manager.check_stop_loss(100.0, 98.01, "long") is False

    # Should trigger at $98.00
    assert risk_manager.check_stop_loss(100.0, 98.0, "long") is True

    # Should trigger at $97.00
    assert risk_manager.check_stop_loss(100.0, 97.0, "long") is True


def test_check_stop_loss_short(risk_manager):
    """Test stop loss check for short positions."""
    # stop_loss_pct = 2.0%
    # Entry: $100, Stop: $102

    # Should NOT trigger at $101.99
    assert risk_manager.check_stop_loss(100.0, 101.99, "short") is False

    # Should trigger at $102.00
    assert risk_manager.check_stop_loss(100.0, 102.0, "short") is True

    # Should trigger at $103.00
    assert risk_manager.check_stop_loss(100.0, 103.0, "short") is True


def test_check_take_profit_long(risk_manager):
    """Test take profit check for long positions."""
    # take_profit_pct = 5.0%
    # Entry: $100, Target: $105

    # Should NOT trigger at $104.99
    assert risk_manager.check_take_profit(100.0, 104.99, "long") is False

    # Should trigger at $105.00
    assert risk_manager.check_take_profit(100.0, 105.0, "long") is True

    # Should trigger at $106.00
    assert risk_manager.check_take_profit(100.0, 106.0, "long") is True


def test_check_take_profit_short(risk_manager):
    """Test take profit check for short positions."""
    # take_profit_pct = 5.0%
    # Entry: $100, Target: $95

    # Should NOT trigger at $95.01
    assert risk_manager.check_take_profit(100.0, 95.01, "short") is False

    # Should trigger at $95.00
    assert risk_manager.check_take_profit(100.0, 95.0, "short") is True

    # Should trigger at $94.00
    assert risk_manager.check_take_profit(100.0, 94.0, "short") is True


def test_check_trailing_stop_disabled(risk_manager):
    """Test trailing stop when disabled."""
    # trailing_stop_enabled = False by default
    assert risk_manager.check_trailing_stop(100.0, 110.0, 108.0, "long") is False


def test_check_trailing_stop_long(
    sample_risk_config, sample_execution_config, sample_strategy_config
):
    """Test trailing stop for long positions."""
    # Enable trailing stop
    sample_risk_config.trailing_stop_enabled = True
    sample_risk_config.trailing_stop_pct = 3.0  # 3% trailing stop

    rm = RiskManager(
        sample_risk_config,
        sample_execution_config,
        "test",
        sample_strategy_config.safety_limits,
    )

    # Entry: $100, High: $110, Trailing stop: $106.70 (110 * 0.97)
    # Should NOT trigger at $106.71
    assert rm.check_trailing_stop(100.0, 110.0, 106.71, "long") is False

    # Should trigger at $106.70
    assert rm.check_trailing_stop(100.0, 110.0, 106.70, "long") is True


def test_trailing_stop_of_a_short_position(risk_manager):
    """For a short the best price is the lowest: 80, so the stop is at 84."""
    risk_manager.risk_config.trailing_stop_enabled = True
    risk_manager.risk_config.trailing_stop_pct = 5.0
    assert risk_manager.check_trailing_stop(100.0, 80.0, 83.99, "short") is False
    assert risk_manager.check_trailing_stop(100.0, 80.0, 84.0, "short") is True
    assert risk_manager.check_trailing_stop(100.0, 80.0, 90.0, "short") is True


def test_position_with_an_unknown_side_is_not_closed(risk_manager):
    risk_manager.risk_config.trailing_stop_enabled = True
    risk_manager.risk_config.trailing_stop_pct = 5.0
    for price in (1.0, 1000.0):
        assert risk_manager.check_stop_loss(100.0, price, "?") is False
        assert risk_manager.check_take_profit(100.0, price, "?") is False
        assert risk_manager.check_trailing_stop(100.0, 100.0, price, "?") is False


def test_trailing_stop_without_a_percentage_is_not_triggered(risk_manager):
    risk_manager.risk_config = risk_manager.risk_config.model_copy(
        update={"trailing_stop_enabled": True, "trailing_stop_pct": None}
    )
    assert risk_manager.check_trailing_stop(100.0, 200.0, 1.0, "long") is False


def test_check_daily_loss_limit(risk_manager):
    """Test daily loss limit check."""
    # max_daily_loss_pct = 3.0%
    # Equity = $100000, Max loss = $3000

    # No loss yet
    assert risk_manager.check_daily_loss_limit(100000.0) is False

    # Small loss
    risk_manager.daily_pnl = -1000.0
    assert risk_manager.check_daily_loss_limit(100000.0) is False

    # At limit
    risk_manager.daily_pnl = -3000.0
    assert risk_manager.check_daily_loss_limit(100000.0) is True

    # Beyond limit
    risk_manager.daily_pnl = -4000.0
    assert risk_manager.check_daily_loss_limit(100000.0) is True


def test_check_max_positions(risk_manager):
    """Test max positions check."""
    # max_open_positions = 5

    assert risk_manager.check_max_positions(0) is True
    assert risk_manager.check_max_positions(4) is True
    assert risk_manager.check_max_positions(5) is False  # At limit
    assert risk_manager.check_max_positions(6) is False  # Beyond limit


def test_check_cooldown(risk_manager):
    """Test cooldown period check."""
    # cooldown_bars = 1

    # Never traded AAPL before
    assert risk_manager.check_cooldown("AAPL", current_bar=100) is True

    # Record trade at bar 100
    risk_manager.last_trade_bar["AAPL"] = 100

    # Same bar - should fail
    assert risk_manager.check_cooldown("AAPL", current_bar=100) is False

    # Next bar - should pass (1 bar elapsed)
    assert risk_manager.check_cooldown("AAPL", current_bar=101) is True

    # Future bar - should pass
    assert risk_manager.check_cooldown("AAPL", current_bar=105) is True


@pytest.mark.parametrize("bars_tz", ["America/New_York", None])
@pytest.mark.parametrize("saved_tz", ["America/New_York", "UTC", None])
def test_cooldown_counts_completed_bars_after_the_last_decision(
    risk_manager, bars_tz, saved_tz
):
    """The bars carry a time zone, a saved time may not (or another one)."""
    days = pd.bdate_range("2024-03-06", periods=6, tz=bars_tz)  # clock change inside
    risk_manager.execution_config.cooldown_bars = 2
    assert risk_manager.check_cooldown("AAPL", days[:1]) is True  # never traded

    decided = pd.Timestamp("2024-03-08", tz=saved_tz and "America/New_York")
    if saved_tz:
        decided = decided.tz_convert(saved_tz)
    risk_manager.last_trade_bar_ts["AAPL"] = str(decided)
    allowed = [risk_manager.check_cooldown("AAPL", days[:n]) for n in range(1, 7)]
    assert allowed == [False, False, False, False, True, True]
    assert risk_manager.check_cooldown("MSFT", days[:3]) is True


def test_daily_loss_limit_is_reported_once_and_names_the_loss(risk_manager):
    risk_manager.notifier = Mock()
    risk_manager.last_reset_date = datetime.now(ET).date()
    risk_manager.daily_pnl = -5_500.0
    ask = dict(
        ticker="AAPL",
        signal="BUY",
        account_equity=100_000.0,
        current_positions_count=0,
        total_portfolio_positions=0,
        current_bar=None,
    )
    for _ in range(3):
        allowed, reason = risk_manager.can_trade(**ask)
        assert allowed is False
        assert "$-5500.00 / 5.50%" in reason
    risk_manager.notifier.send_alert.assert_called_once()
    assert "5.50%" in risk_manager.notifier.send_alert.call_args[0][0]


def test_api_budget_starts_again_every_hour(risk_manager):
    with patch("alphalive.execution.risk_manager.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2024, 1, 12, 9, 59, 50, tzinfo=ET)
        risk_manager._maybe_reset_api_hour()
        for _ in range(3):
            risk_manager.record_api_call("x")
        risk_manager._api_limit_alerted = True
        assert risk_manager.api_calls_this_hour == 3

        clock.now.return_value = datetime(2024, 1, 12, 10, 0, 1, tzinfo=ET)
        risk_manager.record_api_call("x")
        assert risk_manager.api_calls_this_hour == 1
        assert risk_manager._api_limit_alerted is False
        risk_manager.record_api_call("x")
        assert risk_manager.api_calls_this_hour == 2  # same hour: keeps counting

        clock.now.return_value = datetime(2024, 1, 13, 10, 0, 1, tzinfo=ET)
        risk_manager.record_api_call("x")
        assert risk_manager.api_calls_this_hour == 1  # same hour of another day


def test_degraded_mode_ends_and_can_start_again(risk_manager):
    risk_manager.notifier = Mock()
    risk_manager.exit_degraded_mode()
    risk_manager.notifier.send_alert.assert_not_called()

    for _ in range(risk_manager.broker_failure_threshold):
        risk_manager.record_broker_failure(ConnectionError("down"))
    assert risk_manager.degraded_mode is True
    risk_manager.exit_degraded_mode()
    assert risk_manager.degraded_mode is False
    assert "CLEARED" in risk_manager.notifier.send_alert.call_args[0][0]

    risk_manager.record_broker_failure(ConnectionError("one hiccup"))
    assert risk_manager.degraded_mode is (risk_manager.broker_failure_threshold == 1)


def test_each_operator_pause_is_named_and_ends_on_its_own():
    state = Mock()
    state.get_telegram_pause.return_value = False
    state.check_dashboard_paused.return_value = False
    manager = GlobalRiskManager(bot_state=state)
    seen = []

    def look():
        seen.append((manager.is_manual_paused(), manager.entries_paused_reason()))

    look()
    manager.set_manual_pause("lunch")
    look()
    state.check_dashboard_paused.return_value = True
    look()
    manager.clear_manual_pause()
    look()
    state.check_dashboard_paused.return_value = False
    look()
    assert seen == [
        (False, None),
        (True, "Telegram /pause (lunch)"),
        (True, "Telegram /pause (lunch)"),
        (True, "dashboard kill switch"),
        (False, None),
    ]


def test_global_halt_ends_with_the_day(risk_manager):
    manager = GlobalRiskManager(notifier=Mock())
    manager.register_strategy("a", risk_manager)
    with patch("alphalive.execution.risk_manager.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2024, 1, 11, 15, 0, tzinfo=ET)
        manager.global_daily_stats["date"] = clock.now.return_value.date()
        risk_manager.daily_pnl = -5_000.0
        assert manager.check_global_daily_loss(100_000.0, 5.0)[0] is False
        risk_manager.daily_pnl = 0.0
        assert manager.check_global_daily_loss(100_000.0, 5.0)[0] is False

        clock.now.return_value = datetime(2024, 1, 12, 9, 35, tzinfo=ET)
        assert manager.check_global_daily_loss(50_000.0, 5.0) == (True, "OK")
        assert manager.global_daily_stats["start_equity"] == 50_000.0
        risk_manager.daily_pnl = -2_499.0
        assert manager.check_global_daily_loss(47_501.0, 5.0)[0] is True
        risk_manager.daily_pnl = -2_500.0
        assert manager.check_global_daily_loss(47_500.0, 5.0)[0] is False
    assert manager.notifier.send_alert.call_count == 2


def test_can_trade_all_checks_pass(risk_manager):
    """Test can_trade when all checks pass."""
    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="BUY",
        account_equity=100000.0,
        current_positions_count=2,
        total_portfolio_positions=5,
        current_bar=100,
    )

    assert can_trade is True
    assert reason == "OK"


def test_can_trade_kill_switch(risk_manager, monkeypatch):
    """Test can_trade with TRADING_PAUSED env var."""
    # Set kill switch
    monkeypatch.setenv("TRADING_PAUSED", "true")

    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="BUY",
        account_equity=100000.0,
        current_positions_count=2,
        total_portfolio_positions=5,
    )

    assert can_trade is False
    assert "kill switch" in reason.lower()


def test_can_trade_daily_loss_limit(risk_manager):
    """Test can_trade with daily loss limit hit."""
    # Set daily P&L to -$3000 (3% of $100k)
    risk_manager.daily_pnl = -3000.0

    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="BUY",
        account_equity=100000.0,
        current_positions_count=2,
        total_portfolio_positions=5,
    )

    assert can_trade is False
    assert "daily loss limit" in reason.lower()


def test_can_trade_sell_exempt_from_daily_loss_limit(risk_manager):
    """Audit bug 2.6 regression: a strategy-driven SELL must still execute
    once the daily loss limit has tripped - blocking the exit would leave
    the position stuck instead of letting the strategy reduce exposure."""
    risk_manager.daily_pnl = -3000.0  # 3% of $100k, matches the configured limit

    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="SELL",
        account_equity=100000.0,
        current_positions_count=2,
        total_portfolio_positions=5,
    )

    assert can_trade is True


def test_can_trade_sell_exempt_from_manual_pause(risk_manager):
    """Audit bug 2.6 regression: a Telegram /pause should not block a
    strategy-driven exit either, for the same reason as the env-var kill
    switch and the daily loss limit."""
    risk_manager.trading_paused_manual = True

    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="SELL",
        account_equity=100000.0,
        current_positions_count=1,
        total_portfolio_positions=1,
    )

    assert can_trade is True


def test_can_trade_buy_still_blocked_by_manual_pause(risk_manager):
    risk_manager.trading_paused_manual = True

    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="BUY",
        account_equity=100000.0,
        current_positions_count=0,
        total_portfolio_positions=0,
    )

    assert can_trade is False


def test_can_trade_sell_allowed_in_degraded_mode(risk_manager):
    """Exit policy (2026-10): every can_trade() gate is an ENTRY restriction.
    A long-only SELL can only reduce exposure; degraded mode does not make
    attempting it unsafe (an ambiguous broker outcome is quarantined by the
    intent lifecycle, never resubmitted blindly), whereas refusing it can
    trap a losing position. BUYs stay blocked."""
    risk_manager.degraded_mode = True
    sell_ok, _ = risk_manager.can_trade(
        ticker="AAPL",
        signal="SELL",
        account_equity=100000.0,
        current_positions_count=1,
        total_portfolio_positions=1,
    )
    buy_ok, _ = risk_manager.can_trade(
        ticker="AAPL",
        signal="BUY",
        account_equity=100000.0,
        current_positions_count=0,
        total_portfolio_positions=0,
    )
    assert sell_ok is True
    assert buy_ok is False


def test_can_trade_circuit_breaker(risk_manager):
    """Test can_trade with circuit breaker triggered."""
    risk_manager.trading_paused_by_circuit_breaker = True
    risk_manager.consecutive_losses = 3

    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="BUY",
        account_equity=100000.0,
        current_positions_count=2,
        total_portfolio_positions=5,
    )

    assert can_trade is False
    assert "circuit breaker" in reason.lower()


def test_can_trade_max_positions_strategy(risk_manager):
    """Test can_trade with max positions for strategy."""
    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="BUY",
        account_equity=100000.0,
        current_positions_count=5,  # At limit
        total_portfolio_positions=5,
    )

    assert can_trade is False
    assert "max positions reached for strategy" in reason.lower()


def test_can_trade_portfolio_max_positions(risk_manager):
    """Test can_trade with portfolio max positions."""
    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="BUY",
        account_equity=100000.0,
        current_positions_count=2,
        total_portfolio_positions=10,  # At portfolio limit
    )

    assert can_trade is False
    assert "portfolio max positions" in reason.lower()


def test_record_trade_win(risk_manager):
    """Test recording a winning trade."""
    # Record a loss first
    risk_manager.consecutive_losses = 2

    # Record a win
    risk_manager.record_trade("AAPL", pnl=150.0, current_bar=100)

    assert risk_manager.daily_pnl == 150.0
    assert len(risk_manager.daily_trades) == 1
    assert risk_manager.consecutive_losses == 0  # Reset on win
    assert risk_manager.trading_paused_by_circuit_breaker is False


def test_record_trade_loss(risk_manager):
    """Test recording a losing trade."""
    risk_manager.record_trade("AAPL", pnl=-100.0, current_bar=100)

    assert risk_manager.daily_pnl == -100.0
    assert len(risk_manager.daily_trades) == 1
    assert risk_manager.consecutive_losses == 1
    assert risk_manager.trading_paused_by_circuit_breaker is False


def test_record_trade_circuit_breaker_triggered(risk_manager):
    """Test circuit breaker triggering after 3 consecutive losses."""
    # Record 2 losses
    risk_manager.record_trade("AAPL", pnl=-100.0, current_bar=100)
    risk_manager.record_trade("AAPL", pnl=-50.0, current_bar=101)

    assert risk_manager.consecutive_losses == 2
    assert risk_manager.trading_paused_by_circuit_breaker is False

    # 3rd loss triggers circuit breaker
    risk_manager.record_trade("AAPL", pnl=-75.0, current_bar=102)

    assert risk_manager.consecutive_losses == 3
    assert risk_manager.trading_paused_by_circuit_breaker is True
    assert risk_manager.daily_pnl == -225.0


def test_reset_daily(risk_manager):
    """Test daily reset."""
    # Set some state
    risk_manager.daily_pnl = -500.0
    risk_manager.daily_trades = [{"ticker": "AAPL", "pnl": -500.0}]
    risk_manager.consecutive_losses = 2
    risk_manager.trading_paused_by_circuit_breaker = True
    risk_manager.last_reset_date = None

    # Reset
    risk_manager.reset_daily()

    assert risk_manager.daily_pnl == 0.0
    assert risk_manager.daily_trades == []
    assert risk_manager.consecutive_losses == 0
    assert risk_manager.trading_paused_by_circuit_breaker is False
    assert (
        risk_manager.last_reset_date == datetime.now(ET).date()
    )  # trading date, not host-local


def test_reset_daily_uses_et_day_not_host_local_day(risk_manager):
    """Regression test: reset_daily() must key off the US/Eastern trading
    day, not the host machine's local timezone.

    main.py detects a new trading day using `datetime.now(ET)` and calls
    reset_daily() right after ET midnight. If reset_daily() itself checked
    a naive `datetime.now().date()`, a host running in a timezone that lags
    ET (every US timezone - Pacific, Mountain, Central all lag ET; only a
    UTC host happens to lead it) would still see "yesterday" at that moment
    and silently skip the reset, carrying daily_pnl/consecutive_losses/
    trading_paused_by_circuit_breaker over into the new trading day.

    Simulate a Pacific-time host: at 2026-08-16 00:05 ET (a new ET day),
    the naive local clock on a PT host reads 2026-08-15 21:05 (still the
    previous day).
    """
    risk_manager.daily_pnl = -500.0
    risk_manager.consecutive_losses = 2
    risk_manager.trading_paused_by_circuit_breaker = True
    risk_manager.last_reset_date = date(2026, 8, 15)  # set during "yesterday" (ET)

    et_now = datetime(2026, 8, 16, 0, 5, tzinfo=ET)
    naive_local_now = datetime(2026, 8, 15, 21, 5)  # what a PT host's clock reads

    real_datetime = datetime

    class _FakeDateTime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return et_now if tz is not None else naive_local_now

    with patch("alphalive.execution.risk_manager.datetime", _FakeDateTime):
        risk_manager.reset_daily()

    assert risk_manager.daily_pnl == 0.0
    assert risk_manager.consecutive_losses == 0
    assert risk_manager.trading_paused_by_circuit_breaker is False
    assert risk_manager.last_reset_date == date(2026, 8, 16)


def test_second_reset_on_the_same_day_keeps_the_loss(risk_manager):
    """Every order calls reset_daily(): the loss of the day must survive it."""
    risk_manager.reset_daily()
    risk_manager.daily_pnl = -500.0
    risk_manager.consecutive_losses = 2
    risk_manager.trades_today = 4
    risk_manager.trading_paused_by_circuit_breaker = True

    risk_manager.reset_daily()

    assert risk_manager.daily_pnl == -500.0
    assert risk_manager.consecutive_losses == 2
    assert risk_manager.trades_today == 4
    assert risk_manager.trading_paused_by_circuit_breaker is True


def test_new_day_is_saved_and_can_send_its_alerts_again(risk_manager, tmp_path):
    state = BotState(str(tmp_path / "state.json"))
    risk_manager.attach_state(state, "AAPL")
    risk_manager.record_order_submitted("AAPL")
    risk_manager.fill_history_complete = False
    risk_manager._trade_limit_alerted = True
    risk_manager._daily_loss_alerted = True
    tomorrow = datetime.now(ET) + timedelta(days=1)

    with patch("alphalive.execution.risk_manager.datetime", wraps=datetime) as clock:
        clock.now.return_value = tomorrow
        risk_manager.reset_daily()

    assert risk_manager.fill_history_complete is True
    assert risk_manager._trade_limit_alerted is False
    assert risk_manager._daily_loss_alerted is False
    day = tomorrow.date().isoformat()
    saved = BotState(str(tmp_path / "state.json")).get_risk_counters("AAPL", day)
    assert saved["trades_today"] == 0


def test_restart_keeps_the_counters_of_the_day(
    sample_risk_config, sample_execution_config, sample_strategy_config, tmp_path
):
    def start():
        manager = RiskManager(
            sample_risk_config,
            sample_execution_config,
            "test_strategy",
            sample_strategy_config.safety_limits,
        )
        manager.attach_state(BotState(str(tmp_path / "state.json")), "AAPL")
        return manager

    def counters(manager):
        return (
            manager.trades_today,
            manager.daily_pnl,
            [row["pnl"] for row in manager.daily_trades],
            manager.consecutive_losses,
            manager.trading_paused_by_circuit_breaker,
            manager.last_trade_bar_ts,
            manager.last_reset_date,
            manager.fill_history_complete,
        )

    bar = pd.Timestamp("2024-01-10", tz=ET)
    first = start()
    for n in range(3):
        first.record_order_submitted("AAPL", bar)
        assert start().trades_today == n + 1  # before anything is filled
        first.record_fill_result(
            {
                "ticker": "AAPL",
                "realized_pnl": -10.0,
                "round_trip_closed": True,
                "round_trip_pnl": -10.0,
            }
        )
    today = datetime.now(ET).date()
    expected = (
        3,
        -30.0,
        [-10.0] * 3,
        3,
        True,
        {"AAPL": "2024-01-10T00:00:00-05:00"},
        today,
        True,
    )
    assert counters(first) == counters(start()) == expected

    # The next day keeps only the cooldown, and saves the new day at once.
    tomorrow = datetime.now(ET) + timedelta(days=1)
    with patch("alphalive.execution.risk_manager.datetime", wraps=datetime) as clock:
        clock.now.return_value = tomorrow
        assert counters(start()) == (
            0,
            0.0,
            [],
            0,
            False,
            {"AAPL": "2024-01-10T00:00:00-05:00"},
            tomorrow.date(),
            True,
        )
        saved = BotState(str(tmp_path / "state.json")).state["risk_counters"]["AAPL"]
        assert saved["date"] == tomorrow.date().isoformat()


def _loss(**extra):
    return {
        "ticker": "AAPL",
        "realized_pnl": -10.0,
        "round_trip_closed": True,
        "round_trip_pnl": -10.0,
        **extra,
    }


def _worn(risk_manager, day):
    """Counters at the end of a bad day."""
    risk_manager.last_reset_date = day
    risk_manager.daily_pnl = -900.0
    risk_manager.daily_trades = [{"ticker": "AAPL", "pnl": -900.0}]
    risk_manager.trades_today = 9
    risk_manager.consecutive_losses = 3
    risk_manager.trading_paused_by_circuit_breaker = True
    risk_manager._trade_limit_alerted = True
    risk_manager._daily_loss_alerted = True


@pytest.mark.parametrize("already_saved", [True, False])
def test_first_fill_of_a_new_day_starts_new_counters(risk_manager, already_saved):
    """The state books the fill and counts it; without it the manager counts."""
    today = datetime.now(ET).date()
    _worn(risk_manager, today - timedelta(days=1))
    risk_manager.notifier = Mock()
    row = {"ticker": "AAPL", "pnl": -10.0}
    counters = {
        "date": today.isoformat(),
        "trades_today": 0,
        "daily_pnl": -10.0,
        "daily_trades": [row],
        "fill_history_complete": True,
        "consecutive_losses": 1,
        "circuit_breaker": False,
    }
    risk_manager.record_fill_result(
        _loss(**({"risk_counters": counters} if already_saved else {}))
    )
    assert risk_manager.last_reset_date == today
    assert risk_manager.daily_pnl == -10.0
    assert [r["pnl"] for r in risk_manager.daily_trades] == [-10.0]
    assert risk_manager.trades_today == 0
    assert risk_manager.consecutive_losses == 1
    assert risk_manager.trading_paused_by_circuit_breaker is False
    assert risk_manager._trade_limit_alerted is False
    assert risk_manager._daily_loss_alerted is False
    risk_manager.notifier.send_alert.assert_not_called()


def test_breaker_of_a_new_day_is_reported_although_yesterday_had_one(risk_manager):
    today = datetime.now(ET).date()
    _worn(risk_manager, today - timedelta(days=1))
    risk_manager.notifier = Mock()
    counters = {
        "date": today.isoformat(),
        "trades_today": 2,
        "daily_pnl": -30.0,
        "daily_trades": [],
        "fill_history_complete": False,
        "consecutive_losses": 3,
        "circuit_breaker": True,
    }
    risk_manager.record_fill_result(_loss(risk_counters=counters))
    assert risk_manager.trades_today == 2
    assert risk_manager.fill_history_complete is False
    risk_manager.notifier.send_alert.assert_called_once()


def test_breaker_is_reported_once(risk_manager):
    risk_manager.notifier = Mock()
    sent = []
    for _ in range(5):
        risk_manager.record_fill_result(_loss())
        sent.append(risk_manager.notifier.send_alert.call_count)
    assert sent == [0, 0, 1, 1, 1]


def test_position_size_at_its_limits(risk_manager):
    def size(equity, held=0.0):
        return risk_manager.calculate_position_size(
            "AAPL", "BUY", 1.0, equity, existing_position_value=held
        )

    assert size(0) == size(-5) == 0
    assert size(10_000, held=400) == 600
    assert size(10_000, held=1_000) == size(10_000, held=1_500) == 0
    # Alpaca takes an order of exactly one dollar, not one of 99 cents.
    assert size(10) == size(10_000, held=999) == 1
    assert size(9.9) == size(10_000, held=999.01) == 0


def test_global_risk_manager_initialization():
    """Test GlobalRiskManager initialization."""
    grm = GlobalRiskManager()

    assert (
        grm.global_daily_stats["date"] == datetime.now(ET).date()
    )  # trading date, not host-local
    assert grm.global_daily_stats["total_pnl"] == 0.0
    assert grm.global_daily_stats["strategies_halted"] is False


def test_global_risk_manager_register_strategy(risk_manager):
    """Test registering strategies with GlobalRiskManager."""
    grm = GlobalRiskManager()

    grm.register_strategy("strategy_1", risk_manager)

    assert "strategy_1" in grm.strategy_managers
    assert grm.strategy_managers["strategy_1"] == risk_manager


def test_global_check_daily_loss_no_loss():
    """Test global daily loss check with no losses."""
    from alphalive.strategy_schema import SafetyLimits

    grm = GlobalRiskManager()

    safety_limits = SafetyLimits()  # Use defaults

    # Create and register strategies
    rm1 = RiskManager(
        Risk(
            stop_loss_pct=2.0,
            take_profit_pct=5.0,
            max_position_size_pct=10.0,
            max_daily_loss_pct=3.0,
            max_open_positions=5,
            portfolio_max_positions=10,
        ),
        Execution(order_type="market", cooldown_bars=1),
        "strategy_1",
        safety_limits,
    )
    rm2 = RiskManager(
        Risk(
            stop_loss_pct=2.0,
            take_profit_pct=5.0,
            max_position_size_pct=10.0,
            max_daily_loss_pct=3.0,
            max_open_positions=5,
            portfolio_max_positions=10,
        ),
        Execution(order_type="market", cooldown_bars=1),
        "strategy_2",
        safety_limits,
    )

    grm.register_strategy("strategy_1", rm1)
    grm.register_strategy("strategy_2", rm2)

    # Check (should pass with no losses)
    can_trade, reason = grm.check_global_daily_loss(100000.0, max_daily_loss_pct=5.0)

    assert can_trade is True
    assert reason == "OK"


def test_global_check_daily_loss_limit_exceeded():
    """Test global daily loss check with limit exceeded."""
    from alphalive.strategy_schema import SafetyLimits

    grm = GlobalRiskManager()

    safety_limits = SafetyLimits()  # Use defaults

    # Create and register strategies
    rm1 = RiskManager(
        Risk(
            stop_loss_pct=2.0,
            take_profit_pct=5.0,
            max_position_size_pct=10.0,
            max_daily_loss_pct=3.0,
            max_open_positions=5,
            portfolio_max_positions=10,
        ),
        Execution(order_type="market", cooldown_bars=1),
        "strategy_1",
        safety_limits,
    )
    rm2 = RiskManager(
        Risk(
            stop_loss_pct=2.0,
            take_profit_pct=5.0,
            max_position_size_pct=10.0,
            max_daily_loss_pct=3.0,
            max_open_positions=5,
            portfolio_max_positions=10,
        ),
        Execution(order_type="market", cooldown_bars=1),
        "strategy_2",
        safety_limits,
    )

    # Set losses
    rm1.daily_pnl = -3000.0  # -3%
    rm2.daily_pnl = -2500.0  # -2.5%
    # Total: -$5500 = -5.5% of $100k

    grm.register_strategy("strategy_1", rm1)
    grm.register_strategy("strategy_2", rm2)

    # Initialize start equity
    grm.global_daily_stats["start_equity"] = 100000.0

    # Check (should fail with 5% limit)
    can_trade, reason = grm.check_global_daily_loss(100000.0, max_daily_loss_pct=5.0)

    assert can_trade is False
    assert "GLOBAL daily loss limit exceeded" in reason
    assert grm.global_daily_stats["strategies_halted"] is True


def test_global_risk_manager_is_trading_halted():
    """Test is_trading_halted method."""
    grm = GlobalRiskManager()

    assert grm.is_trading_halted() is False

    grm.global_daily_stats["strategies_halted"] = True

    assert grm.is_trading_halted() is True


def test_can_trade_sell_bypasses_max_positions(risk_manager):
    """A SELL (exposure-reducing) must not be blocked by position caps -
    otherwise the bot gets trapped fully invested with no signal-based exit."""
    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="SELL",
        account_equity=100000.0,
        current_positions_count=5,  # at per-strategy limit
        total_portfolio_positions=10,  # at portfolio limit
    )

    assert can_trade is True


def test_can_trade_sell_exempt_from_kill_switch(risk_manager, monkeypatch):
    """Audit bug 2.6 (2026-07-14): SELLs are exposure-reducing, so the
    TRADING_PAUSED kill switch no longer blocks them - blocking a
    strategy-driven exit while paused just traps the position. Hard
    stop-loss/take-profit/trailing-stop exits already bypassed can_trade()
    entirely via OrderManager.check_exits(); this closes the gap for
    signal-driven exits too. (Previously this test asserted the opposite -
    the bug this fix closes.)"""
    monkeypatch.setenv("TRADING_PAUSED", "true")

    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="SELL",
        account_equity=100000.0,
        current_positions_count=1,
        total_portfolio_positions=1,
    )

    assert can_trade is True


def test_can_trade_buy_still_blocked_by_kill_switch(risk_manager, monkeypatch):
    """The kill switch still blocks new entries (BUYs)."""
    monkeypatch.setenv("TRADING_PAUSED", "true")

    can_trade, reason = risk_manager.can_trade(
        ticker="AAPL",
        signal="BUY",
        account_equity=100000.0,
        current_positions_count=0,
        total_portfolio_positions=0,
    )

    assert can_trade is False
    assert "TRADING_PAUSED" in reason
