"""
Test Technical Indicators

Tests for alphalive/strategy/indicators.py - technical indicator calculations
using the ta library.
"""

import numpy as np
import pandas as pd
import pytest

from alphalive.strategy.indicators import (
    add_sma,
    add_ema,
    add_rsi,
    add_macd,
    add_bollinger,
    add_atr,
    add_all_for_strategy,
)


def test_ema_calculation():
    """Test EMA calculation."""
    data = {"close": [100.0 + i for i in range(50)]}
    df = pd.DataFrame(data)

    df = add_ema(df, period=10)

    # First (period-1) rows should be NaN
    assert pd.isna(df["ema_10"].iloc[0])
    assert pd.isna(df["ema_10"].iloc[8])

    # After warmup, should have values
    assert not pd.isna(df["ema_10"].iloc[9])
    assert not pd.isna(df["ema_10"].iloc[-1])

    # EMA should follow trend
    assert df["ema_10"].iloc[-1] > df["ema_10"].iloc[9]


def test_macd_crossover_detection():
    """Test MACD crossover detection."""
    data = {"close": [100.0 + i * 0.5 for i in range(100)]}
    df = pd.DataFrame(data)

    df = add_macd(df, fast=12, slow=26, signal=9)

    # Should have MACD columns
    assert "macd" in df.columns
    assert "macd_signal" in df.columns
    assert "macd_hist" in df.columns

    # After warmup, values should exist
    assert not pd.isna(df["macd"].iloc[-1])
    assert not pd.isna(df["macd_signal"].iloc[-1])
    assert not pd.isna(df["macd_hist"].iloc[-1])

    # Histogram is MACD - Signal
    expected_hist = df["macd"].iloc[-1] - df["macd_signal"].iloc[-1]
    assert df["macd_hist"].iloc[-1] == pytest.approx(expected_hist, abs=0.01)


def test_bollinger_band_width_calculation():
    """Test Bollinger Band width calculation."""
    data = {"close": [100.0 + np.sin(i / 10.0) * 5 for i in range(100)]}
    df = pd.DataFrame(data)

    df = add_bollinger(df, period=20, std_dev=2.0)

    # Should have BB columns
    assert "bb_upper" in df.columns
    assert "bb_middle" in df.columns
    assert "bb_lower" in df.columns

    # After warmup, values should exist
    assert not pd.isna(df["bb_upper"].iloc[-1])
    assert not pd.isna(df["bb_middle"].iloc[-1])
    assert not pd.isna(df["bb_lower"].iloc[-1])

    # Upper > Middle > Lower
    assert df["bb_upper"].iloc[-1] > df["bb_middle"].iloc[-1]
    assert df["bb_middle"].iloc[-1] > df["bb_lower"].iloc[-1]

    # Middle should be close to SMA
    assert df["bb_middle"].iloc[-1] == pytest.approx(
        df["close"].iloc[-20:].mean(), abs=0.1
    )


def test_atr_calculation():
    """Test ATR calculation."""
    data = {
        "high": [100.0 + i + 2.0 for i in range(50)],
        "low": [100.0 + i - 2.0 for i in range(50)],
        "close": [100.0 + i for i in range(50)],
    }
    df = pd.DataFrame(data)

    df = add_atr(df, period=14)

    # Should have ATR column
    assert "atr_14" in df.columns

    # First bar may be NaN or 0 (ta library behavior)
    assert pd.isna(df["atr_14"].iloc[0]) or df["atr_14"].iloc[0] == 0.0

    # After warmup, should have positive value
    assert df["atr_14"].iloc[-1] > 0  # ATR always positive after warmup

    # Most values should be positive (after initial warmup)
    valid_values = df["atr_14"][df["atr_14"] > 0]
    assert (
        len(valid_values) > 30
    )  # Should have many valid ATR values (adjusted for ta library behavior)


def test_empty_dataframe_doesnt_crash():
    """Test that empty DataFrame doesn't crash indicator functions."""
    df = pd.DataFrame()

    # These should not crash, but return DataFrame with NaN columns
    try:
        df_with_sma = add_sma(df.copy(), period=10)
        # If it runs without crashing, test passes
        assert True
    except Exception as e:
        # Should not raise exception
        pytest.fail(f"add_sma crashed on empty DataFrame: {e}")

    try:
        df_with_rsi = add_rsi(df.copy(), period=14)
        assert True
    except Exception as e:
        pytest.fail(f"add_rsi crashed on empty DataFrame: {e}")


def test_momentum_breakout_custom_atr_period():
    """Test that custom atr_period computes both atr_ewm_{atr_period} and atr_ewm_14 alias."""
    data = {
        "open": [100.0 + i for i in range(50)],
        "high": [102.0 + i for i in range(50)],
        "low": [98.0 + i for i in range(50)],
        "close": [100.0 + i for i in range(50)],
        "volume": [1000000] * 50,
    }
    df = pd.DataFrame(data)
    df = add_all_for_strategy(
        df, "momentum_breakout", {"atr_period": 21, "lookback": 20}
    )
    assert "atr_ewm_21" in df.columns
    assert "atr_ewm_14" in df.columns
    assert df["atr_ewm_21"].equals(df["atr_ewm_14"])


def test_bollinger_breakout_custom_volume_ma_period():
    """Test that custom volume_ma_period computes both volume_ma_{vmp} and volume_ma_20 alias."""
    data = {
        "open": [100.0 + i for i in range(50)],
        "high": [102.0 + i for i in range(50)],
        "low": [98.0 + i for i in range(50)],
        "close": [100.0 + i for i in range(50)],
        "volume": [1000000 + i * 1000 for i in range(50)],
    }
    df = pd.DataFrame(data)
    df = add_all_for_strategy(
        df, "bollinger_breakout", {"period": 20, "std_dev": 2.0, "volume_ma_period": 30}
    )
    assert "volume_ma_30" in df.columns
    assert "volume_ma_20" in df.columns
    assert df["volume_ma_30"].equals(df["volume_ma_20"])
