"""Replay must decide the way the live bot decides.

It fed daily bars to weekly strategies, used unadjusted prices, bought back in
the same minute as a stop, and let an engine believe in positions it never got.
"""

from datetime import timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest
from alpaca.data.enums import Adjustment

from alphalive.broker.alpaca_broker import AlpacaBroker
from alphalive.execution.risk_manager import RiskManager
from alphalive.replay import ReplaySimulator
from alphalive.strategy.signal_engine import SignalEngine
from tests.test_signal_history import _config

ET = ZoneInfo("America/New_York")


def _history(close, start="2023-01-02"):
    close = pd.Series(np.asarray(close, dtype=float))
    df = pd.DataFrame(
        {
            "open": close,
            "high": close * 1.002,
            "low": close * 0.998,
            "close": close,
            "volume": 1e6,
        }
    )
    df.index = pd.date_range(start, periods=len(df), freq="B", tz=ET)
    return df


def _simulator(configs, histories, signals=None):
    broker = Mock()
    broker.get_historical_bars.side_effect = lambda symbol, **_: histories[symbol]
    sim = ReplaySimulator(broker, "2023-01-02", "2024-12-31", [c.ticker for c in configs])
    engines, risks, seen = {}, {}, {c.ticker: [] for c in configs}
    for c in configs:
        engine = SignalEngine(c)
        generate = engine.generate_signal

        def spy(bars, *a, _t=c.ticker, _g=generate, **k):
            seen[_t].append(bars)
            if signals is None:
                return _g(bars, *a, **k)
            return {
                "signal": signals(_t, bars),
                "reason": "test",
                "confidence": 1.0,
                "warmup_complete": True,
            }

        engine.generate_signal = spy
        engines[c.ticker] = engine
        risks[c.ticker] = RiskManager(
            c.risk, c.execution, c.strategy.name, c.safety_limits
        )
    return sim, engines, risks, seen


def _run(sim, configs, engines, risks):
    notifier = Mock()
    sim.run(configs, engines, risks, notifier)
    return notifier.send_message.call_args[0][0]


def test_replay_prices_are_adjusted_for_splits():
    broker = AlpacaBroker.__new__(AlpacaBroker)
    broker._ensure_connected = lambda: None
    broker.data_client = Mock()
    asked = []
    broker._retry_with_backoff = lambda f, request: asked.append(request) or Mock(
        df=_history([100.0] * 3)
    )
    start = pd.Timestamp("2023-01-02", tz=ET)
    broker.get_historical_bars("AAPL", "1Day", start, start + timedelta(days=9))
    assert asked[0].adjustment == Adjustment.ALL


def test_weekly_strategy_is_replayed_on_weekly_bars_once_a_week():
    config = _config("greenblatt_weekly", {"slow_sma": 50, "fast_sma": 10}, "1Week")
    history = _history([100.0 + i % 7 for i in range(200)])
    sim, engines, risks, seen = _simulator([config], {"AAPL": history})
    _run(sim, [config], engines, risks)
    windows = seen["AAPL"]
    assert 25 <= len(windows) <= 31  # weeks after the first 50 daily bars
    for bars in windows:
        gaps = bars.index.to_series().diff().dropna()
        assert (gaps >= pd.Timedelta(days=6)).all()


def test_intraday_strategy_is_refused():
    config = _config("bollinger_rsi_combo", {}, "15Min")
    sim, engines, risks, _ = _simulator([config], {"AAPL": _history([100.0] * 80)})
    with pytest.raises(ValueError, match="15Min"):
        sim.run([config], engines, risks, Mock())


def test_day_without_a_bar_for_one_ticker_is_not_an_error():
    a = _config("trend_adaptive_rsi", {"trend_sma": 20})
    b = a.model_copy(update={"ticker": "MSFT"})
    history = _history([100.0 + i % 5 for i in range(120)])
    listed_later = history.iloc[40:].drop(history.index[90])
    sim, engines, risks, seen = _simulator(
        [b, a], {"AAPL": history, "MSFT": listed_later}, lambda *_: "HOLD"
    )
    _run(sim, [b, a], engines, risks)
    assert len(seen["AAPL"]) == 70  # every day with 50 earlier bars
    assert len(seen["MSFT"]) == 29


def test_stop_is_not_followed_by_an_entry_in_the_same_minute():
    """Live, the check finds the position open and does not add to it; the stop
    sells afterwards."""
    config = _config("rsi_mean_reversion", {})
    history = _history([100.0] * 60 + [80.0] * 20)
    sim, engines, risks, _ = _simulator(
        [config], {"AAPL": history}, lambda _, bars: "BUY" if len(bars) <= 60 else "HOLD"
    )
    _run(sim, [config], engines, risks)
    actions = [(t["action"], t["date"]) for t in sim.results["trades"]]
    assert [a for a, _ in actions] == ["ENTRY", "EXIT"]


def test_engine_does_not_keep_a_position_it_did_not_get():
    config = _config("trend_adaptive_rsi", {"trend_sma": 20})
    history = _history(list(np.linspace(200, 100, 80)))
    sim, engines, risks, _ = _simulator([config], {"AAPL": history})
    answers = [(False, "cooldown")] * 3
    risks["AAPL"].can_trade = lambda **_: answers.pop(0) if answers else (True, "OK")
    _run(sim, [config], engines, risks)
    assert [t["action"] for t in sim.results["trades"]][:1] == ["ENTRY"]


def test_minimum_hold_counts_replayed_weeks():
    params = {"slow_sma": 10, "fast_sma": 5, "min_hold_bars": 8}
    config = _config("greenblatt_weekly", params, "1Week")
    sim, engines, risks, _ = _simulator([config], {"AAPL": _history([100.0] * 120)})
    engine = engines["AAPL"]
    met = []
    engine.generate_signal = lambda bars, **_: met.append(engine.min_hold_checker()) or {
        "signal": "BUY",
        "reason": "test",
        "confidence": 1.0,
    }
    _run(sim, [config], engines, risks)
    held = met[1:]  # bought on the first check
    assert held[:7] == [False] * 7 and all(held[7:]) and len(held) > 10


def test_summary_counts_closed_trades_and_names_open_positions():
    config = _config("rsi_mean_reversion", {})
    history = _history([100.0] * 55 + [104.0] * 5 + [104.0] * 10 + [103.0] * 10)
    plan = {50: "BUY", 57: "SELL", 62: "BUY"}
    sim, engines, risks, _ = _simulator(
        [config], {"AAPL": history}, lambda _, bars: plan.get(len(bars), "HOLD")
    )
    text = _run(sim, [config], engines, risks)
    assert "Win Rate:</b> 100.0%" in text  # one closed trade, a win
    assert "Still open" in text and "AAPL" in text
