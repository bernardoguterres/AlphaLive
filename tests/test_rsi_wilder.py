"""Canonical Wilder RSI tests (Prompt 2.5 remediation, 2026-08-15).

See FINAL_ENGINEERING_AUDIT.md / END_TO_END_VALIDATION.md for the two
defects this fixes: (A) AlphaLab's rsi_period parameter was accepted but
never actually used by RSIMeanReversion; (B) AlphaLab's old RSI formula
(raw EWM, no warm-up guard) and AlphaLive's (the `ta` library) disagreed
numerically, causing real signal-parity failures on fresh runtime data.

The golden values below are pinned literals, independently duplicated in
AlphaLab's tests/test_rsi_wilder.py - both repos assert against the SAME
numbers rather than importing a shared dependency, matching this
project's "two independent implementations + parity test" pattern.
"""

import pandas as pd
import pytest

from alphalive.strategy.indicators import rsi_wilder
from alphalive.strategy_schema import StrategySchema

# 30-bar deterministic mixed sequence, identical to AlphaLab's fixture.
GOLDEN_CLOSES = [
    100.00,
    100.50,
    100.25,
    101.00,
    100.75,
    101.50,
    102.00,
    101.25,
    102.50,
    103.00,
    102.75,
    103.50,
    104.00,
    103.25,
    104.50,
    105.00,
    104.25,
    105.50,
    106.00,
    105.25,
    106.50,
    107.00,
    106.25,
    107.50,
    108.00,
    107.25,
    108.50,
    109.00,
    108.25,
    109.50,
]


def _close():
    return pd.Series(GOLDEN_CLOSES)


def test_rsi_wilder_steady_state_values_period_14():
    r = rsi_wilder(_close(), 14)
    assert r.iloc[19] == pytest.approx(69.36129, abs=1e-5)
    assert r.iloc[29] == pytest.approx(71.86734, abs=1e-5)


def _make_config(period: int) -> StrategySchema:
    return StrategySchema(
        schema_version="1.0",
        strategy={
            "name": "rsi_mean_reversion",
            "parameters": {
                "period": period,
                "oversold": 30,
                "overbought": 70,
                "use_bb_confirmation": False,
            },
        },
        ticker="AAPL",
        timeframe="1Day",
        risk={
            "stop_loss_pct": 2.0,
            "take_profit_pct": 5.0,
            "max_position_size_pct": 10.0,
            "max_daily_loss_pct": 5.0,
            "max_open_positions": 3,
            "portfolio_max_positions": 10,
        },
        execution={"order_type": "market"},
        safety_limits={},
        metadata={
            "exported_from": "test_rsi_wilder",
            "exported_at": "2026-08-15T00:00:00",
            "alphalab_version": "1.0.0",
            "backtest_id": f"rsi_wilder_test_{period}",
            "backtest_period": {"start": "2024-01-01", "end": "2024-02-01"},
            "performance": {
                "sharpe_ratio": 0.0,
                "sortino_ratio": 0.0,
                "total_return_pct": 0.0,
                "max_drawdown_pct": 0.0,
                "win_rate_pct": 0.0,
                "profit_factor": 1.0,
                "total_trades": 0,
                "calmar_ratio": 0.0,
            },
        },
    )


def _bars_from_prices(prices):
    data = [
        {"open": p, "high": p + 0.5, "low": p - 0.5, "close": p, "volume": 1_000_000}
        for p in prices
    ]
    df = pd.DataFrame(data)
    df.index = pd.date_range(
        start="2024-01-01", periods=len(prices), freq="D", tz="America/New_York"
    )
    return df
