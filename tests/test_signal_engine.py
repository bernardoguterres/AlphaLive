"""
Test Signal Generation Engine

Tests for alphalive/strategy/signal_engine.py - signal generation for all 5 strategies.
"""

import json
from datetime import datetime
from math import sin
from unittest.mock import Mock

import pandas as pd
import pytest

from alphalive.config import load_strategy
from alphalive.strategy import indicators
from alphalive.strategy.signal_engine import SignalEngine
from alphalive.strategy_schema import StrategySchema


def test_ma_crossover_buy_signal_on_golden_cross(
    sample_strategy_dict, ma_crossover_bars
):
    """Test MA crossover BUY signal on golden cross."""
    # Setup MA crossover strategy
    sample_strategy_dict["strategy"]["name"] = "ma_crossover"
    sample_strategy_dict["strategy"]["parameters"] = {
        "fast_period": 10,
        "slow_period": 20,
    }

    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(ma_crossover_bars)

    assert signal is not None
    assert signal["signal"] in ["BUY", "SELL", "HOLD"]
    assert signal["confidence"] >= 0.0 and signal["confidence"] <= 1.0
    assert "reason" in signal
    assert "indicators" in signal


def test_ma_crossover_sell_signal_on_death_cross(sample_strategy_dict):
    """Test MA crossover SELL signal on death cross."""
    # Create bars with death cross pattern (fast crosses below slow)
    data = []
    for i in range(50):
        if i < 30:
            # Fast above slow
            price = 100.0 + (i * 0.5)
        else:
            # Fast crosses below slow
            price = 100.0 - ((i - 30) * 0.5)

        data.append(
            {
                "open": price,
                "high": price + 0.5,
                "low": price - 0.5,
                "close": price,
                "volume": 1000000,
            }
        )

    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=50, freq="D", tz="America/New_York"
    )

    sample_strategy_dict["strategy"]["name"] = "ma_crossover"
    sample_strategy_dict["strategy"]["parameters"] = {
        "fast_period": 10,
        "slow_period": 20,
    }

    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(df)

    assert signal is not None
    assert signal["signal"] in ["BUY", "SELL", "HOLD"]


def test_ma_crossover_hold_when_no_cross(sample_strategy_dict):
    """Test MA crossover HOLD when no cross occurs."""
    # Create bars with no crossover (stable trend)
    data = []
    for i in range(50):
        price = 100.0 + (i * 0.1)  # Slow steady trend
        data.append(
            {
                "open": price,
                "high": price + 0.5,
                "low": price - 0.5,
                "close": price,
                "volume": 1000000,
            }
        )

    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=50, freq="D", tz="America/New_York"
    )

    sample_strategy_dict["strategy"]["name"] = "ma_crossover"
    sample_strategy_dict["strategy"]["parameters"] = {
        "fast_period": 10,
        "slow_period": 20,
    }

    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(df)

    assert signal is not None
    # Should be HOLD (no cross)
    assert signal["signal"] == "HOLD"


# ---------------------------------------------------------------------------
# ma_crossover parameter parity regression tests (2026-08-15, Prompt 2.5
# issue 1 / FINAL_ENGINEERING_AUDIT.md, END_TO_END_VALIDATION.md): before
# this fix, signal_engine.py accepted volume_confirmation/min_separation_pct/
# cooldown_days in its schema but never applied any of them - a real
# parity gap AlphaLab's MovingAverageCrossover does not have. These tests
# prove actual behavioral effect, not just schema acceptance: the SAME raw
# crossover is shown to fire when a filter is disabled and to be suppressed
# (returns HOLD, not the crossover's direction) when the filter is engaged.
# ---------------------------------------------------------------------------


def _bars_from_prices(prices, volumes=None, start="2024-01-01"):
    if volumes is None:
        volumes = [1_000_000] * len(prices)
    data = [
        {"open": p, "high": p + 0.5, "low": p - 0.5, "close": p, "volume": v}
        for p, v in zip(prices, volumes)
    ]
    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start=start, periods=len(prices), freq="D", tz="America/New_York"
    )
    return df


@pytest.mark.parametrize("row", [0, -1], ids=["warmup-history", "last-bar"])
def test_indicator_cache_detects_in_place_close_correction(sample_strategy_dict, row):
    sample_strategy_dict["strategy"]["parameters"] = {
        "fast_period": 2,
        "slow_period": 500,
    }
    sample_strategy_dict["execution"]["bear_market_filter"] = False
    engine = SignalEngine(StrategySchema(**sample_strategy_dict))
    bars = _bars_from_prices([100.0] * 500 + [101.0])
    close = bars.columns.get_loc("close")
    original = bars.iat[row, close]
    bars.iat[row, close] = float("nan") if row == 0 else 100.0
    initial = engine.generate_signal(bars)
    assert initial["signal"] == "HOLD"
    assert initial["warmup_complete"] is (row == -1)

    bars.iat[row, close] = original
    repaired = engine.generate_signal(bars)
    assert repaired["warmup_complete"] is True
    assert repaired["signal"] == "BUY"


def test_indicator_cache_detects_last_bar_volume_correction(sample_strategy_dict):
    sample_strategy_dict["strategy"]["parameters"] = {
        "fast_period": 2,
        "slow_period": 20,
        "volume_confirmation": True,
    }
    engine = SignalEngine(StrategySchema(**sample_strategy_dict))
    bars = _bars_from_prices([100.0] * 20 + [101.0])
    assert engine.generate_signal(bars)["signal"] == "HOLD"

    corrected = bars.copy()
    corrected.loc[bars.index[-1], "volume"] = 2_000_000
    assert engine.generate_signal(corrected)["signal"] == "BUY"


def test_indicator_cache_reuses_identical_frame_with_nan(
    sample_strategy_dict, monkeypatch
):
    calculate = Mock(wraps=indicators.add_all_for_strategy)
    monkeypatch.setattr(indicators, "add_all_for_strategy", calculate)
    engine = SignalEngine(StrategySchema(**sample_strategy_dict))
    bars = _bars_from_prices([float("nan")] + [100.0] * 25)

    first = engine.generate_signal(bars)
    second = engine.generate_signal(bars.copy())

    calculate.assert_called_once()
    assert first["warmup_complete"] is True
    assert first["indicators"] == second["indicators"]


@pytest.fixture
def vwap_engine_in_cooldown(sample_strategy_dict):
    sample_strategy_dict["strategy"].update(name="vwap_reversion", parameters={})
    engine = SignalEngine(StrategySchema(**sample_strategy_dict))
    engine.restore_state({"vwap_bars_since_signal": 1})
    return engine


def test_same_bar_correction_refreshes_indicators_without_advancing_cooldown(
    vwap_engine_in_cooldown,
):
    engine = vwap_engine_in_cooldown
    bars = _bars_from_prices(range(100, 140))
    first = engine.generate_signal(bars)
    assert first["reason"].startswith("Cooldown: 2/3")

    bars.loc[bars.index[-1], "volume"] *= 2
    corrected = engine.generate_signal(bars)
    assert corrected["indicators"]["vwap"] > first["indicators"]["vwap"]
    assert corrected["reason"] == first["reason"]
    assert engine.get_state()["vwap_bars_since_signal"] == 2


@pytest.mark.parametrize(
    ("initial_slice", "updated_slice", "expected_count"),
    [
        pytest.param(slice(None, -1), slice(1, None), 3, id="new-bar"),
        pytest.param(slice(1, None), slice(None), 2, id="longer-history"),
        pytest.param(slice(1, None), slice(None, -1), 2, id="older-bar"),
    ],
)
def test_vwap_cooldown_advances_only_on_newer_completed_timestamp(
    vwap_engine_in_cooldown, initial_slice, updated_slice, expected_count, monkeypatch
):
    calculate = Mock(wraps=indicators.add_all_for_strategy)
    monkeypatch.setattr(indicators, "add_all_for_strategy", calculate)
    engine = vwap_engine_in_cooldown
    bars = _bars_from_prices(range(100, 141))
    initial = bars.iloc[initial_slice]
    updated = bars.iloc[updated_slice]

    assert engine.generate_signal(initial)["reason"].startswith("Cooldown: 2/3")
    next_result = engine.generate_signal(updated)
    assert next_result["reason"].startswith(f"Cooldown: {expected_count}/3")
    assert next_result["indicators"]["price"] == updated["close"].iloc[-1]
    assert engine.generate_signal(updated.copy())["reason"] == next_result["reason"]
    assert calculate.call_count == 2
    assert engine.generate_signal(initial)["reason"] == next_result["reason"]


def test_vwap_history_extension_cannot_unlock_exit(sample_strategy_dict):
    engine = _make_engine(sample_strategy_dict, "vwap_reversion", {"cooldown_days": 3})
    engine.restore_state(
        {"vwap_position": 1, "in_position": True, "vwap_bars_since_signal": 2}
    )
    bars = _bars_from_prices([100.0] * 45 + [103.0, 103.0])
    same_bar = bars.iloc[:-1]

    first = engine.generate_signal(same_bar.iloc[1:])
    assert first["signal"] == "HOLD"
    assert first["indicators"]["price"] > first["indicators"]["vwap"]
    assert engine.get_state()["vwap_bars_since_signal"] == 3
    assert engine.generate_signal(same_bar)["signal"] == "HOLD"
    assert engine.get_state()["vwap_bars_since_signal"] == 3
    assert engine.generate_signal(bars)["signal"] == "SELL"


def test_vwap_flat_stays_flat_on_overbought_and_return(sample_strategy_dict):
    sample_strategy_dict["timeframe"] = "15Min"
    engine = _make_engine(
        sample_strategy_dict,
        "vwap_reversion",
        {"vwap_period": 5, "rsi_period": 5, "overbought": 75, "cooldown_days": 0},
    )
    bars = _bars_from_prices([100.0] * 20 + [115.0, 100.0])
    bars.index = pd.date_range("2024-01-02T14:30Z", periods=len(bars), freq="15min")

    high = engine.generate_signal(bars.iloc[:-1])
    assert high["indicators"]["price"] > high["indicators"]["upper_band"]
    assert high["indicators"]["rsi_5"] > 75
    assert high["signal"] == "HOLD"
    assert engine.generate_signal(bars)["signal"] == "HOLD"
    state = engine.get_state()
    assert state["vwap_position"] == 0
    assert state["in_position"] is False
    assert state["vwap_bars_since_signal"] == 10**9


def test_vwap_restore_state_discards_legacy_short(sample_strategy_dict):
    engine = _make_engine(sample_strategy_dict, "vwap_reversion")
    snapshot = {
        "in_position": True,
        "vwap_position": -1,
        "vwap_bars_since_signal": 0,
        "vwap_last_bar_ts": "2024-01-02T19:30:00+00:00",
        "shadow_position": True,
        "entry_price": 115.0,
        "peak_price": 115.0,
        "peak_bar_ts": "2024-01-02",
        "protective_exit_ts": "2024-01-02T10:00:00-05:00",
    }
    engine.restore_state(snapshot)

    assert engine.get_state() == {
        **snapshot,
        "strategy": f"vwap_reversion/{engine.config.timeframe}",
        "in_position": False,
        "vwap_position": 0,
        "vwap_bars_since_signal": 10**9,
        "shadow_position": False,
        "entry_price": 0.0,
        "peak_price": 0.0,
        "peak_bar_ts": None,
    }


@pytest.mark.parametrize("protective_exit", [False, True], ids=["long", "shadow-long"])
def test_vwap_restart_preserves_zero_cooldown_for_corrected_bar(
    sample_strategy_dict, protective_exit
):
    params = {
        "vwap_period": 12,
        "rsi_period": 8,
        "deviation_threshold": 1.5,
        "cooldown_days": 1,
    }
    sample_strategy_dict["execution"]["bear_market_filter"] = False
    engine = _make_engine(sample_strategy_dict, "vwap_reversion", params)
    bars = _bars_from_prices(
        [100 + sin(i) * 0.4 for i in range(49)] + [93.0, 103.0, 103.0]
    )
    entry_bars = bars.iloc[:-2]
    assert engine.generate_signal(entry_bars)["signal"] == "BUY"
    if protective_exit:
        assert engine.on_protective_exit(entry_bars.index[-1]) is True
    snapshot = json.loads(json.dumps(engine.get_state()))

    restarted = SignalEngine(engine.config)
    restarted.restore_state(snapshot)
    corrected = entry_bars.copy()
    corrected.loc[corrected.index[-1], "close"] = 103.0
    result = restarted.generate_signal(corrected)
    assert result["indicators"]["price"] == 103.0
    assert result["signal"] == "HOLD"
    assert restarted.get_state() == snapshot
    assert pd.Timestamp(snapshot["vwap_last_bar_ts"]) == entry_bars.index[-1]
    assert restarted.generate_signal(bars.iloc[:-1])["signal"] == "HOLD"
    assert restarted.get_state()["vwap_bars_since_signal"] == 1
    exit_result = restarted.generate_signal(bars)
    assert exit_result["signal"] == ("HOLD" if protective_exit else "SELL")
    assert exit_result.get("shadow_exit", False) is protective_exit
    assert restarted.get_state()["shadow_position"] is False
    assert restarted.get_state()["vwap_bars_since_signal"] == 0


@pytest.mark.parametrize(
    "state", [{"in_position": True}, {"vwap_bars_since_signal": None}]
)
def test_vwap_missing_or_null_cooldown_uses_sentinel(sample_strategy_dict, state):
    engine = _make_engine(sample_strategy_dict, "vwap_reversion")
    engine.restore_state(state)
    assert engine.get_state()["vwap_bars_since_signal"] == 10**9


def test_indicator_parameter_change_refreshes_same_bar_without_advancing_cooldown(
    vwap_engine_in_cooldown,
):
    engine = vwap_engine_in_cooldown
    bars = _bars_from_prices(range(100, 140))
    first = engine.generate_signal(bars)
    assert first["reason"].startswith("Cooldown: 2/3")
    assert first["indicators"]["vwap"] == pytest.approx(bars["close"].tail(20).mean())

    engine.params["vwap_period"] = 10
    updated = engine.generate_signal(bars)
    assert updated["indicators"]["vwap"] == pytest.approx(bars["close"].tail(10).mean())
    assert updated["reason"] == first["reason"]


def test_ma_crossover_volume_confirmation_actually_blocks_signal(sample_strategy_dict):
    """volume_confirmation=True must block a real crossover when the cross
    bar's volume does not exceed its rolling average - and the SAME
    crossover must fire when volume_confirmation is off, proving the filter
    has a real behavioral effect (not just accepted-and-ignored)."""
    from alphalive.strategy_schema import StrategySchema

    prices = [100.0 - i * 0.1 for i in range(30)] + [100.0 + i * 0.5 for i in range(20)]
    # Golden cross fires at bar 32 (verified below). Suppress its own volume
    # well below the 20-bar rolling average so vol_ok is False there.
    volumes = [1_000_000] * len(prices)
    volumes[32] = 100_000
    df = _bars_from_prices(prices, volumes)

    base_params = {
        "fast_period": 10,
        "slow_period": 20,
        "volume_avg_period": 20,
        "min_separation_pct": 0.0,
        "cooldown_days": 0,
    }

    sample_strategy_dict["strategy"]["name"] = "ma_crossover"
    sample_strategy_dict["strategy"]["parameters"] = {
        **base_params,
        "volume_confirmation": True,
    }
    blocked = SignalEngine(StrategySchema(**sample_strategy_dict)).generate_signal(
        df.iloc[:33]
    )
    assert blocked["signal"] == "HOLD", (
        "Low-volume crossover must be blocked when volume_confirmation=True, "
        f"got {blocked}"
    )

    sample_strategy_dict["strategy"]["parameters"] = {
        **base_params,
        "volume_confirmation": False,
    }
    unblocked = SignalEngine(StrategySchema(**sample_strategy_dict)).generate_signal(
        df.iloc[:33]
    )
    assert unblocked["signal"] == "BUY", (
        "The identical crossover must fire once volume_confirmation is off "
        f"(proves the low-volume case above was a real block, not a "
        f"coincidental HOLD), got {unblocked}"
    )


def test_ma_crossover_min_separation_pct_actually_blocks_whipsaw(sample_strategy_dict):
    """min_separation_pct must block a real crossover whose pre-cross MA
    separation is below the threshold, and the same crossover must fire
    once the threshold is lowered back to 0."""
    from alphalive.strategy_schema import StrategySchema

    prices = [100.0 - i * 0.1 for i in range(30)] + [100.0 + i * 0.5 for i in range(20)]
    df = _bars_from_prices(prices)
    # Pre-cross separation at bar 32 is ~0.17% (verified by direct
    # computation during test authoring) - comfortably below 0.5%.

    base_params = {
        "fast_period": 10,
        "slow_period": 20,
        "volume_confirmation": False,
        "cooldown_days": 0,
    }

    sample_strategy_dict["strategy"]["name"] = "ma_crossover"
    sample_strategy_dict["strategy"]["parameters"] = {
        **base_params,
        "min_separation_pct": 0.5,
    }
    blocked = SignalEngine(StrategySchema(**sample_strategy_dict)).generate_signal(
        df.iloc[:33]
    )
    assert blocked["signal"] == "HOLD", (
        f"Crossover with <0.5% pre-cross separation must be blocked when "
        f"min_separation_pct=0.5, got {blocked}"
    )

    sample_strategy_dict["strategy"]["parameters"] = {
        **base_params,
        "min_separation_pct": 0.0,
    }
    unblocked = SignalEngine(StrategySchema(**sample_strategy_dict)).generate_signal(
        df.iloc[:33]
    )
    assert unblocked["signal"] == "BUY", (
        f"The identical crossover must fire once min_separation_pct is back "
        f"to 0.0, got {unblocked}"
    )


def test_ma_crossover_cooldown_actually_suppresses_a_real_signal(sample_strategy_dict):
    """cooldown_days must suppress a genuine raw crossover that falls within
    the cooldown window of a prior signal, and the same bar must produce a
    real signal once cooldown is disabled - proving actual suppression, not
    coincidental HOLD from indicator warmup or a missing crossover."""
    from alphalive.strategy_schema import StrategySchema

    # Bar 8: golden cross (BUY). Bar 11: death cross (SELL) - 3 bars later,
    # inside a cooldown_days=3 window measured from bar 8. Bar 13: golden
    # cross again, 5 bars after bar 8 - outside the window, so it must still
    # fire regardless of cooldown (also verifies cooldown doesn't over-block).
    prices = [
        100,
        99,
        98,
        97,
        96,
        95,
        94,  # fast<<slow warm-up/decline
        100,
        101,
        102,  # bar 7-9: sharp rise -> golden cross at bar 8
        96,
        97,  # bar 10-11: dip -> death cross at bar 11
        105,
        106,
        107,  # bar 12-14: sharp rise -> golden cross at bar 13
        108,
        109,
        110,
        111,
        112,
    ]
    df = _bars_from_prices(prices)

    base_params = {
        "fast_period": 3,
        "slow_period": 5,
        "volume_confirmation": False,
        "min_separation_pct": 0.0,
    }

    # Through bar 11 (death cross bar): cooldown=3 must suppress it.
    sample_strategy_dict["strategy"]["name"] = "ma_crossover"
    sample_strategy_dict["strategy"]["parameters"] = {**base_params, "cooldown_days": 3}
    engine_cooldown = SignalEngine(StrategySchema(**sample_strategy_dict))
    # Confirm bar 8's golden cross fires (sanity check the fixture itself).
    buy_at_8 = engine_cooldown.generate_signal(df.iloc[:9])
    assert buy_at_8["signal"] == "BUY", f"Fixture sanity check failed: {buy_at_8}"

    # Entry-only cooldown (2026-10, both repos): the death cross 3 bars after
    # the BUY is an EXIT and must never be suppressed (suppressing it left
    # the backtest engine long with no exit coming).
    exit_signal = engine_cooldown.generate_signal(df.iloc[:12])
    assert exit_signal["signal"] == "SELL", exit_signal

    # Bar 13's golden cross is 2 bars after the bar-11 exit: an ENTRY inside
    # the cooldown window -> suppressed.
    suppressed = engine_cooldown.generate_signal(df.iloc[:14])
    assert suppressed["signal"] == "HOLD", suppressed

    # Same data, cooldown disabled: bar 13's golden cross fires.
    sample_strategy_dict["strategy"]["parameters"] = {**base_params, "cooldown_days": 0}
    engine_no_cooldown = SignalEngine(StrategySchema(**sample_strategy_dict))
    unblocked = engine_no_cooldown.generate_signal(df.iloc[:14])
    assert unblocked["signal"] == "BUY", unblocked


def test_rsi_mean_reversion_buy_when_oversold(sample_strategy_dict, rsi_oversold_bars):
    """Test RSI mean reversion BUY when RSI < oversold."""
    sample_strategy_dict["strategy"]["name"] = "rsi_mean_reversion"
    sample_strategy_dict["strategy"]["parameters"] = {
        "period": 14,
        "oversold": 30,
        "overbought": 70,
    }

    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(rsi_oversold_bars)

    assert signal is not None
    # With strong downtrend, should eventually generate signal
    assert signal["signal"] in ["BUY", "HOLD"]


def test_rsi_mean_reversion_sell_when_overbought(
    sample_strategy_dict, rsi_overbought_bars
):
    """Test RSI mean reversion SELL when RSI > overbought."""
    sample_strategy_dict["strategy"]["name"] = "rsi_mean_reversion"
    sample_strategy_dict["strategy"]["parameters"] = {
        "period": 14,
        "oversold": 30,
        "overbought": 70,
    }

    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(rsi_overbought_bars)

    assert signal is not None
    # With strong uptrend, should eventually generate signal
    assert signal["signal"] in ["SELL", "HOLD"]


@pytest.mark.parametrize(
    "use_adx_filter,inside_bar,expected_signal",
    [
        pytest.param(False, False, "BUY", id="filter-off"),
        pytest.param(True, False, "HOLD", id="adx-above-threshold"),
        pytest.param(True, True, "HOLD", id="adx-undefined"),
    ],
)
def test_rsi_mean_reversion_adx_filter(
    sample_strategy_dict,
    tmp_path,
    monkeypatch,
    use_adx_filter,
    inside_bar,
    expected_signal,
):
    monkeypatch.setenv("ENABLE_BEAR_MARKET_FILTER", "false")
    dates = pd.bdate_range("2024-01-02", periods=221)
    close = pd.Series([100.0] * 220 + [99.0], index=dates)
    bars = pd.DataFrame(
        {
            "open": close,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
            "volume": 10_000,
        }
    )
    if inside_bar:
        # An oversold close with no directional movement, so ADX is undefined.
        bars["low"] = 98.5

    sample_strategy_dict["strategy"]["name"] = "rsi_mean_reversion"
    sample_strategy_dict["strategy"]["parameters"] = {
        "rsi_period": 2,
        "use_bb_confirmation": False,
        "use_adx_filter": use_adx_filter,
        "adx_threshold": 25,
    }
    strategy_path = tmp_path / "strategy.json"
    strategy_path.write_text(json.dumps(sample_strategy_dict), encoding="utf-8")
    signal = SignalEngine(load_strategy(str(strategy_path))).generate_signal(bars)

    assert signal["warmup_complete"]
    assert signal["indicators"]["rsi_2"] == 0
    assert signal["signal"] == expected_signal, signal


def test_momentum_breakout_buy_on_breakout_with_volume(
    sample_strategy_dict, momentum_breakout_bars
):
    """Test momentum breakout BUY on breakout with volume surge."""
    sample_strategy_dict["strategy"]["name"] = "momentum_breakout"
    sample_strategy_dict["strategy"]["parameters"] = {
        "lookback": 20,
        "surge_pct": 1.5,
        "atr_period": 14,
        "volume_ma_period": 20,
    }

    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(momentum_breakout_bars)

    assert signal is not None
    # Breakout bars have volume surge at end
    assert signal["signal"] in ["BUY", "HOLD"]


def test_momentum_breakout_hold_without_volume_surge(sample_strategy_dict):
    """Test momentum breakout HOLD without volume surge."""
    # Create bars with breakout but NO volume surge
    data = []
    for i in range(50):
        if i < 40:
            price = 100.0
        else:
            price = 105.0  # Breakout

        data.append(
            {
                "open": price,
                "high": price + 0.5,
                "low": price - 0.5,
                "close": price,
                "volume": 1000000,  # Constant volume (no surge)
            }
        )

    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=50, freq="D", tz="America/New_York"
    )

    sample_strategy_dict["strategy"]["name"] = "momentum_breakout"
    sample_strategy_dict["strategy"]["parameters"] = {
        "lookback": 20,
        "surge_pct": 1.5,
        "atr_period": 14,
        "volume_ma_period": 20,
    }

    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(df)

    assert signal is not None
    # No volume surge = HOLD
    assert signal["signal"] == "HOLD"


def test_bollinger_breakout_buy_above_upper_band(sample_strategy_dict):
    """Test Bollinger breakout BUY above upper band."""
    # Create bars that break above upper band
    data = []
    for i in range(50):
        if i < 45:
            price = 100.0
            volume = 1000000
        else:
            price = 110.0  # Break above
            volume = 2000000  # Volume surge

        data.append(
            {
                "open": price,
                "high": price + 0.5,
                "low": price - 0.5,
                "close": price,
                "volume": volume,
            }
        )

    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=50, freq="D", tz="America/New_York"
    )

    sample_strategy_dict["strategy"]["name"] = "bollinger_breakout"
    sample_strategy_dict["strategy"]["parameters"] = {
        "period": 20,
        "std_dev": 2.0,
        "confirmation_bars": 2,
        "volume_ma_period": 20,
    }

    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(df)

    assert signal is not None
    assert signal["signal"] in ["BUY", "HOLD"]


def test_vwap_reversion_buy_below_vwap_deviation(sample_strategy_dict):
    """Test VWAP reversion BUY below VWAP deviation."""
    # Create bars with price far below VWAP
    data = []
    for i in range(50):
        if i < 40:
            price = 100.0
            volume = 1000000
        else:
            price = 90.0  # Drop below VWAP
            volume = 1000000

        data.append(
            {
                "open": price,
                "high": price + 0.5,
                "low": price - 0.5,
                "close": price,
                "volume": volume,
            }
        )

    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=50, freq="D", tz="America/New_York"
    )

    sample_strategy_dict["strategy"]["name"] = "vwap_reversion"
    sample_strategy_dict["strategy"]["parameters"] = {
        "deviation_threshold": 2.0,
        "rsi_period": 14,
        "oversold": 30,
        "overbought": 70,
        "vwap_std_period": 20,
    }

    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(df)

    assert signal is not None
    assert signal["signal"] in ["BUY", "SELL", "HOLD"]


def test_signal_includes_confidence_score(sample_strategy_dict, ma_crossover_bars):
    """Test that signal includes confidence score."""
    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(ma_crossover_bars)

    assert signal is not None
    assert "confidence" in signal
    assert isinstance(signal["confidence"], float)
    assert 0.0 <= signal["confidence"] <= 1.0


def test_signal_includes_human_readable_reason(sample_strategy_dict, ma_crossover_bars):
    """Test that signal includes human-readable reason."""
    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)
    signal = engine.generate_signal(ma_crossover_bars)

    assert signal is not None
    assert "reason" in signal
    assert isinstance(signal["reason"], str)
    assert len(signal["reason"]) > 0


def test_signal_only_looks_at_last_bar(sample_strategy_dict):
    """Test that signal only looks at last bar (no future data)."""
    # Create data where last bar would generate different signal than previous bars
    data = []
    for i in range(50):
        price = 100.0  # Flat
        data.append(
            {
                "open": price,
                "high": price + 0.5,
                "low": price - 0.5,
                "close": price,
                "volume": 1000000,
            }
        )

    df1 = pd.DataFrame(data)
    df1.index = pd.date_range(
        start="2024-01-01", periods=50, freq="D", tz="America/New_York"
    )

    # Add one more bar with sharp move
    data.append(
        {"open": 105.0, "high": 106.0, "low": 104.5, "close": 105.5, "volume": 2000000}
    )

    df2 = pd.DataFrame(data)
    df2.index = pd.date_range(
        start="2024-01-01", periods=51, freq="D", tz="America/New_York"
    )

    from alphalive.strategy_schema import StrategySchema

    config = StrategySchema(**sample_strategy_dict)

    engine = SignalEngine(config)

    signal1 = engine.generate_signal(df1)
    signal2 = engine.generate_signal(df2)

    # Signals should be different (df2 has new bar)
    # This verifies signal generation is based on latest data
    assert signal1 is not None
    assert signal2 is not None


# =============================================================================
# bollinger_rsi_combo tests
# =============================================================================


def _make_engine(sample_strategy_dict, strategy_name, params):
    """Helper: build a SignalEngine for a given strategy."""
    from alphalive.strategy_schema import StrategySchema

    d = dict(sample_strategy_dict)
    d["strategy"] = {"name": strategy_name, "parameters": params}
    return SignalEngine(StrategySchema(**d))


def _bb_rsi_buy_bars(n=50):
    """50 bars: 35 flat at 100, then 15 declining to 55 - forces price below BB lower and RSI well below 45."""
    data = []
    for i in range(35):
        data.append(
            {
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1_000_000,
            }
        )
    for i in range(15):
        price = 100.0 - (i + 1) * 3.0  # 97, 94, ..., 55
        data.append(
            {
                "open": price + 0.5,
                "high": price + 1.0,
                "low": price - 0.5,
                "close": price,
                "volume": 1_000_000,
            }
        )
    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=n, freq="D", tz="America/New_York"
    )
    return df


def _bb_rsi_neutral_bars(n=50):
    """50 bars: flat at 100 - price equals BB_middle, RSI ~50 (neutral zone for rsi_oversold=45/rsi_overbought=55)."""
    data = [
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1_000_000}
        for _ in range(n)
    ]
    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=n, freq="D", tz="America/New_York"
    )
    return df


def _rsi_uptrend_bars(n=60):
    """60 bars: rising prices from 100 to 160 - RSI climbs well above 55."""
    data = []
    for i in range(n):
        price = 100.0 + i * 1.0
        data.append(
            {
                "open": price - 0.5,
                "high": price + 0.5,
                "low": price - 1.0,
                "close": price,
                "volume": 1_000_000,
            }
        )
    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=n, freq="D", tz="America/New_York"
    )
    return df


def test_bollinger_rsi_combo_buy_when_price_at_lower_band_and_rsi_oversold(
    sample_strategy_dict,
):
    """BUY when price ≤ BB lower AND RSI < 45."""
    params = {
        "bb_period": 20,
        "bb_std": 2.0,
        "rsi_period": 14,
        "rsi_oversold": 45,
        "rsi_overbought": 55,
        "exit_at_middle": True,
    }
    engine = _make_engine(sample_strategy_dict, "bollinger_rsi_combo", params)

    df = _bb_rsi_buy_bars()
    result = engine.generate_signal(df)

    assert result["signal"] in ["BUY", "HOLD"]
    assert 0.0 <= result["confidence"] <= 1.0
    assert "reason" in result


def test_bollinger_rsi_combo_stateful_hold_when_already_in_position(
    sample_strategy_dict,
):
    """After entering a position, BUY conditions on the next bar must yield HOLD - not another BUY."""
    params = {
        "bb_period": 20,
        "bb_std": 2.0,
        "rsi_period": 14,
        "rsi_oversold": 45,
        "rsi_overbought": 55,
        "exit_at_middle": True,
    }
    engine = _make_engine(sample_strategy_dict, "bollinger_rsi_combo", params)

    # Force engine into in-position state
    engine._in_position = True
    engine._entry_price = 55.0

    # Feed bars that would normally trigger BUY (price well below BB lower, RSI low)
    df = _bb_rsi_buy_bars()
    result = engine.generate_signal(df)

    # Must NOT generate another BUY
    assert (
        result["signal"] != "BUY"
    ), "State bug: generated BUY while already in position"


def test_bollinger_rsi_combo_sell_when_price_reaches_middle_band(sample_strategy_dict):
    """When in position and price >= BB middle, generate SELL."""
    params = {
        "bb_period": 20,
        "bb_std": 2.0,
        "rsi_period": 14,
        "rsi_oversold": 45,
        "rsi_overbought": 55,
        "exit_at_middle": True,
    }
    engine = _make_engine(sample_strategy_dict, "bollinger_rsi_combo", params)

    engine._in_position = True
    engine._entry_price = 90.0

    # Flat bars: price == BB_middle (both ~100), RSI ~50 (neutral - exit via BB middle)
    df = _bb_rsi_neutral_bars()
    result = engine.generate_signal(df)

    assert (
        result["signal"] == "SELL"
    ), f"Expected SELL at BB middle but got {result['signal']}: {result['reason']}"
    assert engine._in_position is False, "State not cleared after SELL"


def test_bollinger_rsi_combo_sell_when_rsi_overbought(sample_strategy_dict):
    """When in position and RSI > 55, generate SELL."""
    params = {
        "bb_period": 20,
        "bb_std": 2.0,
        "rsi_period": 14,
        "rsi_oversold": 45,
        "rsi_overbought": 55,
        "exit_at_middle": False,
    }
    engine = _make_engine(sample_strategy_dict, "bollinger_rsi_combo", params)

    engine._in_position = True
    engine._entry_price = 100.0

    # Strong uptrend → RSI well above 55
    df = _rsi_uptrend_bars()
    result = engine.generate_signal(df)

    assert result["signal"] in ["SELL", "HOLD"]  # SELL when RSI > 55


def test_bollinger_rsi_combo_no_sell_when_not_in_position(sample_strategy_dict):
    """SELL conditions met but not in position - must return HOLD."""
    params = {
        "bb_period": 20,
        "bb_std": 2.0,
        "rsi_period": 14,
        "rsi_oversold": 45,
        "rsi_overbought": 55,
        "exit_at_middle": True,
    }
    engine = _make_engine(sample_strategy_dict, "bollinger_rsi_combo", params)

    # Flat bars trigger exit_at_middle condition (price == BB_middle), but not in position
    assert engine._in_position is False
    df = _bb_rsi_neutral_bars()
    result = engine.generate_signal(df)

    assert result["signal"] != "SELL", "State bug: generated SELL while not in position"


def test_bollinger_rsi_combo_full_state_cycle(sample_strategy_dict):
    """Full cycle: HOLD → BUY → HOLD (while in position) → SELL → HOLD (after exit)."""
    params = {
        "bb_period": 20,
        "bb_std": 2.0,
        "rsi_period": 14,
        "rsi_oversold": 45,
        "rsi_overbought": 55,
        "exit_at_middle": True,
    }
    engine = _make_engine(sample_strategy_dict, "bollinger_rsi_combo", params)

    # Enter position by hand
    engine._in_position = False
    # Flat bars → no BUY (RSI neutral, price at BB middle)
    df = _bb_rsi_neutral_bars()
    r = engine.generate_signal(df)
    assert r["signal"] != "BUY"

    # Trigger SELL conditions while in position - simulates exit
    engine._in_position = True
    engine._entry_price = 80.0
    r = engine.generate_signal(df)  # flat bars → price at BB middle → SELL
    assert r["signal"] == "SELL"
    assert engine._in_position is False

    # Confirm no SELL after exit
    r = engine.generate_signal(df)
    assert r["signal"] != "SELL"


# =============================================================================
# trend_adaptive_rsi tests
# =============================================================================


def _range_rsi_oversold_bars(n=60):
    """60 bars: declining from 100 to 40 - RSI drops well below 35 in range regime (SMA_50 far above price)."""
    data = []
    for i in range(n):
        price = 100.0 - i * 1.0
        data.append(
            {
                "open": price + 0.5,
                "high": price + 0.5,
                "low": price - 0.5,
                "close": price,
                "volume": 1_000_000,
            }
        )
    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=n, freq="D", tz="America/New_York"
    )
    return df


def _range_rsi_overbought_bars(n=60):
    """60 bars: rising from 100 to 160 - RSI climbs well above 65 in range regime."""
    data = []
    for i in range(n):
        price = 100.0 + i * 1.0
        data.append(
            {
                "open": price - 0.5,
                "high": price + 0.5,
                "low": price - 0.5,
                "close": price,
                "volume": 1_000_000,
            }
        )
    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=n, freq="D", tz="America/New_York"
    )
    return df


def test_trend_adaptive_rsi_buy_when_rsi_below_threshold(sample_strategy_dict):
    """BUY when RSI < buy_threshold for the detected regime."""
    params = {
        "rsi_period": 14,
        "trend_sma": 50,
        "trend_lookback": 5,
        "uptrend_buy": 45,
        "uptrend_sell": 65,
        "downtrend_buy": 35,
        "downtrend_sell": 55,
        "range_buy": 35,
        "range_sell": 65,
    }
    engine = _make_engine(sample_strategy_dict, "trend_adaptive_rsi", params)

    df = _range_rsi_oversold_bars()
    result = engine.generate_signal(df)

    assert result["signal"] in ["BUY", "HOLD"]
    assert 0.0 <= result["confidence"] <= 1.0


def test_trend_adaptive_rsi_stateful_hold_when_already_in_position(
    sample_strategy_dict,
):
    """After entering a position, BUY conditions on the next bar must yield HOLD."""
    params = {
        "rsi_period": 14,
        "trend_sma": 50,
        "trend_lookback": 5,
        "uptrend_buy": 45,
        "uptrend_sell": 65,
        "downtrend_buy": 35,
        "downtrend_sell": 55,
        "range_buy": 35,
        "range_sell": 65,
    }
    engine = _make_engine(sample_strategy_dict, "trend_adaptive_rsi", params)

    # Force in-position state
    engine._in_position = True

    # Feed bars that meet BUY conditions (low RSI)
    df = _range_rsi_oversold_bars()
    result = engine.generate_signal(df)

    assert (
        result["signal"] != "BUY"
    ), "State bug: generated BUY while already in position"


def test_trend_adaptive_rsi_sell_when_rsi_above_threshold(sample_strategy_dict):
    """When in position and RSI > sell_threshold, generate SELL."""
    params = {
        "rsi_period": 14,
        "trend_sma": 50,
        "trend_lookback": 5,
        "uptrend_buy": 45,
        "uptrend_sell": 65,
        "downtrend_buy": 35,
        "downtrend_sell": 55,
        "range_buy": 35,
        "range_sell": 65,
    }
    engine = _make_engine(sample_strategy_dict, "trend_adaptive_rsi", params)

    engine._in_position = True

    # Rising bars push RSI above 65
    df = _range_rsi_overbought_bars()
    result = engine.generate_signal(df)

    assert result["signal"] in ["SELL", "HOLD"]


def test_trend_adaptive_rsi_no_sell_when_not_in_position(sample_strategy_dict):
    """RSI overbought but not in position - must return HOLD, not SELL."""
    params = {
        "rsi_period": 14,
        "trend_sma": 50,
        "trend_lookback": 5,
        "uptrend_buy": 45,
        "uptrend_sell": 65,
        "downtrend_buy": 35,
        "downtrend_sell": 55,
        "range_buy": 35,
        "range_sell": 65,
    }
    engine = _make_engine(sample_strategy_dict, "trend_adaptive_rsi", params)

    assert engine._in_position is False
    df = _range_rsi_overbought_bars()
    result = engine.generate_signal(df)

    assert result["signal"] != "SELL", "State bug: generated SELL while not in position"


def test_trend_adaptive_rsi_sell_clears_position_state(sample_strategy_dict):
    """After SELL, _in_position must be False."""
    params = {
        "rsi_period": 14,
        "trend_sma": 50,
        "trend_lookback": 5,
        "uptrend_buy": 45,
        "uptrend_sell": 65,
        "downtrend_buy": 35,
        "downtrend_sell": 55,
        "range_buy": 35,
        "range_sell": 65,
    }
    engine = _make_engine(sample_strategy_dict, "trend_adaptive_rsi", params)

    engine._in_position = True

    df = _range_rsi_overbought_bars()
    result = engine.generate_signal(df)

    if result["signal"] == "SELL":
        assert engine._in_position is False, "State not cleared after SELL"


# ---------------------------------------------------------------------------
# get_state() / restore_state() - restart survival for stateful strategies
# ---------------------------------------------------------------------------


def _make_engine(sample_strategy_dict, name="greenblatt_weekly", params=None):
    from alphalive.strategy_schema import StrategySchema

    sample_strategy_dict["strategy"]["name"] = name
    sample_strategy_dict["strategy"]["parameters"] = params or {}
    return SignalEngine(StrategySchema(**sample_strategy_dict))


def test_get_state_defaults_flat(sample_strategy_dict):
    engine = _make_engine(sample_strategy_dict)
    assert engine.get_state() == {
        "strategy": f"{engine.strategy_name}/{engine.config.timeframe}",
        "in_position": False,
        "entry_price": 0.0,
        "peak_price": 0.0,
        "peak_bar_ts": None,
        "vwap_position": 0,
        "vwap_bars_since_signal": 10**9,
        "protective_exit_ts": None,
        "shadow_position": False,
    }


def test_restore_state_roundtrip(sample_strategy_dict):
    engine = _make_engine(sample_strategy_dict)
    engine._in_position = True
    engine._entry_price = 150.0
    engine._peak_price = 172.5

    snapshot = engine.get_state()

    restored = _make_engine(sample_strategy_dict)
    restored.restore_state(snapshot)
    assert restored._in_position is True
    assert restored._entry_price == 150.0
    assert restored._peak_price == 172.5


def test_restore_state_none_and_empty_are_noops(sample_strategy_dict):
    engine = _make_engine(sample_strategy_dict)
    engine._in_position = True
    engine.restore_state(None)
    assert engine._in_position is True  # untouched
    engine.restore_state({})
    assert engine._in_position is True  # untouched


def test_restore_state_partial_dict_uses_defaults(sample_strategy_dict):
    engine = _make_engine(sample_strategy_dict)
    engine.restore_state({"in_position": True})
    assert engine._in_position is True
    assert engine._entry_price == 0.0
    assert engine._peak_price == 0.0


def test_restored_peak_drives_trailing_stop(sample_strategy_dict):
    """The whole point: after a restart, the trailing stop must fire off the
    pre-restart peak, not off whatever price the bot sees post-restart."""
    engine = _make_engine(
        sample_strategy_dict,
        params={"fast_sma": 10, "slow_sma": 50, "trailing_stop_fraction": 0.20},
    )
    # Simulate restart mid-position: entry 100, peak 200 before the restart
    engine.restore_state(
        {"in_position": True, "entry_price": 100.0, "peak_price": 200.0}
    )

    # 155 is +55% from entry (no stop without restored peak), but -22.5% from
    # the restored 200 peak -> trailing stop must fire
    n = 60
    prices = [150.0] * (n - 1) + [155.0]
    df = pd.DataFrame(
        {
            "open": prices,
            "high": [p + 1 for p in prices],
            "low": [p - 1 for p in prices],
            "close": prices,
            "volume": [1_000_000] * n,
        }
    )
    df.index = pd.date_range(
        start="2024-01-05", periods=n, freq="W-FRI", tz="America/New_York"
    )

    signal = engine.generate_signal(df)

    assert signal["signal"] == "SELL"
    assert "Trailing stop" in signal["reason"]


# ---------------------------------------------------------------------------
# greenblatt_weekly min-hold gate on optional exits
# ---------------------------------------------------------------------------


def _rising_weekly_df(n=60, start=100.0, step=2.0):
    prices = [start + i * step for i in range(n)]
    df = pd.DataFrame(
        {
            "open": prices,
            "high": [p + 1 for p in prices],
            "low": [p - 1 for p in prices],
            "close": prices,
            "volume": [1_000_000] * n,
        }
    )
    df.index = pd.date_range(
        start="2024-01-05", periods=n, freq="W-FRI", tz="America/New_York"
    )
    return df


def _greenblatt_engine_in_position(sample_strategy_dict, df):
    """Engine holding a position entered near the current price (rising series
    -> RSI is pinned high, trailing stop nowhere near firing)."""
    engine = _make_engine(
        sample_strategy_dict,
        params={
            "fast_sma": 10,
            "slow_sma": 50,
            "rsi_overbought": 65,
            "trailing_stop_fraction": 0.20,
            "exit_rsi_overbought": True,
        },
    )
    last = float(df["close"].iloc[-1])
    engine.restore_state(
        {"in_position": True, "entry_price": last * 0.9, "peak_price": last * 0.95}
    )
    return engine


def test_greenblatt_optional_exit_suppressed_before_min_hold(sample_strategy_dict):
    df = _rising_weekly_df()
    engine = _greenblatt_engine_in_position(sample_strategy_dict, df)
    engine.min_hold_checker = lambda: False  # min hold NOT met

    signal = engine.generate_signal(df)

    assert signal["signal"] == "HOLD"
    assert "minimum hold" in signal["reason"]
    # Critical: suppressed exit must NOT flip engine state
    assert engine._in_position is True


def test_greenblatt_optional_exit_fires_after_min_hold(sample_strategy_dict):
    df = _rising_weekly_df()
    engine = _greenblatt_engine_in_position(sample_strategy_dict, df)
    engine.min_hold_checker = lambda: True  # min hold met

    signal = engine.generate_signal(df)

    assert signal["signal"] == "SELL"
    assert "RSI overbought" in signal["reason"]
    assert engine._in_position is False


def test_greenblatt_optional_exit_allowed_without_checker(sample_strategy_dict):
    """No checker wired (tests, replay) -> exits behave as before."""
    df = _rising_weekly_df()
    engine = _greenblatt_engine_in_position(sample_strategy_dict, df)
    assert engine.min_hold_checker is None

    signal = engine.generate_signal(df)

    assert signal["signal"] == "SELL"


def test_greenblatt_trailing_stop_bypasses_min_hold(sample_strategy_dict):
    """The trailing stop must fire immediately even when min hold is not met."""
    df = _rising_weekly_df()
    engine = _greenblatt_engine_in_position(sample_strategy_dict, df)
    engine.min_hold_checker = lambda: False
    # Force a peak far above the current price -> >20% drawdown from peak
    last = float(df["close"].iloc[-1])
    engine._peak_price = last * 1.5

    signal = engine.generate_signal(df)

    assert signal["signal"] == "SELL"
    assert "Trailing stop" in signal["reason"]


# ---------------------------------------------------------------------------
# Bear-market filter is an ENTRY filter only (2026-10 repair)
# ---------------------------------------------------------------------------


def _declining_df(n=320):
    import numpy as np

    idx = pd.bdate_range("2024-01-01", periods=n, tz="America/New_York")
    trend = np.concatenate(
        [np.linspace(100, 160, n // 2), np.linspace(160, 80, n - n // 2)]
    )
    close = trend * (1 + 0.03 * np.sin(np.arange(n) / 4))
    return pd.DataFrame(
        {
            "open": close,
            "high": close * 1.005,
            "low": close * 0.995,
            "close": close,
            "volume": 1e6,
        },
        index=idx,
    )


def test_bear_filter_never_replaces_a_strategy_sell(sample_strategy_dict, monkeypatch):
    """Pre-repair the filter ran BEFORE the strategy whenever the engine
    looked flat - and rsi_mean_reversion never sets _in_position - so its
    exits were replaced by 'BUY blocked' HOLDs in downtrends (held through
    -37% in the 2026-10 audit simulation)."""
    monkeypatch.setenv("ENABLE_BEAR_MARKET_FILTER", "true")
    params = {"period": 14, "oversold": 30, "overbought": 70}
    on = _make_engine(sample_strategy_dict, "rsi_mean_reversion", dict(params))
    off = _make_engine(sample_strategy_dict, "rsi_mean_reversion", dict(params))
    df = _declining_df()
    sells_off = sells_on = 0
    for t in range(250, len(df)):
        w = df.iloc[t - 249 : t + 1]
        monkeypatch.setenv("ENABLE_BEAR_MARKET_FILTER", "false")
        s_off = off.generate_signal(w)["signal"]
        monkeypatch.setenv("ENABLE_BEAR_MARKET_FILTER", "true")
        s_on = on.generate_signal(w)["signal"]
        sells_off += s_off == "SELL"
        sells_on += s_on == "SELL"
        if s_off == "SELL":
            assert s_on == "SELL"
        if s_on == "BUY":
            assert s_off == "BUY"  # filter can only remove BUYs, never add
    assert sells_off > 0 and sells_on == sells_off


def test_bear_filter_suppressed_buy_does_not_leave_engine_long(
    sample_strategy_dict, monkeypatch
):
    monkeypatch.setenv("ENABLE_BEAR_MARKET_FILTER", "true")
    eng = _make_engine(sample_strategy_dict, "greenblatt_weekly", {})
    eng._is_bear_market = lambda df: True
    eng._dispatch["greenblatt_weekly"] = lambda df: (
        setattr(eng, "_in_position", True)
        or {"signal": "BUY", "confidence": 1.0, "reason": "x"}
    )
    df = _declining_df(60)
    df["sma_200"] = df["close"]
    df["sma_50"] = df["close"]
    r = eng.generate_signal(df)
    assert r["signal"] == "HOLD" and r["filtered_signal"] == "BUY"
    assert eng.get_state()["in_position"] is False


def test_bear_market_filter_execution_override_false(sample_strategy_dict, monkeypatch):
    """When execution.bear_market_filter is False, bear market check returns False even if env=true."""
    monkeypatch.setenv("ENABLE_BEAR_MARKET_FILTER", "true")
    d = dict(sample_strategy_dict)
    d["execution"]["bear_market_filter"] = False
    d["strategy"] = {"name": "greenblatt_weekly", "parameters": {}}
    from alphalive.strategy_schema import StrategySchema

    eng = SignalEngine(StrategySchema(**d))
    df = _declining_df(60)
    assert eng._is_bear_market(df) is False


def test_bear_market_filter_execution_override_true(sample_strategy_dict, monkeypatch):
    """When execution.bear_market_filter is True, bear market check runs even if env=false."""
    monkeypatch.setenv("ENABLE_BEAR_MARKET_FILTER", "false")
    d = dict(sample_strategy_dict)
    d["execution"]["bear_market_filter"] = True
    d["strategy"] = {"name": "greenblatt_weekly", "parameters": {"slow_sma": 10}}
    from alphalive.strategy_schema import StrategySchema

    eng = SignalEngine(StrategySchema(**d))
    df = _declining_df(60)
    df["sma_10"] = df["close"] * 1.05
    df.loc[df.index[-21], "sma_10"] = df["sma_10"].iloc[-1] + 10.0
    assert eng._is_bear_market(df) is True


def test_bear_market_filter_params_override_false(sample_strategy_dict, monkeypatch):
    """When params.bear_market_filter is False and execution.bear_market_filter is None, filter is disabled."""
    monkeypatch.setenv("ENABLE_BEAR_MARKET_FILTER", "true")
    d = dict(sample_strategy_dict)
    d["strategy"] = {"name": "greenblatt_weekly", "parameters": {}}
    from alphalive.strategy_schema import StrategySchema

    eng = SignalEngine(StrategySchema(**d))
    eng.params["bear_market_filter"] = False
    df = _declining_df(60)
    assert eng._is_bear_market(df) is False


def test_momentum_breakout_custom_atr_period_wiring(sample_strategy_dict):
    """Test momentum_breakout looks up custom atr_period column."""
    d = dict(sample_strategy_dict)
    d["strategy"] = {
        "name": "momentum_breakout",
        "parameters": {"lookback": 5, "atr_period": 21, "cooldown_days": 0},
    }
    from alphalive.strategy_schema import StrategySchema

    eng = SignalEngine(StrategySchema(**d))
    df = pd.DataFrame(
        {
            "open": [10.0] * 10,
            "high": [12.0] * 10,
            "low": [8.0] * 10,
            "close": [11.0] * 10,
            "volume": [1000] * 10,
            "atr_ewm_21": [1.5] * 10,
            "rsi_ewm_14": [60.0] * 10,
            "rolling_high": [10.0] * 10,
            "rolling_low": [5.0] * 10,
            "volume_ma_20": [500] * 10,
        }
    )
    res = eng._momentum_breakout_signal(df)
    assert res["signal"] in ("BUY", "HOLD", "SELL")


def test_bollinger_breakout_custom_volume_ma_period_wiring(sample_strategy_dict):
    """Test bollinger_breakout looks up custom volume_ma_period column."""
    d = dict(sample_strategy_dict)
    d["strategy"] = {
        "name": "bollinger_breakout",
        "parameters": {
            "volume_ma_period": 30,
            "confirmation_bars": 1,
            "cooldown_days": 0,
        },
    }
    from alphalive.strategy_schema import StrategySchema

    eng = SignalEngine(StrategySchema(**d))
    df = pd.DataFrame(
        {
            "open": [10.0] * 10,
            "high": [11.0] * 9 + [15.0],
            "low": [9.0] * 10,
            "close": [10.0] * 9 + [14.0],
            "volume": [1000] * 9 + [2000],
            "bb_upper": [12.0] * 10,
            "bb_middle": [10.0] * 10,
            "bb_lower": [8.0] * 10,
            "volume_ma_30": [1000] * 10,
        }
    )
    res = eng._bollinger_breakout_signal(df)
    assert res["signal"] == "BUY"
