"""The read-only helper scripts must show what the bot really does."""

import importlib.util
import logging
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from alphalive import main
from alphalive.config import load_strategy
from alphalive.execution.risk_manager import GlobalRiskManager
from alphalive.strategy.signal_engine import SignalEngine
from tests.test_execution_lifecycle_sim import build, ctl, last_coid, sim  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent


def _script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_log_analysis_reads_the_lines_the_bot_writes(sim, tmp_path):  # noqa: F811
    om, risk, state = build(sim, tmp_path / "state.json")
    market_data = Mock()
    market_data.get_latest_bars.return_value = pd.DataFrame(
        {"open": [100.0, 100.0], "close": [100.0, 100.0]},
        index=pd.date_range("2024-01-01", periods=2),
    )
    market_data.get_current_price.return_value = 100.0
    paused = GlobalRiskManager()

    def check(signal, day):
        engine = Mock()
        engine.generate_signal.return_value = {
            "signal": signal,
            "confidence": 1.0,
            "reason": "test",
        }
        engine.get_state.return_value = {}
        main._check_signal_for_strategy(
            om.config,
            datetime(2024, 1, day, 9, 40, tzinfo=main.ET),
            set(),
            {},
            market_data,
            {"AAPL": engine},
            {"AAPL": om},
            None,
            om.broker,
            Mock(),
            paused,
            state,
        )

    log = tmp_path / "alphalive.log"
    handler = logging.FileHandler(log)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"
        )
    )
    logger = logging.getLogger("alphalive")
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        check("HOLD", 2)
        check("BUY", 3)
        buy = last_coid(sim)
        ordered = float(sim.order(buy)["qty"])
        for filled in (1, ordered):  # cumulative: a partial fill, then the rest
            ctl(sim, "fill", client_order_id=buy, qty=filled, price=100)
            om.sync_open_intents()
        risk.trades_today = risk.max_trades_per_day
        om._recent_order_index.clear()
        check("BUY", 4)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
        handler.close()

    found = _script("analyze_logs").parse_log_file(log)
    assert [s["signal"] for s in found["signals"]] == ["HOLD", "BUY", "BUY"]
    assert [b["signal"] for b in found["blocks"]] == ["BUY"]
    assert {t["side"] for t in found["trades"]} == {"BUY"}
    assert sum(t["qty"] for t in found["trades"]) == pytest.approx(ordered)
    assert ["COST SAFETY LIMIT" in e["line"] for e in found["errors"]] == [True]


@pytest.mark.parametrize(
    "config",
    [
        "rsi_simple_SPY_15Min",
        "trend_adaptive_SPY_1Hour",
        "ma_crossover_AAPL",
        "greenblatt_weekly_AAPL",
    ],
)
def test_signal_monitor_shows_the_engine_decision(config, monkeypatch, capsys):
    monitor = _script("live_signal_monitor")
    path = f"configs/production/{config}.json"
    strategy = load_strategy(str(ROOT / path))
    close = pd.Series([100 + (i % 17) - i * 0.05 for i in range(300)])
    bars = pd.DataFrame(
        {
            "open": close,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": 1e6,
        }
    )
    bars.index = pd.date_range("2024-01-01", periods=300, freq="D", tz="UTC")
    asked = []

    class Bars:
        def __init__(self, *_):
            pass

        def get_latest_bars(self, ticker, timeframe, lookback_bars):
            asked.append((ticker, timeframe))
            return bars.copy()

    monkeypatch.setattr(monitor, "MarketDataFetcher", Bars)
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    monkeypatch.setattr("sys.argv", ["monitor", "--config", path])
    monitor.main()

    expected = SignalEngine(strategy).generate_signal(bars.copy())
    out = capsys.readouterr().out
    assert f"Signal: {expected['signal']} " in out
    assert expected["reason"] in out
    assert set(asked) == {(strategy.ticker, strategy.timeframe)}


def test_every_shipped_config_loads():
    paths = sorted((ROOT / "configs").rglob("*.json"))
    assert paths
    broken = []
    for path in paths:
        try:
            load_strategy(str(path))
        except Exception as e:
            broken.append(f"{path.name}: {type(e).__name__}")
    assert broken == []
