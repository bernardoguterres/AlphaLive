"""Exercise live warmup and signal checks with a date-filtered synthetic feed."""

from datetime import datetime
from unittest.mock import AsyncMock, Mock, call
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from alphalive import main as live
from alphalive.data import market_data
from alphalive.strategy.signal_engine import SignalEngine

ET = ZoneInfo("America/New_York")
MORNING = datetime(2025, 11, 25, 9, 35, tzinfo=ET)
EVENT_BAR = pd.Timestamp("2025-11-24", tz=ET)
AMBIGUOUS_REASON = "MA crossover cooldown is ambiguous with the available history"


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


@pytest.mark.parametrize(
    "execution_choice,param_choice,env_choice,available,lookback,expected",
    [
        pytest.param(True, False, "off", 221, 221, "HOLD", id="execution-on"),
        pytest.param(False, True, "on", 221, 206, "BUY", id="execution-off"),
        pytest.param(None, True, "off", 221, 221, "HOLD", id="parameter-on"),
        pytest.param(None, False, "on", 221, 206, "BUY", id="parameter-off"),
        pytest.param(None, None, "on", 221, 221, "HOLD", id="env-on"),
        pytest.param(None, None, "off", 221, 206, "BUY", id="env-off"),
        pytest.param(None, None, None, 221, 221, "HOLD", id="default-on"),
        pytest.param(None, None, "invalid", 221, 221, "HOLD", id="invalid-env"),
        pytest.param(True, None, None, 220, 221, "BUY", id="short-provider"),
    ],
)
def test_periodic_ma_history_for_bear_market_filter(
    monkeypatch,
    config,
    synthetic_feed,
    execution_choice,
    param_choice,
    env_choice,
    available,
    lookback,
    expected,
):
    config.strategy.parameters.update(fast_period=2, slow_period=200, cooldown_days=5)
    if param_choice is not None:
        config.strategy.parameters["bear_market_filter"] = param_choice
    config.execution.bear_market_filter = execution_choice
    if env_choice is None:
        monkeypatch.delenv("ENABLE_BEAR_MARKET_FILTER", raising=False)
    else:
        monkeypatch.setenv("ENABLE_BEAR_MARKET_FILTER", env_choice)

    # A bullish cross on the final bar, with price still below a falling SMA_200.
    closes = [106.0 - i * 0.01 for i in range(600)] + [95.0, 106.0, 100.0]
    bars = daily_bars(available, closes[-available:])
    bars = bars.assign(open=bars.close, high=bars.close + 0.25, low=bars.close - 0.25)
    fetcher, client = synthetic_feed(config.ticker, bars)
    fetch = Mock(wraps=fetcher.get_latest_bars)
    monkeypatch.setattr(fetcher, "get_latest_bars", fetch)

    state = run_periodic_check(monkeypatch, config, fetcher, SignalEngine(config))

    ticker, signal, reason = state.record_signal.call_args.args
    assert (ticker, signal) == (config.ticker, expected), reason
    assert ("Bear market filter" in reason) == (expected == "HOLD")
    state.mark_daily_eval_done.assert_called_once()
    fetch.assert_called_once_with(
        ticker=config.ticker, timeframe="1Day", lookback_bars=lookback
    )
    client.get_stock_bars.assert_called_once()


@pytest.mark.parametrize("slow", [200, 500])
def test_identical_suffix_with_opposite_known_start_signals_stays_incomplete(
    monkeypatch, config, synthetic_feed, slow
):
    config.strategy.parameters.update(slow_period=slow)
    closes = [100.0] * (slow - 1) + [101.0, 99.0, 102.0, 98.0, 103.0, 97.0, 104.0]
    histories = [daily_bars(slow + 7, [first, *closes]) for first in (100.0, 99.0)]
    pd.testing.assert_frame_equal(histories[0].iloc[1:], histories[1].iloc[1:])

    for bars, expected in zip(histories, ("BUY", "HOLD")):
        assert bars.index[-1] == EVENT_BAR
        assert SignalEngine(config).generate_signal(bars)["signal"] == expected

        reentry_config = config.model_copy(deep=True)
        reentry_config.strategy.parameters["reentry_after_protective_exit"] = True
        engine = SignalEngine(reentry_config)
        engine.mark_protective_exit(bars.index[-4])
        before = engine.get_state()
        fetcher, client = synthetic_feed(config.ticker, bars)
        fetch = Mock(wraps=fetcher.get_latest_bars)
        monkeypatch.setattr(fetcher, "get_latest_bars", fetch)
        state = run_periodic_check(monkeypatch, reentry_config, fetcher, engine)

        assert state.record_signal.call_args.args == (
            config.ticker,
            "HOLD",
            AMBIGUOUS_REASON,
        )
        state.mark_daily_eval_done.assert_not_called()
        state.save_engine_state.assert_not_called()
        live.run_pre_execution_checks.assert_not_called()
        assert engine.get_state() == before
        assert fetch.call_args_list == [
            call(ticker=config.ticker, timeframe="1Day", lookback_bars=slow + 6),
            call(
                ticker=config.ticker,
                timeframe="1Day",
                lookback_bars=max(250, slow + 6) + 100,
            ),
        ]
        assert client.get_stock_bars.call_count == 2


@pytest.mark.parametrize("startup", [False, True], ids=["periodic", "startup"])
def test_expansion_resolves_crossover_with_quiet_history(
    monkeypatch, config, synthetic_feed, startup
):
    # Adding one earlier bar still leaves the repeated touches ambiguous.
    # Ten earlier quiet bars establish that cooldown was clear at the first BUY.
    closes = [100.0] * 509 + [101.0, 99.0, 102.0, 98.0, 103.0, 97.0, 104.0]
    bars = daily_bars(len(closes), closes)
    assert bars.index[-1] == EVENT_BAR
    engine = SignalEngine(config)
    initial = engine.generate_signal(bars.tail(506), history_start_known=False)
    assert initial["cooldown_ambiguous"] is True and initial["warmup_complete"] is False
    assert engine.generate_signal(bars)["signal"] == "BUY"
    engine = SignalEngine(config)
    before = engine.get_state()
    fetcher, client = synthetic_feed(config.ticker, bars)
    notifier = Mock()

    if startup:
        live._run_startup_warmup([config], fetcher, {config.ticker: engine}, notifier)
        assert "Test signal: BUY" in notifier.send_message.call_args.args[0]
        assert "Bars loaded: 516" in notifier.send_message.call_args.args[0]
        notifier.send_alert.assert_not_called()
        assert engine.get_state() == before

    state = run_periodic_check(monkeypatch, config, fetcher, engine)
    assert state.record_signal.call_args.args[:2] == (config.ticker, "BUY")
    state.mark_daily_eval_done.assert_called_once_with(config.ticker, "2025-11-25")
    assert client.get_stock_bars.call_count == 2


def test_ambiguous_startup_signals_incomplete(config, synthetic_feed):
    bars = daily_bars(501)
    engine = SignalEngine(config)
    fetcher, client = synthetic_feed(config.ticker, bars)
    notifier = Mock()
    live._run_startup_warmup([config], fetcher, {config.ticker: engine}, notifier)

    notifier.send_message.assert_not_called()
    assert AMBIGUOUS_REASON in notifier.send_alert.call_args.args[0]
    assert client.get_stock_bars.call_count == 2


@pytest.mark.parametrize("original_present", [False, True])
def test_expansion_targets_original_completed_bar(
    monkeypatch, config, original_present
):
    bars = daily_bars(516)
    newer_bar = make_bars(pd.DatetimeIndex([EVENT_BAR + pd.Timedelta(days=1)]), [95.0])
    expanded = pd.concat([bars, newer_bar])
    if not original_present:
        expanded = expanded.drop(EVENT_BAR)
    fetcher = Mock()
    fetcher.get_latest_bars.side_effect = [bars.tail(501), expanded]
    engine = SignalEngine(config)
    generate = Mock(wraps=engine.generate_signal)
    monkeypatch.setattr(engine, "generate_signal", generate)

    state = run_periodic_check(monkeypatch, config, fetcher, engine)

    assert fetcher.get_latest_bars.call_count == 2
    assert generate.call_args.args[0].index[-1] == EVENT_BAR
    if original_present:
        assert generate.call_count == 2
        assert state.record_signal.call_args.args[:2] == (config.ticker, "BUY")
        state.mark_daily_eval_done.assert_called_once_with(config.ticker, "2025-11-25")
    else:
        generate.assert_called_once()
        assert state.record_signal.call_args.args == (
            config.ticker,
            "HOLD",
            AMBIGUOUS_REASON,
        )
        state.mark_daily_eval_done.assert_not_called()


@pytest.mark.parametrize("fetch_error", [False, True])
def test_incomplete_weekly_releases_claim(monkeypatch, config, fetch_error):
    config.timeframe = "1Week"
    bars = make_bars(pd.date_range(end="2025-11-21", periods=501, freq="W-FRI", tz=ET))
    fetcher = Mock()
    fetcher.get_latest_bars.side_effect = [
        bars,
        (
            market_data.DataStaleError("Expanded history unavailable")
            if fetch_error
            else bars
        ),
    ]

    state = run_periodic_check(monkeypatch, config, fetcher, SignalEngine(config))

    assert state.record_signal.call_args.args == (
        config.ticker,
        "HOLD",
        AMBIGUOUS_REASON,
    )
    state.end_weekly_eval.assert_called_once_with(config.ticker, "2025-W48")
    state.mark_weekly_eval_done.assert_not_called()
    state.mark_daily_eval_done.assert_not_called()
    state.save_engine_state.assert_not_called()
    live.run_pre_execution_checks.assert_not_called()
    assert fetcher.get_latest_bars.call_count == 2


def test_full_expansion_can_still_be_ambiguous(monkeypatch, config, synthetic_feed):
    config.strategy.parameters["cooldown_days"] = 100
    # Each pair closes at an exact SMA tie. The next uptick is another raw BUY.
    touches = [
        100 + sign * (i // 2 + 1) / 128 for i, sign in enumerate([1, -1] * 100 + [1])
    ]
    bars = daily_bars(701, [100.0] * 500 + touches)
    fetcher, client = synthetic_feed(config.ticker, bars)
    engine = SignalEngine(config)
    generate = Mock(wraps=engine.generate_signal)
    monkeypatch.setattr(engine, "generate_signal", generate)

    state = run_periodic_check(monkeypatch, config, fetcher, engine)

    assert [len(c.args[0]) for c in generate.call_args_list] == [601, 701]
    assert state.record_signal.call_args.args == (
        config.ticker,
        "HOLD",
        AMBIGUOUS_REASON,
    )
    state.mark_daily_eval_done.assert_not_called()
    assert client.get_stock_bars.call_count == 2


@pytest.mark.parametrize("startup", [False, True], ids=["periodic", "startup"])
@pytest.mark.parametrize(
    "configured_cooldown,bars_since_sell,expected",
    [(None, 2, "HOLD"), (8, 8, "HOLD"), (8, 9, "BUY")],
    ids=[
        "recent-sell-default-cooldown",
        "at-cooldown-boundary",
        "after-cooldown-boundary",
    ],
)
def test_live_ma_replays_prior_sell_during_cooldown(
    monkeypatch,
    config,
    synthetic_feed,
    startup,
    configured_cooldown,
    bars_since_sell,
    expected,
):
    cooldown = 5 if configured_cooldown is None else configured_cooldown
    if configured_cooldown is not None:
        config.strategy.parameters["cooldown_days"] = configured_cooldown
    count = 501 + max(cooldown, bars_since_sell)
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
        assert len(generate.call_args.args[0]) == 501 + cooldown
    state = run_periodic_check(monkeypatch, config, fetcher, engine)

    assert state.record_signal.call_args.args[:2] == (config.ticker, expected)
    state.mark_daily_eval_done.assert_called_once()
    client.get_stock_bars.assert_called_once()


def test_resolved_crossover_preserves_protective_reentry(config):
    bars = daily_bars(506, [100.0] * 503 + [99.0, 100.0, 101.0])
    engine = SignalEngine(config)
    result = engine.generate_signal(bars, history_start_known=False)
    assert result["signal"] == "HOLD" and result["warmup_complete"] is True

    config.strategy.parameters["reentry_after_protective_exit"] = True
    engine = SignalEngine(config)
    engine.mark_protective_exit(bars.index[-4])
    result = engine.generate_signal(bars, history_start_known=False)
    assert result["signal"] == "BUY"
    assert result["reason"].startswith("Re-entry after protective exit")

    result = engine.generate_signal(bars.iloc[:-2], history_start_known=False)
    assert (
        result["signal"] == "SELL" and engine.get_state()["protective_exit_ts"] is None
    )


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
