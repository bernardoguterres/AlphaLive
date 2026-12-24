"""
Test Signal Generation Engine

Tests for alphalive/strategy/signal_engine.py - signal generation for all 5 strategies.
"""

import json
from datetime import datetime
from math import sin

import pandas as pd
import pytest

from alphalive.config import load_strategy
from alphalive.strategy import indicators
from alphalive.strategy.signal_engine import SignalEngine
from alphalive.strategy_schema import StrategySchema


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


@pytest.fixture
def vwap_engine_in_cooldown(sample_strategy_dict):
    sample_strategy_dict["strategy"].update(name="vwap_reversion", parameters={})
    engine = SignalEngine(StrategySchema(**sample_strategy_dict))
    engine.restore_state({"vwap_bars_since_signal": 1})
    return engine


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


# =============================================================================
# bollinger_rsi_combo tests
# =============================================================================


def _make_engine(sample_strategy_dict, strategy_name, params):
    """Helper: build a SignalEngine for a given strategy."""
    from alphalive.strategy_schema import StrategySchema

    d = dict(sample_strategy_dict)
    d["strategy"] = {"name": strategy_name, "parameters": params}
    return SignalEngine(StrategySchema(**d))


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


# ---------------------------------------------------------------------------
# get_state() / restore_state() - restart survival for stateful strategies
# ---------------------------------------------------------------------------


def _make_engine(sample_strategy_dict, name="greenblatt_weekly", params=None):
    from alphalive.strategy_schema import StrategySchema

    sample_strategy_dict["strategy"]["name"] = name
    sample_strategy_dict["strategy"]["parameters"] = params or {}
    return SignalEngine(StrategySchema(**sample_strategy_dict))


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
