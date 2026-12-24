"""
Test Broker Implementation

Tests for BaseBroker interface and AlpacaBroker implementation.
"""

import pytest
from unittest.mock import Mock, patch, MagicMock
from datetime import datetime

from alphalive.broker.base_broker import (
    BaseBroker,
    Position,
    Order,
    Account,
    BrokerError,
    AuthenticationError,
    OrderError,
)


def test_alpaca_broker_live_mode():
    """Test AlpacaBroker live mode URL."""
    from alphalive.broker.alpaca_broker import AlpacaBroker

    broker = AlpacaBroker(api_key="test_key", secret_key="test_secret", paper=False)

    assert broker.base_url == "https://api.alpaca.markets"


def test_alpaca_broker_validate_order_params():
    """Test AlpacaBroker order parameter validation."""
    from alphalive.broker.alpaca_broker import AlpacaBroker

    broker = AlpacaBroker(api_key="test", secret_key="test", paper=True)

    # Valid params - should not raise
    broker._validate_order_params("AAPL", 10, "buy")

    # Invalid symbol
    with pytest.raises(ValueError, match="Symbol must be a non-empty string"):
        broker._validate_order_params("", 10, "buy")

    # Invalid qty (zero)
    with pytest.raises(ValueError, match="Quantity must be a positive number"):
        broker._validate_order_params("AAPL", 0, "buy")

    # Invalid qty (negative)
    with pytest.raises(ValueError, match="Quantity must be a positive number"):
        broker._validate_order_params("AAPL", -10, "buy")

    # Invalid side
    with pytest.raises(ValueError, match="Side must be 'buy' or 'sell'"):
        broker._validate_order_params("AAPL", 10, "invalid")

    # Invalid limit price (zero)
    with pytest.raises(ValueError, match="Limit price must be a positive number"):
        broker._validate_order_params("AAPL", 10, "buy", limit_price=0)

    # Invalid limit price (negative)
    with pytest.raises(ValueError, match="Limit price must be a positive number"):
        broker._validate_order_params("AAPL", 10, "buy", limit_price=-10.0)


def _make_api_error(message, status_code):
    """Build an alpaca APIError whose .status_code resolves to the given code."""
    from alpaca.common.exceptions import APIError

    http_error = Mock()
    http_error.response = Mock(status_code=status_code)
    return APIError(message, http_error=http_error)


@patch("alphalive.broker.alpaca_broker.TradingClient")
@patch("alphalive.broker.alpaca_broker.StockHistoricalDataClient")
def test_alpaca_broker_retry_logic(mock_data_client, mock_trading_client):
    """Test AlpacaBroker retry logic with exponential backoff."""
    from alphalive.broker.alpaca_broker import AlpacaBroker

    broker = AlpacaBroker(api_key="test", secret_key="test", paper=True)

    # Test successful retry after transient error
    mock_func = Mock(
        side_effect=[
            _make_api_error("Rate limited", 429),
            _make_api_error("Rate limited", 429),
            "success",
        ]
    )

    with patch("time.sleep"):  # Mock sleep to speed up test
        result = broker._retry_with_backoff(mock_func)
        assert result == "success"
        assert mock_func.call_count == 3

    # Test fatal error (no retry)
    mock_func = Mock(side_effect=_make_api_error("Invalid credentials", 401))

    with pytest.raises(AuthenticationError):
        broker._retry_with_backoff(mock_func)

    # Should only call once (no retry)
    assert mock_func.call_count == 1


def test_get_historical_bars_invalid_timeframe():
    """Test get_historical_bars raises error for invalid timeframe."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from alphalive.broker.alpaca_broker import AlpacaBroker

    ET = ZoneInfo("America/New_York")
    broker = AlpacaBroker(api_key="test", secret_key="test", paper=True)
    broker.connected = True
    broker.trading_client = Mock()
    broker.data_client = Mock()

    start = datetime(2024, 1, 1, tzinfo=ET)
    end = datetime(2024, 1, 5, tzinfo=ET)

    with pytest.raises(ValueError, match="Unsupported timeframe"):
        broker.get_historical_bars("AAPL", "invalid", start, end)


@patch("alphalive.broker.alpaca_broker.StockHistoricalDataClient")
def test_get_historical_bars_empty_data(mock_data_client):
    """Test get_historical_bars raises error when no data returned."""
    import pandas as pd
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from alphalive.broker.alpaca_broker import AlpacaBroker

    ET = ZoneInfo("America/New_York")
    broker = AlpacaBroker(api_key="test", secret_key="test", paper=True)
    broker.connected = True
    broker.trading_client = Mock()
    broker.data_client = mock_data_client.return_value

    # Mock empty response
    mock_bars = Mock()
    mock_bars.df = pd.DataFrame()
    broker.data_client.get_stock_bars.return_value = mock_bars

    start = datetime(2024, 1, 1, tzinfo=ET)
    end = datetime(2024, 1, 5, tzinfo=ET)

    with pytest.raises(ValueError, match="No historical data returned"):
        broker.get_historical_bars("AAPL", "1Day", start, end)
