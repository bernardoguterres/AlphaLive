"""Verify that an AlphaLab HTTP export loads with the same settings in AlphaLive."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

LIVE = Path(__file__).resolve().parents[1]
_LAB = LIVE.parent / "AlphaLab"
if not _LAB.is_dir() and (LIVE.parent / "alphalab").is_dir():
    _LAB = LIVE.parent / "alphalab"
sys.path[:0] = [str(LIVE), str(_LAB / "backend")]

from alphalab.api.routes import create_app
from alphalive.config import load_strategy
from verify_ecosystem import write_python_evidence


def verify(directory):
    dates = pd.date_range("2005-01-02", periods=800, freq="W-SUN")
    random = np.random.default_rng(42)
    close = 100 + random.normal(0, 0.5, len(dates)).cumsum()
    bars = pd.DataFrame(
        {
            "Open": close,
            "High": close + 0.5,
            "Low": close - 0.5,
            "Close": close,
            "Volume": 1_000_000,
        },
        index=dates,
    )
    fetcher = Mock()
    fetcher.fetch.return_value = {"data": bars}
    with patch("alphalab.api.routes.DataFetcher", return_value=fetcher):
        client = create_app().test_client()
    backtest = client.post(
        "/api/strategies/backtest",
        json={
            "ticker": "AAPL",
            "strategy": "ma_crossover",
            "start_date": dates[0].date().isoformat(),
            "end_date": dates[-1].date().isoformat(),
            "interval": "1wk",
            "params": {
                "short_window": 11,
                "long_window": 31,
                "cooldown_days": 5,
                "volume_confirmation": False,
            },
            "risk_settings": {"stop_loss_pct": 2.5, "max_position_size_pct": 25.0},
            "drawdown_halt_enabled": False,
        },
    )
    if backtest.status_code != 200:
        raise AssertionError(
            f"Backtest HTTP {backtest.status_code}: {backtest.get_json()}"
        )
    fetcher.fetch.assert_called_once_with(
        "AAPL", dates[0].date().isoformat(), dates[-1].date().isoformat(), "1wk"
    )
    run = backtest.get_json()["data"]
    trades = run["total_trades"]
    if type(trades) is not int or trades <= 0:
        raise AssertionError("Backtest fixture did not exercise a completed trade")
    if run["drawdown_halt"]["threshold_pct"] is not None:
        raise AssertionError("Backtest did not disable the drawdown halt")

    export = client.post(
        "/api/strategies/export", json={"backtest_id": run["backtest_id"]}
    )
    if export.status_code != 200:
        raise AssertionError(f"Export HTTP {export.status_code}: {export.get_json()}")
    exported = export.get_json()
    if (
        exported["strategy"]["parameters"].get("volume_confirmation") is not False
        or exported["risk"].get("drawdown_halt_enabled") is not False
    ):
        raise AssertionError("Export did not preserve the requested backtest flags")
    path = directory / "strategy.json"
    path.write_bytes(export.data)
    loaded = load_strategy(str(path))
    actual = (
        loaded.ticker,
        loaded.timeframe,
        loaded.strategy.name,
        loaded.strategy.parameters["fast_period"],
        loaded.strategy.parameters["slow_period"],
        loaded.execution.cooldown_bars,
        loaded.risk.stop_loss_pct,
        loaded.risk.max_position_size_pct,
    )
    expected = ("AAPL", "1Week", "ma_crossover", 11, 31, 5, 2.5, 25.0)
    if actual != expected:
        raise AssertionError(f"AlphaLive loaded {actual}, expected {expected}")
    volume_confirmation = loaded.strategy.parameters["volume_confirmation"]
    drawdown_halt_enabled = loaded.risk.drawdown_halt_enabled
    if volume_confirmation is not False or drawdown_halt_enabled is not False:
        raise AssertionError(
            f"AlphaLive loaded unexpected backtest flags: "
            f"volume_confirmation={volume_confirmation}, "
            f"drawdown_halt_enabled={drawdown_halt_enabled}"
        )
    print(
        f"AlphaLab backtest -> export -> AlphaLive loader: {trades} completed backtest trades; simulation settings preserved"
    )
    return {
        "completed_trades": trades,
        "settings": actual,
        "volume_confirmation": volume_confirmation,
        "drawdown_halt_enabled": drawdown_halt_enabled,
    }


if __name__ == "__main__":
    evidence = sys.argv[1] if len(sys.argv) > 1 else None
    write_python_evidence("strategy-export", evidence, required=False)
    with TemporaryDirectory(prefix="alpha-export-") as folder:
        result = verify(Path(folder))
    write_python_evidence("strategy-export", evidence, **result)
