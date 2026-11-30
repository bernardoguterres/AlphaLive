"""Exercise live warmup and signal checks with a date-filtered synthetic feed."""

from datetime import datetime
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from alphalive import main as live
from alphalive.data import market_data
from alphalive.strategy.signal_engine import SignalEngine

ET = ZoneInfo("America/New_York")
MORNING = datetime(2025, 11, 25, 9, 35, tzinfo=ET)


def make_bars(index, closes=None):
    if closes is None:
        closes = [100.0] * (len(index) - 1) + [101.0]
    return pd.DataFrame(
        {
            "open": 100.0,
            "high": 102.0,
            "low": 98.0,
            "close": closes,
            "volume": 1000,
        },
        index=index,
    )


def daily_bars(count, closes=None):
    index = pd.bdate_range(end="2025-11-24", periods=count, tz=ET)
    return make_bars(index, closes)


@pytest.fixture
def config(sample_strategy_config):
    cfg = sample_strategy_config
    cfg.strategy.parameters.update(fast_period=2, slow_period=500)
    cfg.strategy.parameters.pop("cooldown_days", None)
    cfg.execution.bear_market_filter = False
    return cfg


@pytest.fixture
def synthetic_feed(monkeypatch):
    def make(ticker, bars, now=MORNING):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        def get_bars(request):
            start = pd.to_datetime(request.start, utc=True)
            end = pd.to_datetime(request.end, utc=True)
            data = bars.loc[start:end].copy()
            data.index = pd.MultiIndex.from_product(
                [[ticker], data.index.tz_convert("UTC")]
            )
            return Mock(df=data)

        client = Mock(spec=["get_stock_bars"])
        client.get_stock_bars.side_effect = get_bars
        monkeypatch.setattr(market_data, "datetime", Clock)
        monkeypatch.setattr(
            market_data, "StockHistoricalDataClient", Mock(return_value=client)
        )
        monkeypatch.setattr(market_data, "install_request_timeout", Mock())
        return market_data.MarketDataFetcher("synthetic", "synthetic"), client

    return make


def run_periodic_check(monkeypatch, cfg, fetcher, engine, now=MORNING):
    bot_state = Mock()
    manager = Mock()
    manager.risk.signal_timeout_seconds = 5
    broker = Mock()
    monkeypatch.setattr(live, "should_run_signal_check", Mock(return_value=True))
    monkeypatch.setattr(
        live, "run_pre_execution_checks", AsyncMock(return_value=(False, {}))
    )
    live._check_signal_for_strategy(
        cfg,
        now,
        set(),
        {},
        fetcher,
        {cfg.ticker: engine},
        {cfg.ticker: manager},
        Mock(),
        broker,
        Mock(),
        Mock(),
        bot_state,
    )
    broker.get_account.assert_not_called()
    manager.execute_signal.assert_not_called()
    return bot_state


@pytest.mark.parametrize("startup", [False, True], ids=["periodic", "startup"])
@pytest.mark.parametrize(
    "configured_cooldown,bars_since_sell",
    [(None, 2), (8, 8)],
    ids=["recent-sell-default-cooldown", "sell-at-configured-boundary"],
)
def test_live_ma_replays_prior_sell_during_cooldown(
    monkeypatch, config, synthetic_feed, startup, configured_cooldown, bars_since_sell
):
    cooldown = 5 if configured_cooldown is None else configured_cooldown
    if configured_cooldown is not None:
        config.strategy.parameters["cooldown_days"] = configured_cooldown
    count = 501 + cooldown
    closes = (
        [100.0] * (count - bars_since_sell - 1)
        + [99.0] * (bars_since_sell - 1)
        + [100.0, 101.0]
    )
    history = daily_bars(count, closes)

    engine = SignalEngine(config)
    assert engine.generate_signal(history.iloc[:-bars_since_sell])["signal"] == "SELL"
    unfiltered_config = config.model_copy(deep=True)
    unfiltered_config.strategy.parameters["cooldown_days"] = 0
    assert SignalEngine(unfiltered_config).generate_signal(history)["signal"] == "BUY"

    fetcher, client = synthetic_feed(config.ticker, history)
    if startup:
        # Observe the startup decision before periodic can fetch missing history.
        generate = Mock(wraps=engine.generate_signal)
        monkeypatch.setattr(engine, "generate_signal", generate)
        live._run_startup_warmup([config], fetcher, {config.ticker: engine}, Mock())
        assert len(generate.call_args.args[0]) == count
    state = run_periodic_check(monkeypatch, config, fetcher, engine)

    assert state.record_signal.call_args.args[:2] == (config.ticker, "HOLD")
    state.mark_daily_eval_done.assert_called_once()
    client.get_stock_bars.assert_called_once()


@pytest.mark.parametrize(
    "available", [500, 520], ids=["short-provider", "full-provider"]
)
def test_growing_lookback_refreshes_cache_once(synthetic_feed, available):
    ticker = "SYNTH"
    fetcher, client = synthetic_feed(ticker, daily_bars(available))

    assert len(fetcher.get_latest_bars(ticker, "1Day", 500)) == 500
    expected = min(available, 501)
    assert len(fetcher.get_latest_bars(ticker, "1Day", 501)) == expected
    assert client.get_stock_bars.call_count == 2

    assert len(fetcher.get_latest_bars(ticker, "1Day", 501)) == expected
    fetcher.get_latest_bars(ticker, "1Day", 500)
    assert client.get_stock_bars.call_count == 2


@pytest.mark.parametrize("market_holidays", [False, True], ids=["weekends", "holidays"])
@pytest.mark.parametrize(
    "timeframe,minutes,hour,minute", [("15Min", 15, 15, 45), ("1Hour", 60, 16, 0)]
)
def test_maximum_ma_window_with_regular_session_intraday_feed(
    monkeypatch,
    config,
    synthetic_feed,
    timeframe,
    minutes,
    hour,
    minute,
    market_holidays,
):
    now = datetime(2025, 11, 25, hour, minute, tzinfo=ET)
    sessions = pd.bdate_range(end=now.date(), periods=140, tz=ET)
    if market_holidays:
        closures = pd.DatetimeIndex(["2025-11-17", "2025-11-18"], tz=ET)
        sessions = sessions.difference(closures)
    interval = pd.Timedelta(minutes=minutes)
    index = pd.DatetimeIndex(
        [
            session + pd.Timedelta(hours=9, minutes=30 + elapsed)
            for session in sessions
            for elapsed in range(0, 390, minutes)
        ]
    )
    history = make_bars(index[index + interval <= now])
    config.timeframe = timeframe
    engine = SignalEngine(config)
    generate = Mock(wraps=engine.generate_signal)
    monkeypatch.setattr(engine, "generate_signal", generate)
    fetcher, client = synthetic_feed(config.ticker, history, now)

    state = run_periodic_check(monkeypatch, config, fetcher, engine, now)

    assert len(generate.call_args.args[0]) == 506
    assert state.record_signal.call_args.args[:2] == (config.ticker, "BUY")
    client.get_stock_bars.assert_called_once()
