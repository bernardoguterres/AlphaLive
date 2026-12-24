"""
Pytest Configuration and Shared Fixtures

Provides reusable test fixtures for AlphaLive tests.
"""

import json
import os as _os
import socket as _socket
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from alphalive.broker.base_broker import Account, Order
from alphalive.strategy_schema import StrategySchema


@pytest.fixture
def sample_strategy_config():
    """
    Load example strategy configuration.

    Returns:
        StrategySchema instance
    """
    config_path = Path(__file__).parent.parent / "configs" / "example_strategy.json"

    with open(config_path) as f:
        config_dict = json.load(f)

    return StrategySchema(**config_dict)


@pytest.fixture
def mock_broker():
    """
    Create a mock broker with standard responses.

    Returns:
        Mock broker instance
    """
    broker = Mock()

    # Mock account
    broker.get_account.return_value = Account(
        equity=100000.0,
        cash=50000.0,
        buying_power=200000.0,
        portfolio_value=100000.0,
        long_market_value=50000.0,
        short_market_value=0.0,
        daytrade_count=0,
        pattern_day_trader=False,
    )

    # Mock positions (empty by default)
    broker.get_positions.return_value = []

    # Mock get_position (None by default)
    broker.get_position.return_value = None

    # Mock market open
    broker.is_market_open.return_value = True

    # Mock place_order
    _default_order = Order(
        id="order_123",
        symbol="AAPL",
        qty=10.0,
        side="buy",
        order_type="market",
        limit_price=None,
        status="filled",
        filled_qty=10.0,
        filled_avg_price=150.0,
        submitted_at=datetime.now(),
        filled_at=datetime.now(),
    )
    broker.place_order.return_value = _default_order
    # place_market_order/place_limit_order: used by OrderManager.execute_signal
    # and close_position (2026-09-11 pass 3 - close_position now places an
    # ordinary market SELL rather than calling a separate close-position
    # endpoint), so tests using this shared fixture need a realistic Order
    # back, not an unconfigured Mock whose numeric fields would crash
    # float()/comparisons in the real code paths.
    broker.place_market_order.return_value = _default_order
    broker.place_limit_order.return_value = _default_order

    # Mock get_bars
    broker.get_bars.return_value = [
        {
            "timestamp": datetime.now(),
            "open": 150.0,
            "high": 152.0,
            "low": 149.0,
            "close": 151.0,
            "volume": 1000000,
        }
    ]

    return broker


@pytest.fixture
def sample_strategy_dict():
    """
    Sample strategy configuration as dictionary.

    Returns:
        Dictionary matching StrategySchema
    """
    return {
        "schema_version": "1.0",
        "strategy": {
            "name": "ma_crossover",
            "parameters": {"fast_period": 10, "slow_period": 20},
            "description": "Test strategy",
        },
        "ticker": "AAPL",
        "timeframe": "1Day",
        "risk": {
            "stop_loss_pct": 2.0,
            "take_profit_pct": 5.0,
            "max_position_size_pct": 10.0,
            "max_daily_loss_pct": 3.0,
            "max_open_positions": 5,
            "portfolio_max_positions": 10,
            "trailing_stop_enabled": False,
            "trailing_stop_pct": 3.0,
            "commission_per_trade": 0.0,
        },
        "execution": {
            "order_type": "market",
            "limit_offset_pct": 0.1,
            "cooldown_bars": 1,
        },
        "safety_limits": {
            "max_trades_per_day": 20,
            "max_api_calls_per_hour": 500,
            "signal_generation_timeout_seconds": 5.0,
            "broker_degraded_mode_threshold_failures": 3,
        },
        "metadata": {
            "exported_from": "AlphaLab",
            "exported_at": "2024-01-01T00:00:00Z",
            "alphalab_version": "0.1.0",
            "backtest_id": "test_123",
            "backtest_period": {"start": "2020-01-01", "end": "2023-12-31"},
            "performance": {
                "sharpe_ratio": 1.5,
                "sortino_ratio": 2.0,
                "total_return_pct": 25.0,
                "max_drawdown_pct": -10.0,
                "win_rate_pct": 55.0,
                "profit_factor": 1.8,
                "total_trades": 50,
                "calmar_ratio": 2.5,
            },
        },
    }


# ---------------------------------------------------------------------------
# Network guard (2026-10): no test may reach a real external service
# (broker, Telegram, OpenAI, SEC, Yahoo). Loopback stays allowed for the
# local broker simulator and in-process servers. Added after finding that a
# notifier test's background retry thread outlived its httpx.post patch and
# sent a real request to api.telegram.org (with a dummy token -> 404).
# ---------------------------------------------------------------------------

_REAL_CONNECT = _socket.socket.connect
_REAL_CONNECT_EX = _socket.socket.connect_ex


def _is_loopback(address) -> bool:
    if isinstance(address, tuple) and address:
        host = str(address[0])
        return host in ("127.0.0.1", "::1", "localhost") or host.startswith("127.")
    return True  # unix-domain sockets


def _guarded_connect(self, address):
    if not _is_loopback(address):
        raise ConnectionRefusedError(f"test network guard: blocked {address}")
    return _REAL_CONNECT(self, address)


def _guarded_connect_ex(self, address):
    if not _is_loopback(address):
        return 111  # ECONNREFUSED
    return _REAL_CONNECT_EX(self, address)


# Installed for the whole session and never undone: background threads
# (notifier retries, listeners) can outlive the test that started them.
_socket.socket.connect = _guarded_connect
_socket.socket.connect_ex = _guarded_connect_ex

# A proxy set in the environment usually listens on loopback, so requests left
# through it (Telegram and Alpaca were reached this way). Point every proxy
# variable at a closed port instead. Child processes inherit this, which is
# their only guard: the socket patch above does not reach them.
for _name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    _os.environ[_name] = _os.environ[_name.lower()] = "http://127.0.0.1:9"
for _name in ("NO_PROXY", "no_proxy"):
    _os.environ[_name] = "127.0.0.1,localhost,::1"
