"""
Test Market Data Fetcher (B8)

Tests for MarketDataFetcher with caching, validation, and rate limiting.
"""

import time
import pytest
import pandas as pd
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from unittest.mock import Mock, patch, MagicMock

from alphalive.utils.market_holidays import is_nyse_early_close
from alphalive.data.market_data import MarketDataFetcher, DataStaleError
from alpaca.common.exceptions import APIError as AlpacaAPIError

ET = ZoneInfo("America/New_York")


def _daily_bar_dates(periods):
    # Daily Alpaca bars use local midnight. Reusing the wall-clock time can
    # produce ambiguous or nonexistent timestamps across a DST transition.
    return pd.date_range(end=datetime.now(ET).date(), periods=periods, tz=ET)


@pytest.fixture
def mock_alpaca_client():
    """Create a mock Alpaca client."""
    with patch(
        "alphalive.data.market_data.StockHistoricalDataClient"
    ) as mock_client_class:
        mock_client = Mock()
        mock_client_class.return_value = mock_client
        yield mock_client


@pytest.fixture
def sample_bars_data():
    """Generate sample bar data for testing."""
    dates = _daily_bar_dates(101)

    df = pd.DataFrame(
        {
            "open": [150.0 + i * 0.5 for i in range(len(dates))],
            "high": [151.0 + i * 0.5 for i in range(len(dates))],
            "low": [149.0 + i * 0.5 for i in range(len(dates))],
            "close": [150.5 + i * 0.5 for i in range(len(dates))],
            "volume": [1000000 + i * 1000 for i in range(len(dates))],
        },
        index=dates,
    )

    # Create MultiIndex (symbol, timestamp) as Alpaca returns
    df.index = pd.MultiIndex.from_product(
        [["AAPL"], df.index], names=["symbol", "timestamp"]
    )

    return df


def test_sample_bars_cross_fall_back_when_run_at_1_am(request):
    now = datetime(2026, 11, 28, 1, 23, tzinfo=ET)
    with patch(f"{__name__}.datetime", wraps=datetime) as clock:
        clock.now.return_value = now
        bars = request.getfixturevalue("sample_bars_data")

    dates = bars.index.get_level_values("timestamp")
    assert len(dates) == 101
    assert dates[-1].date() == now.date()
    assert set(dates.hour) == {0}


@pytest.fixture
def market_data_fetcher(mock_alpaca_client):
    """Create MarketDataFetcher instance with mocked client."""
    fetcher = MarketDataFetcher(api_key="test_key", secret_key="test_secret")
    fetcher.client = mock_alpaca_client
    return fetcher


def test_market_data_fetcher_initialization():
    """Test MarketDataFetcher initialization."""
    with patch("alphalive.data.market_data.StockHistoricalDataClient"):
        fetcher = MarketDataFetcher(api_key="test_key", secret_key="test_secret")

        assert fetcher.cache == {}
        assert fetcher.cache_ttl_seconds == 300


def test_get_latest_bars_success(
    market_data_fetcher, mock_alpaca_client, sample_bars_data
):
    """Test successful bar fetching."""
    # Mock the bars response
    mock_bars = Mock()
    mock_bars.df = sample_bars_data
    mock_alpaca_client.get_stock_bars.return_value = mock_bars

    result = market_data_fetcher.get_latest_bars("AAPL", "1Day", lookback_bars=200)

    assert isinstance(result, pd.DataFrame)
    assert len(result) <= 200  # Should be truncated to lookback_bars
    assert list(result.columns) == ["open", "high", "low", "close", "volume"]
    assert result.index.tz is not None  # Timezone-aware

    # Verify API was called
    mock_alpaca_client.get_stock_bars.assert_called_once()

    # Verify caching
    assert "AAPL" in market_data_fetcher.cache
    assert market_data_fetcher.cache["AAPL"]["timeframe"] == "1Day"


@pytest.mark.parametrize("value", [0.0, -1.0, float("nan"), float("inf")])
@pytest.mark.parametrize("column", ["open", "high", "low", "close"])
def test_bar_with_an_impossible_price_is_left_out(
    market_data_fetcher, mock_alpaca_client, sample_bars_data, column, value, caplog
):
    """One close of 0 distorted every indicator for weeks: in a comparison it
    hid 12 of 2,800 exits and added 7 entries."""
    clean = sample_bars_data.copy()
    bad = clean.index[60]
    sample_bars_data.loc[bad, column] = value
    mock_alpaca_client.get_stock_bars.return_value = Mock(df=sample_bars_data)

    result = market_data_fetcher.get_latest_bars("AAPL", "1Day", lookback_bars=200)

    assert bad[1] not in result.index
    others = clean.droplevel(0).drop(index=bad[1])
    pd.testing.assert_series_equal(
        result["close"],
        others["close"].loc[result.index],
        check_names=False,
        check_freq=False,
    )
    assert "impossible price" in caplog.text


def test_newest_bar_with_an_impossible_price_counts_as_missing(
    market_data_fetcher, mock_alpaca_client
):
    """Then the check waits for the corrected bar, as for a late one."""
    days = pd.bdate_range("2023-10-02", "2024-01-11", tz=ET)
    df = pd.DataFrame(
        {c: 100.0 for c in ("open", "high", "low", "close")} | {"volume": 1e6},
        index=days,
    )
    df.iloc[-1, df.columns.get_loc("close")] = 0.0
    mock_alpaca_client.get_stock_bars.return_value = Mock(df=df)
    with patch("alphalive.data.market_data.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2024, 1, 12, 9, 35, tzinfo=ET)
        result = market_data_fetcher.get_latest_bars("AAPL", "1Day", lookback_bars=50)
    assert result.index[-1].date().isoformat() == "2024-01-10"
    assert result.attrs["missing_bar"].date().isoformat() == "2024-01-11"


def test_get_latest_bars_from_cache(market_data_fetcher, sample_bars_data):
    """Test cache hit on second request."""
    # Manually populate cache
    df = sample_bars_data.copy()
    if isinstance(df.index, pd.MultiIndex):
        df = df.reset_index(level=0, drop=True)
    df = df.rename(columns=str.lower)

    market_data_fetcher.cache["AAPL"] = {
        "bars": df.tail(200),
        "timestamp": datetime.now(ET),
        "timeframe": "1Day",
        "lookback_bars": 200,
    }

    # Request should hit cache
    result = market_data_fetcher.get_latest_bars("AAPL", "1Day", lookback_bars=200)

    assert isinstance(result, pd.DataFrame)
    # Client should not be called (cache hit)
    market_data_fetcher.client.get_stock_bars.assert_not_called()


def test_get_latest_bars_cache_miss_timeframe_mismatch(
    market_data_fetcher, mock_alpaca_client, sample_bars_data
):
    """Test cache miss when timeframe doesn't match."""
    # Cache daily data
    df = sample_bars_data.copy()
    if isinstance(df.index, pd.MultiIndex):
        df = df.reset_index(level=0, drop=True)
    df = df.rename(columns=str.lower)

    market_data_fetcher.cache["AAPL"] = {
        "bars": df.tail(200),
        "timestamp": datetime.now(ET),
        "timeframe": "1Day",
    }

    # Mock the bars response
    mock_bars = Mock()
    mock_bars.df = sample_bars_data
    mock_alpaca_client.get_stock_bars.return_value = mock_bars

    # Request hourly data - should miss cache. (The daily sample data is
    # stale as hourly data, so the fetch itself may legitimately raise;
    # this test is only about the cache miss.)
    try:
        market_data_fetcher.get_latest_bars("AAPL", "1Hour", lookback_bars=200)
    except DataStaleError:
        pass

    # Client should be called (cache miss)
    mock_alpaca_client.get_stock_bars.assert_called_once()


def test_get_latest_bars_cache_expired(
    market_data_fetcher, mock_alpaca_client, sample_bars_data
):
    """Test cache expiration after TTL."""
    # Cache data with old timestamp
    df = sample_bars_data.copy()
    if isinstance(df.index, pd.MultiIndex):
        df = df.reset_index(level=0, drop=True)
    df = df.rename(columns=str.lower)

    market_data_fetcher.cache["AAPL"] = {
        "bars": df.tail(200),
        "timestamp": datetime.now(ET) - timedelta(seconds=400),  # Older than TTL (300s)
        "timeframe": "1Day",
    }

    # Mock the bars response
    mock_bars = Mock()
    mock_bars.df = sample_bars_data
    mock_alpaca_client.get_stock_bars.return_value = mock_bars

    # Request should miss cache (expired)
    result = market_data_fetcher.get_latest_bars("AAPL", "1Day", lookback_bars=200)

    # Client should be called
    mock_alpaca_client.get_stock_bars.assert_called_once()


def test_get_latest_bars_empty_data(market_data_fetcher, mock_alpaca_client):
    """Test error handling for empty data."""
    # Mock empty response
    mock_bars = Mock()
    mock_bars.df = pd.DataFrame()
    mock_alpaca_client.get_stock_bars.return_value = mock_bars

    with pytest.raises(ValueError, match="No data returned"):
        market_data_fetcher.get_latest_bars("AAPL", "1Day")


def test_get_latest_bars_insufficient_bars(market_data_fetcher, mock_alpaca_client):
    """Test error when insufficient bars returned."""
    # Mock response with only 10 bars (less than minimum 20)
    dates = _daily_bar_dates(11)

    df = pd.DataFrame(
        {
            "open": [150.0] * len(dates),
            "high": [151.0] * len(dates),
            "low": [149.0] * len(dates),
            "close": [150.5] * len(dates),
            "volume": [1000000] * len(dates),
        },
        index=dates,
    )

    df.index = pd.MultiIndex.from_product(
        [["AAPL"], df.index], names=["symbol", "timestamp"]
    )

    mock_bars = Mock()
    mock_bars.df = df
    mock_alpaca_client.get_stock_bars.return_value = mock_bars

    # 11 days in range; today's bar is dropped unless the session has closed
    with pytest.raises(ValueError, match=r"only 1[01] bars"):
        market_data_fetcher.get_latest_bars("AAPL", "1Day", lookback_bars=200)


def test_data_stale_error_15min(market_data_fetcher, mock_alpaca_client):
    """Test DataStaleError for 15Min timeframe."""
    # Last bar STARTED 60 min ago (ended 45 min ago): more than one full
    # 15-min interval + 5 min grace past its completion -> stale.
    now = datetime(2026, 10, 14, 13, 0, tzinfo=ET)
    stale_time = now - timedelta(minutes=60)
    dates = pd.date_range(
        start=stale_time - timedelta(hours=10), end=stale_time, freq="15min"
    )

    df = pd.DataFrame(
        {
            "open": [150.0] * len(dates),
            "high": [151.0] * len(dates),
            "low": [149.0] * len(dates),
            "close": [150.5] * len(dates),
            "volume": [1000000] * len(dates),
        },
        index=dates,
    )

    df.index = pd.MultiIndex.from_product(
        [["AAPL"], df.index], names=["symbol", "timestamp"]
    )

    mock_bars = Mock()
    mock_bars.df = df
    mock_alpaca_client.get_stock_bars.return_value = mock_bars

    with patch("alphalive.data.market_data.datetime", wraps=datetime) as clock:
        clock.now.return_value = now
        with pytest.raises(
            DataStaleError, match="past its last completed bar.*limit: 20 min"
        ):
            market_data_fetcher.get_latest_bars("AAPL", "15Min", lookback_bars=30)


def test_data_stale_error_1hour(market_data_fetcher, mock_alpaca_client):
    """Test DataStaleError for 1Hour timeframe."""
    # Last bar started 3h ago (ended 2h ago) -> beyond 60 + 15 min.
    now = datetime(2026, 10, 14, 13, 0, tzinfo=ET)
    stale_time = now - timedelta(hours=3)
    dates = pd.date_range(
        start=stale_time - timedelta(hours=50), end=stale_time, freq="1h"
    )

    df = pd.DataFrame(
        {
            "open": [150.0] * len(dates),
            "high": [151.0] * len(dates),
            "low": [149.0] * len(dates),
            "close": [150.5] * len(dates),
            "volume": [1000000] * len(dates),
        },
        index=dates,
    )

    df.index = pd.MultiIndex.from_product(
        [["AAPL"], df.index], names=["symbol", "timestamp"]
    )

    mock_bars = Mock()
    mock_bars.df = df
    mock_alpaca_client.get_stock_bars.return_value = mock_bars

    with patch("alphalive.data.market_data.datetime", wraps=datetime) as clock:
        clock.now.return_value = now
        with pytest.raises(
            DataStaleError, match="past its last completed bar.*limit: 75 min"
        ):
            market_data_fetcher.get_latest_bars("AAPL", "1Hour", lookback_bars=30)


def test_get_current_price_success(market_data_fetcher, mock_alpaca_client):
    """Test successful current price fetching."""
    mock_trade = Mock()
    mock_trade.price = 150.75
    mock_alpaca_client.get_stock_latest_trade.return_value = {"AAPL": mock_trade}

    price = market_data_fetcher.get_current_price("AAPL")

    assert price == 150.75
    mock_alpaca_client.get_stock_latest_trade.assert_called_once()


def test_get_current_price_never_falls_back_to_adjusted_cached_close(
    market_data_fetcher, mock_alpaca_client, sample_bars_data
):
    """Cached bars are adjusted completed-bar closes, not an executable raw
    price; a failed latest-trade call must raise rather than return them."""
    # Populate cache
    df = sample_bars_data.copy()
    if isinstance(df.index, pd.MultiIndex):
        df = df.reset_index(level=0, drop=True)
    df = df.rename(columns=str.lower)

    market_data_fetcher.cache["AAPL"] = {
        "bars": df.tail(200),
        "timestamp": datetime.now(ET),
        "timeframe": "1Day",
    }

    # Mock API failure
    mock_alpaca_client.get_stock_latest_trade.side_effect = Exception("API timeout")

    with pytest.raises(Exception, match="latest trade unavailable"):
        market_data_fetcher.get_current_price("AAPL")


@pytest.mark.parametrize("price", [0.0, -1.0, float("nan"), float("inf")])
def test_get_current_price_rejects_unusable_price(
    market_data_fetcher, mock_alpaca_client, price
):
    """0 would trigger a stop-loss on a healthy position and NaN would disable
    it. Raising makes the exit check use the broker's own price instead."""
    mock_alpaca_client.get_stock_latest_trade.return_value = {"AAPL": Mock(price=price)}
    with pytest.raises(Exception, match="Unable to get current price"):
        market_data_fetcher.get_current_price("AAPL")


def test_get_current_price_no_fallback(market_data_fetcher, mock_alpaca_client):
    """Test exception when API fails and no cache."""
    mock_alpaca_client.get_stock_latest_trade.side_effect = Exception("API timeout")

    with pytest.raises(Exception, match="Unable to get current price"):
        market_data_fetcher.get_current_price("AAPL")


def test_fetch_with_retry_rate_limit(market_data_fetcher):
    """Test retry logic for 429 rate limit."""

    # Create a custom exception class that behaves like AlpacaAPIError
    class MockAlpacaError(Exception):
        def __init__(self, status_code, headers=None):
            super().__init__("Rate limited")
            self.status_code = status_code
            self.response = Mock()
            self.response.headers = headers or {}

    mock_func = Mock()

    # First two calls fail with 429, third succeeds
    error1 = MockAlpacaError(429, {"Retry-After": "1"})
    error2 = MockAlpacaError(429, {"Retry-After": "1"})

    mock_func.side_effect = [error1, error2, "success"]

    with patch("time.sleep") as mock_sleep:
        # Patch AlpacaAPIError to catch our mock exception
        with patch("alphalive.data.market_data.AlpacaAPIError", MockAlpacaError):
            result = market_data_fetcher._fetch_with_retry(mock_func, max_retries=3)

            assert result == "success"
            assert mock_func.call_count == 3
            assert mock_sleep.call_count == 2  # Slept twice before third attempt
            # Should have slept for 1 second each time (from Retry-After header)
            assert mock_sleep.call_args_list[0][0][0] == 1
            assert mock_sleep.call_args_list[1][0][0] == 1


def test_fetch_with_retry_server_error(market_data_fetcher):
    """Test retry logic for 5xx server errors."""

    # Create a custom exception class that behaves like AlpacaAPIError
    class MockAlpacaError(Exception):
        def __init__(self, status_code):
            super().__init__("Server error")
            self.status_code = status_code

    mock_func = Mock()

    # First two calls fail with 500, third succeeds
    error1 = MockAlpacaError(500)
    error2 = MockAlpacaError(500)

    mock_func.side_effect = [error1, error2, "success"]

    with patch("time.sleep") as mock_sleep:
        # Patch AlpacaAPIError to catch our mock exception
        with patch("alphalive.data.market_data.AlpacaAPIError", MockAlpacaError):
            result = market_data_fetcher._fetch_with_retry(mock_func, max_retries=3)

            assert result == "success"
            assert mock_func.call_count == 3
            # Exponential backoff: 2s, 4s
            assert mock_sleep.call_count == 2
            assert mock_sleep.call_args_list[0][0][0] == 2
            assert mock_sleep.call_args_list[1][0][0] == 4


def test_fetch_with_retry_non_retryable_error(market_data_fetcher):
    """Test that 4xx errors (except 429) are not retried."""

    # Create a custom exception class that behaves like AlpacaAPIError
    class MockAlpacaError(Exception):
        def __init__(self, status_code):
            super().__init__("Bad request")
            self.status_code = status_code

    mock_func = Mock()

    error = MockAlpacaError(400)
    mock_func.side_effect = error

    with patch("alphalive.data.market_data.AlpacaAPIError", MockAlpacaError):
        # Should raise the error immediately
        with pytest.raises(MockAlpacaError):
            market_data_fetcher._fetch_with_retry(mock_func, max_retries=3)

        # Should fail immediately, no retries
        assert mock_func.call_count == 1


def test_fetch_with_retry_max_retries_exhausted(market_data_fetcher):
    """Test that retries are exhausted after max_retries."""

    # Create a custom exception class that behaves like AlpacaAPIError
    class MockAlpacaError(Exception):
        def __init__(self, status_code, headers=None):
            super().__init__("Rate limited")
            self.status_code = status_code
            self.response = Mock()
            self.response.headers = headers or {}

    mock_func = Mock()

    # Make it fail every time
    error1 = MockAlpacaError(429, {"Retry-After": "1"})
    error2 = MockAlpacaError(429, {"Retry-After": "1"})
    error3 = MockAlpacaError(429, {"Retry-After": "1"})

    mock_func.side_effect = [error1, error2, error3]

    with patch("time.sleep"):
        with patch("alphalive.data.market_data.AlpacaAPIError", MockAlpacaError):
            # Should raise after exhausting retries
            with pytest.raises(MockAlpacaError):
                market_data_fetcher._fetch_with_retry(mock_func, max_retries=3)

            # Should try 3 times then give up
            assert mock_func.call_count == 3


def test_clear_cache_specific_ticker(market_data_fetcher):
    """Test clearing cache for specific ticker."""
    market_data_fetcher.cache = {
        "AAPL": {"bars": pd.DataFrame(), "timestamp": datetime.now(ET)},
        "MSFT": {"bars": pd.DataFrame(), "timestamp": datetime.now(ET)},
    }

    market_data_fetcher.clear_cache("AAPL")

    assert "AAPL" not in market_data_fetcher.cache
    assert "MSFT" in market_data_fetcher.cache


def test_clear_cache_all(market_data_fetcher):
    """Test clearing all cache."""
    market_data_fetcher.cache = {
        "AAPL": {"bars": pd.DataFrame(), "timestamp": datetime.now(ET)},
        "MSFT": {"bars": pd.DataFrame(), "timestamp": datetime.now(ET)},
    }

    market_data_fetcher.clear_cache()

    assert market_data_fetcher.cache == {}


def test_map_timeframe(market_data_fetcher):
    """Test timeframe mapping."""
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    # Test 1Day
    tf = market_data_fetcher._map_timeframe("1Day")
    assert tf.amount == 1
    assert tf.unit == TimeFrameUnit.Day

    # Test 1Hour
    tf = market_data_fetcher._map_timeframe("1Hour")
    assert tf.amount == 1
    assert tf.unit == TimeFrameUnit.Hour

    # Test 15Min
    tf = market_data_fetcher._map_timeframe("15Min")
    assert tf.amount == 15
    assert tf.unit == TimeFrameUnit.Minute


def test_map_timeframe_invalid(market_data_fetcher):
    """Test invalid timeframe raises error."""
    with pytest.raises(ValueError, match="Unsupported timeframe"):
        market_data_fetcher._map_timeframe("5Min")


# ---------------------------------------------------------------------------
# Completed-bar / adjustment policy (2026-10 repair)
# ---------------------------------------------------------------------------


def _daily(dates):
    return pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0},
        index=pd.DatetimeIndex(dates).tz_localize(ET),
    )


def test_partial_daily_bar_dropped_before_close():
    df = _daily(["2026-10-13", "2026-10-14", "2026-10-15"])
    now = datetime(2026, 10, 15, 9, 35, tzinfo=ET)
    out = MarketDataFetcher._drop_incomplete_bars(df, "1Day", now)
    assert list(out.index.date.astype(str)) == ["2026-10-13", "2026-10-14"]


def test_daily_bar_kept_after_session_close():
    df = _daily(["2026-10-14", "2026-10-15"])
    now = datetime(2026, 10, 15, 16, 1, tzinfo=ET)
    out = MarketDataFetcher._drop_incomplete_bars(df, "1Day", now)
    assert len(out) == 2


def test_incomplete_intraday_bar_dropped():
    idx = pd.DatetimeIndex(
        ["2026-10-15 09:30", "2026-10-15 09:45", "2026-10-15 10:00"]
    ).tz_localize(ET)
    df = pd.DataFrame({"close": [1, 2, 3]}, index=idx)
    now = datetime(2026, 10, 15, 10, 7, tzinfo=ET)
    out = MarketDataFetcher._drop_incomplete_bars(df, "15Min", now)
    assert list(out["close"]) == [1, 2]


def test_bars_requested_with_full_adjustment(
    market_data_fetcher, mock_alpaca_client, sample_bars_data
):
    from alpaca.data.enums import Adjustment

    mock_bars = Mock()
    mock_bars.df = sample_bars_data
    mock_alpaca_client.get_stock_bars.return_value = mock_bars
    market_data_fetcher.get_latest_bars("AAPL", "1Day", lookback_bars=50)
    req = mock_alpaca_client.get_stock_bars.call_args[0][0]
    assert req.adjustment == Adjustment.ALL


# ---------------------------------------------------------------------------
# Intraday bars around the open: nights, weekends and holidays are no delay
# ---------------------------------------------------------------------------


def _intraday(fetcher, client, timeframe, last_bar, now):
    """The answer to a request at `now` when `last_bar` is the newest bar."""
    step = "15min" if timeframe == "15Min" else "1h"
    index = pd.date_range(end=pd.Timestamp(last_bar, tz=ET), periods=60, freq=step)
    bars = pd.DataFrame(
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1000},
        index=pd.MultiIndex.from_product([["AAPL"], index]),
    )
    client.get_stock_bars.return_value = Mock(df=bars)
    with patch("alphalive.data.market_data.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.fromisoformat(now).replace(tzinfo=ET)
        return fetcher.get_latest_bars("AAPL", timeframe, lookback_bars=40)


@pytest.mark.parametrize(
    "timeframe, last_bar, now",
    [
        ("15Min", "2026-10-14 15:45", "2026-10-15T09:30:05"),
        ("15Min", "2026-10-14 15:45", "2026-10-15T09:44:59"),
        ("1Hour", "2026-10-14 15:00", "2026-10-15T09:30:05"),
        ("1Hour", "2026-10-14 15:00", "2026-10-15T09:59:59"),
        ("15Min", "2026-10-16 15:45", "2026-10-19T09:31:00"),  # weekend
        ("15Min", "2026-11-25 15:45", "2026-11-27T09:31:00"),  # Thanksgiving
        ("1Hour", "2026-11-27 12:00", "2026-11-30T09:31:00"),  # closed at 13:00
        ("15Min", "2026-11-27 12:45", "2026-11-30T09:31:00"),
        ("1Hour", "2026-10-30 15:00", "2026-11-02T09:31:00"),  # clocks went back
        ("15Min", "2026-10-14 15:45", "2026-10-15T07:00:00"),
    ],
)
def test_last_bar_of_the_session_before_is_current_at_the_open(
    market_data_fetcher, mock_alpaca_client, timeframe, last_bar, now
):
    bars = _intraday(market_data_fetcher, mock_alpaca_client, timeframe, last_bar, now)
    assert bars.index[-1] == pd.Timestamp(last_bar, tz=ET)
    assert "missing_bar" not in bars.attrs


@pytest.mark.parametrize(
    "timeframe, last_bar, now",
    [
        ("15Min", "2026-10-14 15:15", "2026-10-15T09:30:05"),
        ("15Min", "2026-10-14 15:45", "2026-10-15T09:51:00"),
        ("1Hour", "2026-10-14 13:00", "2026-10-15T09:30:05"),
        ("1Hour", "2026-10-14 15:00", "2026-10-15T10:46:00"),
        ("15Min", "2026-10-13 15:45", "2026-10-15T09:30:05"),
        ("15Min", "2026-11-24 15:45", "2026-11-27T09:30:05"),
        ("15Min", "2026-10-14 12:45", "2026-10-15T09:30:05"),  # not an early close
        ("15Min", "2026-10-14 15:15", "2026-10-14T18:00:00"),
    ],
)
def test_intraday_data_that_lacks_trading_time_is_stale(
    market_data_fetcher, mock_alpaca_client, timeframe, last_bar, now
):
    with pytest.raises(DataStaleError, match="trading minutes past"):
        _intraday(market_data_fetcher, mock_alpaca_client, timeframe, last_bar, now)


@pytest.mark.parametrize(
    "timeframe, last_bar, now, missing",
    [
        ("15Min", "2026-10-14 15:30", "2026-10-15T09:30:05", "2026-10-14 15:45"),
        ("1Hour", "2026-10-14 14:00", "2026-10-15T09:30:05", "2026-10-14 15:00"),
        ("15Min", "2026-11-27 12:30", "2026-11-30T09:30:05", "2026-11-27 12:45"),
        ("15Min", "2026-10-14 15:45", "2026-10-15T09:45:05", "2026-10-15 09:30"),
        ("1Hour", "2026-10-14 15:00", "2026-10-15T10:00:05", "2026-10-15 09:00"),
    ],
)
def test_late_last_bar_of_the_session_before_is_reported_as_missing(
    market_data_fetcher, mock_alpaca_client, timeframe, last_bar, now, missing
):
    bars = _intraday(market_data_fetcher, mock_alpaca_client, timeframe, last_bar, now)
    assert bars.attrs["missing_bar"] == pd.Timestamp(missing, tz=ET)


def test_early_closes_of_the_exchange():
    """Published by the NYSE for these years."""
    days = {
        d.date().isoformat()
        for d in pd.date_range("2018-01-01", "2027-12-31")
        if is_nyse_early_close(d.date())
    }
    assert days == {
        "2018-07-03", "2018-11-23", "2018-12-24",
        "2019-07-03", "2019-11-29", "2019-12-24",
        "2020-11-27", "2020-12-24",
        "2021-11-26",
        "2022-11-25",
        "2023-07-03", "2023-11-24",
        "2024-07-03", "2024-11-29", "2024-12-24",
        "2025-07-03", "2025-11-28", "2025-12-24",
        "2026-11-27", "2026-12-24",
        "2027-11-26",
    }  # fmt: skip
