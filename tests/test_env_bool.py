"""Regression tests for audit bug 2.1 (2026-07-13): three inconsistent
boolean-env-var parsers, each of which silently parsed whitespace-padded
truthy values (e.g. " true ") to False - flipping ALPACA_PAPER to live
trading, DRY_RUN to real orders, and TRADING_PAUSED to a fail-open kill
switch. Consolidated into alphalive.utils.env_bool.parse_bool_env /
read_bool_env, used by run.py, config.py, risk_manager.py, and health.py.
"""

import os

import pytest

from alphalive.utils.env_bool import parse_bool_env, read_bool_env

def test_garbage_raises_instead_of_silently_defaulting():
    """The core of bug 2.1: a malformed/ambiguous value must never silently
    resolve to a boolean (in either direction) - it must fail loudly."""
    with pytest.raises(ValueError, match="TRADING_PAUSED"):
        parse_bool_env("garbage", var_name="TRADING_PAUSED", default=False)


class TestCriticalFlagIntegration:
    """Bug 2.1's three specific named call sites: ALPACA_PAPER (run.py,
    config.py), DRY_RUN (run.py, config.py), TRADING_PAUSED
    (config.py, risk_manager.py, health.py) must all use the shared parser
    and resolve whitespace-padded/malformed input consistently.
    """

    def test_alpaca_paper_whitespace_does_not_silently_enable_live_trading(
        self, monkeypatch
    ):
        monkeypatch.setenv("ALPACA_PAPER", " true ")
        assert read_bool_env("ALPACA_PAPER", default=True) is True

    def test_dry_run_whitespace_does_not_silently_place_real_orders(self, monkeypatch):
        monkeypatch.setenv("DRY_RUN", " true ")
        assert read_bool_env("DRY_RUN", default=False) is True

    def test_trading_paused_whitespace_does_not_fail_open(self, monkeypatch):
        monkeypatch.setenv("TRADING_PAUSED", "true ")
        assert read_bool_env("TRADING_PAUSED", default=False) is True

    def test_risk_manager_blocks_trading_on_malformed_trading_paused(self, monkeypatch):
        """can_trade() must never raise out to the caller and must never
        silently treat a malformed TRADING_PAUSED as "not paused" - it
        blocks the trade and reports why."""
        from alphalive.execution.risk_manager import RiskManager
        from alphalive.strategy_schema import Risk, Execution, SafetyLimits

        monkeypatch.setenv("TRADING_PAUSED", "maybe")

        risk = RiskManager(
            strategy_name="test",
            risk_config=Risk(
                stop_loss_pct=2.0,
                take_profit_pct=5.0,
                max_position_size_pct=10.0,
                max_daily_loss_pct=3.0,
                max_open_positions=5,
                portfolio_max_positions=10,
                trailing_stop_enabled=False,
                commission_per_trade=0.0,
            ),
            execution_config=Execution(order_type="market", cooldown_bars=1),
            safety_limits=SafetyLimits(),
        )

        can_trade, reason = risk.can_trade(
            ticker="AAPL",
            signal="BUY",
            account_equity=100000.0,
            current_positions_count=0,
            total_portfolio_positions=0,
            current_bar=100,
        )
        assert can_trade is False
        assert "malformed" in reason.lower() or "TRADING_PAUSED" in reason
