"""
Extended AlpacaBroker Method Tests

Covers connect(), account/position fetching, order placement/cancellation,
market hours, and bar fetching - all against a mocked alpaca-py SDK.
Never touches the real Alpaca API.
"""

import pytest
from unittest.mock import Mock, patch
from datetime import datetime

from alphalive.broker.alpaca_broker import AlpacaBroker
from alphalive.broker.base_broker import (
    BrokerError,
    AuthenticationError,
    OrderError,
)
from alpaca.common.exceptions import APIError


def _api_error(message, status_code):
    """Build an alpaca APIError whose .status_code resolves to the given code."""
    http_error = Mock()
    http_error.response = Mock(status_code=status_code)
    return APIError(message, http_error=http_error)


def _mock_account():
    account = Mock()
    account.status = "ACTIVE"
    account.equity = "100000.00"
    account.cash = "50000.00"
    account.buying_power = "200000.00"
    account.portfolio_value = "100000.00"
    account.long_market_value = "50000.00"
    account.short_market_value = "0.00"
    account.daytrade_count = 0
    account.pattern_day_trader = False
    return account


def _connected_broker(monkeypatch=None):
    broker = AlpacaBroker(api_key="test", secret_key="test", paper=True)
    broker.connected = True
    broker.trading_client = Mock()
    broker.data_client = Mock()
    return broker


# ---------------------------------------------------------------------------
# connect()
# ---------------------------------------------------------------------------


@patch("alphalive.broker.alpaca_broker.StockHistoricalDataClient")
@patch("alphalive.broker.alpaca_broker.TradingClient")
def test_connect_auth_failure(mock_trading_client_cls, mock_data_client_cls):
    mock_trading_client_cls.return_value.get_account.side_effect = _api_error(
        "bad creds", 401
    )

    broker = AlpacaBroker(api_key="bad", secret_key="bad", paper=True)

    with pytest.raises(AuthenticationError):
        broker.connect()
    assert broker.connected is False


# ---------------------------------------------------------------------------
# get_account()
# ---------------------------------------------------------------------------


def test_get_account_not_connected():
    broker = AlpacaBroker(api_key="test", secret_key="test", paper=True)
    with pytest.raises(BrokerError, match="Not connected"):
        broker.get_account()


def test_get_account_failure_wraps_error():
    broker = _connected_broker()
    broker.trading_client.get_account.side_effect = RuntimeError("network down")

    with pytest.raises(BrokerError):
        broker.get_account()


def test_get_account_handles_null_daytrade_count():
    broker = _connected_broker()
    account = _mock_account()
    account.daytrade_count = None
    broker.trading_client.get_account.return_value = account

    result = broker.get_account()

    assert result.daytrade_count == 0


# ---------------------------------------------------------------------------
# get_position() / get_all_positions()
# ---------------------------------------------------------------------------


def _mock_alpaca_position(symbol="AAPL", qty="10"):
    pos = Mock()
    pos.symbol = symbol
    pos.qty = qty
    pos.avg_entry_price = "150.00"
    pos.current_price = "155.00"
    pos.unrealized_pl = "50.00"
    pos.unrealized_plpc = "0.0333"
    pos.market_value = "1550.00"
    return pos


def test_get_all_positions_error():
    broker = _connected_broker()
    broker.trading_client.get_all_positions.side_effect = RuntimeError("boom")

    with pytest.raises(BrokerError):
        broker.get_all_positions()


# ---------------------------------------------------------------------------
# place_market_order() / place_limit_order()
# ---------------------------------------------------------------------------


def _mock_alpaca_order(order_id="order-1", status="new", order_type="market"):
    from alpaca.trading.enums import OrderSide, OrderType as AlpacaOrderType

    order = Mock()
    order.id = order_id
    order.symbol = "AAPL"
    order.qty = "10"
    order.side = OrderSide.BUY
    order.order_type = (
        AlpacaOrderType.MARKET if order_type == "market" else AlpacaOrderType.LIMIT
    )
    order.limit_price = None
    order.status = Mock(value=status)
    order.filled_qty = "0"
    order.filled_avg_price = None
    order.submitted_at = datetime.now()
    order.filled_at = None
    return order


def test_place_limit_order_invalid_price():
    broker = _connected_broker()

    with pytest.raises(ValueError):
        broker.place_limit_order("AAPL", 10, "buy", -1.0)


# ---------------------------------------------------------------------------
# cancel_order()
# ---------------------------------------------------------------------------


def test_cancel_order_not_found_returns_false():
    """Method-specific 404 behavior: cancel_order() returns False (does not
    raise) when the order is already filled/canceled/missing. Also verifies
    the _NOT_FOUND sentinel correctly disambiguates this from a legitimate
    successful None result from cancel_order_by_id()."""
    broker = _connected_broker()
    broker.trading_client.cancel_order_by_id.side_effect = _api_error("not found", 404)

    result = broker.cancel_order("order-1")

    assert result is False


# ---------------------------------------------------------------------------
# get_order_status()
# ---------------------------------------------------------------------------


def test_get_order_status_found():
    broker = _connected_broker()
    broker.trading_client.get_order_by_id.return_value = _mock_alpaca_order(
        status="filled"
    )

    order = broker.get_order_status("order-1")

    assert order.status == "filled"


def test_get_order_status_not_found():
    """Method-specific 404 behavior: get_order_status() returns None (does
    not raise) when the order id is unknown to Alpaca."""
    broker = _connected_broker()
    broker.trading_client.get_order_by_id.side_effect = _api_error("not found", 404)

    order = broker.get_order_status("order-1")

    assert order is None


# ---------------------------------------------------------------------------
# close_position()
# ---------------------------------------------------------------------------


def test_close_position_success():
    broker = _connected_broker()
    broker.trading_client.get_open_position.return_value = _mock_alpaca_position()
    broker.trading_client.close_position.return_value = _mock_alpaca_order()

    order = broker.close_position("AAPL")

    assert order.symbol == "AAPL"
    broker.trading_client.close_position.assert_called_once_with("AAPL")


def test_close_position_no_position_raises_value_error():
    """Method-specific 404 behavior: close_position() raises ValueError (not
    None/False like get_position()/cancel_order()) when there is no open
    position for the symbol -- it delegates to get_position() internally and
    translates that method's None result into a ValueError."""
    broker = _connected_broker()
    broker.trading_client.get_open_position.side_effect = _api_error("not found", 404)

    with pytest.raises(ValueError, match="No position found"):
        broker.close_position("AAPL")

    broker.trading_client.close_position.assert_not_called()


def test_close_position_api_error_wraps_as_order_error():
    """Confirms close_position() wires _execute() with error_cls=OrderError
    for the close_position API call itself, and that the outer
    ValueError/OrderError/Exception handling in close_position() re-raises
    that OrderError without double-wrapping it."""
    broker = _connected_broker()
    broker.trading_client.get_open_position.return_value = _mock_alpaca_position()
    broker.trading_client.close_position.side_effect = _api_error("rejected", 422)

    with pytest.raises(OrderError) as exc_info:
        broker.close_position("AAPL")

    # Message should appear exactly once -- proof there's no double-wrapping
    # from both _execute() and the outer except-block wrapping the same error.
    assert str(exc_info.value).count("Failed to close position") == 1


# ---------------------------------------------------------------------------
# is_market_open() / get_market_hours()
# ---------------------------------------------------------------------------


def test_is_market_open_false():
    broker = _connected_broker()
    broker.trading_client.get_clock.return_value = Mock(is_open=False)

    assert broker.is_market_open() is False


def test_is_market_open_error():
    broker = _connected_broker()
    broker.trading_client.get_clock.side_effect = RuntimeError("boom")

    with pytest.raises(BrokerError):
        broker.is_market_open()


def test_get_market_hours():
    broker = _connected_broker()
    clock = Mock(
        is_open=True,
        next_open=datetime(2024, 1, 2, 9, 30),
        next_close=datetime(2024, 1, 2, 16, 0),
        timestamp=datetime(2024, 1, 2, 10, 0),
    )
    broker.trading_client.get_clock.return_value = clock

    hours = broker.get_market_hours()

    assert hours["is_open"] is True
    assert hours["next_open"] == clock.next_open


def test_get_market_hours_error():
    broker = _connected_broker()
    broker.trading_client.get_clock.side_effect = RuntimeError("boom")

    with pytest.raises(BrokerError):
        broker.get_market_hours()


# ---------------------------------------------------------------------------
# get_bars()
# ---------------------------------------------------------------------------


def test_get_bars_success():
    broker = _connected_broker()

    bar = Mock(
        timestamp=datetime(2024, 1, 2, 9, 30),
        open=150.0,
        high=151.0,
        low=149.0,
        close=150.5,
        volume=1000,
    )
    broker.data_client.get_stock_bars.return_value = {"AAPL": [bar]}

    result = broker.get_bars("AAPL", "1Day")

    assert len(result) == 1
    assert result[0]["close"] == 150.5
    assert result[0]["volume"] == 1000


def test_get_bars_symbol_missing_returns_empty():
    broker = _connected_broker()
    broker.data_client.get_stock_bars.return_value = {}

    result = broker.get_bars("AAPL", "1Day")

    assert result == []


def test_get_bars_invalid_timeframe():
    broker = _connected_broker()

    with pytest.raises(ValueError, match="Unsupported timeframe"):
        broker.get_bars("AAPL", "3Min")


def test_get_bars_unexpected_error():
    broker = _connected_broker()
    broker.data_client.get_stock_bars.side_effect = RuntimeError("boom")

    with pytest.raises(BrokerError):
        broker.get_bars("AAPL", "1Day")


# ---------------------------------------------------------------------------
# _retry_with_backoff() additional paths
# ---------------------------------------------------------------------------


def test_retry_with_backoff_server_error_exhausts_retries():
    broker = _connected_broker()
    mock_func = Mock(side_effect=_api_error("server error", 500))

    with patch("time.sleep"):
        with pytest.raises(BrokerError):
            broker._retry_with_backoff(mock_func)

    assert mock_func.call_count == broker.MAX_RETRIES


def test_retry_with_backoff_rate_limit_exhausts_retries():
    broker = _connected_broker()
    mock_func = Mock(side_effect=_api_error("rate limited", 429))

    from alphalive.broker.base_broker import RateLimitError

    with patch("time.sleep"):
        with pytest.raises(RateLimitError):
            broker._retry_with_backoff(mock_func)

    assert mock_func.call_count == broker.MAX_RETRIES


# ---------------------------------------------------------------------------
# Additional edge cases for higher-value coverage
# ---------------------------------------------------------------------------


def test_get_historical_bars_multiindex_and_tz_naive():
    """Alpaca sometimes returns a MultiIndex(symbol, timestamp) DataFrame with
    a tz-naive index - both need to be normalized before returning to callers."""
    import pandas as pd

    broker = _connected_broker()

    dates = pd.date_range("2024-01-02", periods=3, freq="D")
    idx = pd.MultiIndex.from_arrays(
        [["AAPL"] * len(dates), dates], names=["symbol", "timestamp"]
    )
    mock_df = pd.DataFrame(
        {
            "Open": [150.0, 151.0, 152.0],
            "High": [151.0, 152.0, 153.0],
            "Low": [149.0, 150.0, 151.0],
            "Close": [150.5, 151.5, 152.5],
            "Volume": [1000, 1100, 1200],
        },
        index=idx,
    )
    mock_bars = Mock()
    mock_bars.df = mock_df
    broker.data_client.get_stock_bars.return_value = mock_bars

    df = broker.get_historical_bars(
        "AAPL", "1Day", datetime(2024, 1, 1), datetime(2024, 1, 5)
    )

    assert "close" in df.columns
    assert df.index.tz is not None
    assert not isinstance(df.index, pd.MultiIndex)


def test_get_historical_bars_unexpected_error_wraps_as_broker_error():
    broker = _connected_broker()
    broker.data_client.get_stock_bars.side_effect = RuntimeError("boom")

    with pytest.raises(BrokerError):
        broker.get_historical_bars(
            "AAPL", "1Day", datetime(2024, 1, 1), datetime(2024, 1, 5)
        )


# ---------------------------------------------------------------------------
# Fractional order validation
# ---------------------------------------------------------------------------


def test_validate_order_params_rejects_fractional_limit_qty():
    broker = AlpacaBroker(api_key="k", secret_key="s", paper=True)
    with pytest.raises(ValueError, match="[Ff]ractional"):
        broker._validate_order_params("SPY", 0.166, "buy", limit_price=100.0)
    # Whole-share limit orders still fine
    broker._validate_order_params("SPY", 5, "buy", limit_price=100.0)
    broker._validate_order_params("SPY", 5.0, "buy", limit_price=100.0)


def test_validate_order_params_rejects_nonpositive_qty():
    broker = AlpacaBroker(api_key="k", secret_key="s", paper=True)
    for bad in (0, -1, 0.0, -0.5, True):
        with pytest.raises(ValueError):
            broker._validate_order_params("SPY", bad, "buy")


# ---------------------------------------------------------------------------
# client_order_id (idempotency key) threading
# ---------------------------------------------------------------------------
