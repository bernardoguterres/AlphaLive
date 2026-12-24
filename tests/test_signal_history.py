"""A live check must load enough bars for the strategy's own settings.

Every check loaded 200 bars whatever the settings were. The bear-market filter
needs 221, so it never acted for any strategy except the MA crossover, and
strategies with long indicator periods never warmed up or saw other values than
the backtest.
"""

import numpy as np
import pandas as pd
import pytest

from alphalive.main import _evaluate_runtime_signal, _signal_lookback
from alphalive.strategy.signal_engine import SignalEngine
from alphalive.strategy_schema import StrategySchema


def _config(name, params, timeframe="1Day", **execution):
    return StrategySchema(
        **{
            "schema_version": "1.0",
            "strategy": {"name": name, "parameters": params},
            "ticker": "AAPL",
            "timeframe": timeframe,
            "risk": {
                "stop_loss_pct": 5.0,
                "take_profit_pct": 10.0,
                "max_position_size_pct": 10.0,
                "max_daily_loss_pct": 3.0,
                "max_open_positions": 5,
                "portfolio_max_positions": 10,
            },
            "execution": {
                "order_type": "market",
                "limit_offset_pct": 0.1,
                "cooldown_bars": 1,
                **execution,
            },
            "safety_limits": {},
            "metadata": {
                "exported_from": "AlphaLab",
                "exported_at": "2026-12-01T00:00:00Z",
                "alphalab_version": "0.1.0",
                "backtest_id": "t",
                "backtest_period": {"start": "2020-01-01", "end": "2024-12-31"},
                "performance": {
                    "sharpe_ratio": 1.0,
                    "sortino_ratio": 1.0,
                    "total_return_pct": 1.0,
                    "max_drawdown_pct": 1.0,
                    "win_rate_pct": 50.0,
                    "profit_factor": 1.0,
                    "total_trades": 10,
                    "calmar_ratio": 1.0,
                },
            },
        }
    )


def _bars(close):
    close = pd.Series(np.asarray(close, dtype=float))
    df = pd.DataFrame(
        {
            "open": close,
            "high": close * 1.004,
            "low": close * 0.996,
            "close": close,
            "volume": 1_000_000.0,
        }
    )
    df.iloc[-1, df.columns.get_loc("volume")] *= 3
    df.index = pd.date_range("2022-01-03", periods=len(df), freq="B", tz="US/Eastern")
    return df


def _live(config, history):
    """What a live check decides when the provider has `history`."""
    window = history.tail(_signal_lookback(config, 200))
    engine = SignalEngine(config)
    return _evaluate_runtime_signal(config, None, window, engine.generate_signal)[1]


def _random_walk(seed, bars=1500):
    steps = np.random.default_rng(seed).normal(0, 0.012, bars)
    return 100 * np.exp(np.cumsum(steps))


# A long decline whose last bar triggers a BUY in each strategy.
SLIDE = list(np.linspace(300, 100, 400))
# The same decline with an alternating move, so RSI is not low all the time.
UNEVEN = [price + (4 if i % 2 else -4) for i, price in enumerate(SLIDE)]
BEAR_ENTRIES = {
    "rsi_mean_reversion": (
        {"period": 14, "oversold": 35, "overbought": 70},
        UNEVEN + [60],
    ),
    "momentum_breakout": (
        {"lookback": 10, "surge_pct": 1.0, "volume_ma_period": 10},
        SLIDE + [108],
    ),
    "bollinger_breakout": (
        {"period": 20, "std_dev": 1.5, "confirmation_bars": 1, "volume_filter": False},
        SLIDE + [112],
    ),
    "bollinger_rsi_combo": (
        {"bb_period": 20, "bb_std": 1.0, "rsi_period": 14},
        SLIDE + [96],
    ),
    "trend_adaptive_rsi": ({"rsi_period": 14, "trend_sma": 50}, SLIDE),
}


@pytest.mark.parametrize("name", list(BEAR_ENTRIES))
def test_bear_market_filter_acts_on_a_live_check(name, monkeypatch):
    monkeypatch.delenv("ENABLE_BEAR_MARKET_FILTER", raising=False)
    params, close = BEAR_ENTRIES[name]
    history = _bars(close)

    off = _live(_config(name, params, bear_market_filter=False), history)
    assert off["signal"] == "BUY", off["reason"]

    for execution in ({}, {"bear_market_filter": True}):
        on = _live(_config(name, params, **execution), history)
        assert on["signal"] == "HOLD"
        assert "Bear market filter" in on["reason"]


@pytest.mark.parametrize(
    "name, params",
    [
        ("trend_adaptive_rsi", {"trend_sma": 200, "trend_lookback": 5}),
        ("trend_adaptive_rsi", {"trend_sma": 190, "trend_lookback": 20}),
        ("momentum_breakout", {"lookback": 200}),
        ("rsi_mean_reversion", {"period": 100}),
        ("bollinger_rsi_combo", {"rsi_period": 50}),
    ],
)
def test_long_periods_decide_the_same_as_the_full_history(name, params):
    config = _config(name, params, bear_market_filter=False)
    for seed in range(4):
        history = _bars(_random_walk(seed))
        full = SignalEngine(config).generate_signal(history)
        live = _live(config, history)
        assert live["warmup_complete"], live["reason"]
        assert live["signal"] == full["signal"]
        for key, value in full["indicators"].items():
            assert live["indicators"][key] == pytest.approx(value, abs=0.02), key


def test_long_holding_limit_does_not_lose_the_sell():
    """The window is replayed from a flat position. With a holding limit longer
    than the window, the replay had not seen the entry and never sold."""
    params = {
        "period": 14,
        "oversold": 30,
        "overbought": 85,
        "max_holding_days": 250,
        "stop_loss_atr_mult": 10.0,
        "cooldown_days": 3,
    }
    config = _config("rsi_mean_reversion", params, bear_market_filter=False)
    history = _bars(_random_walk(26, 2400)).iloc[:2074]
    assert SignalEngine(config).generate_signal(history)["signal"] == "SELL"
    assert _live(config, history)["signal"] == "SELL"
    # Usual limits do not need more bars than before.
    usual = _config("rsi_mean_reversion", {**params, "max_holding_days": 40})
    assert _signal_lookback(usual, 200) <= 221


def test_weekly_strategy_loads_its_own_filter_history():
    config = _config("greenblatt_weekly", {"slow_sma": 200, "fast_sma": 50}, "1Week")
    assert _signal_lookback(config, 200) >= 221
    # The shipped settings already fit; do not fetch more weeks than needed.
    shipped = _config("greenblatt_weekly", {"slow_sma": 50, "fast_sma": 10}, "1Week")
    assert _signal_lookback(shipped, 200) <= 250
