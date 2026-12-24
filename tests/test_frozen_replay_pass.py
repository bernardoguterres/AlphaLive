"""
Frozen Replay Pass: End-to-End Integration across AlphaLab, AlphaLive, and AlphaSignal.

Priority: Proving that an actual AlphaLab export can travel through AlphaLive's
signal, risk, and order paths with a fake broker (AlpacaSim), including when
AlphaSignal or the broker misbehaves, with crash recovery and zero external calls.
"""

from datetime import datetime, timezone
import os
from pathlib import Path
import sys
from typing import List, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

# Set up paths for cross-repo imports (if sibling checkout and dependencies exist)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
ALPHALAB_BACKEND = (PROJECT_ROOT.parent / "AlphaLab" / "backend").resolve()
if not ALPHALAB_BACKEND.is_dir() and (PROJECT_ROOT.parent / "alphalab" / "backend").is_dir():
    ALPHALAB_BACKEND = (PROJECT_ROOT.parent / "alphalab" / "backend").resolve()

try:
    if ALPHALAB_BACKEND.is_dir() and str(ALPHALAB_BACKEND) not in sys.path:
        sys.path.insert(0, str(ALPHALAB_BACKEND))
    from alphalab.api.helpers import _build_export_json, _translate_params_for_export  # type: ignore
    ALPHALAB_AVAILABLE = True
except Exception:
    ALPHALAB_AVAILABLE = False
    _build_export_json = None
    _translate_params_for_export = None

# AlphaLive imports
from alphalive.services.alphasignal_client import (
    GATE_STATUS_MISCONFIGURED_BLOCK,
    IDENTITY_VERIFIED,
)
from alphalive.state import (
    INTENT_CANCELLED,
    INTENT_FILLED,
    INTENT_PREPARED,
    INTENT_UNCERTAIN,
)
from alphalive.strategy.signal_engine import SignalEngine
from tests.broker_sim.alpaca_sim import AlpacaSim
from tests.test_multi_ticker_parity import (
    STRATEGIES,
    TICKERS,
    load_fixture,
    load_expected_signals,
    measure_parity,
    manifest_params,
)

ET = ZoneInfo("America/New_York")


# ============================================================================
# Section 2: Signal Parity Seeded Replay
# ============================================================================


def test_signal_parity_seeded_replay(capsys, monkeypatch):
    monkeypatch.setenv("ENABLE_BEAR_MARKET_FILTER", "false")
    """Replay identical seeded bars through AlphaLab oracle and AlphaLive's
    SignalEngine across all 7 daily strategies on SPY and MSFT fixtures."""
    total_bars_compared = 0
    total_decision_bars = 0
    fixture_summary = []

    for strat in STRATEGIES:
        strat_name = strat["name"]
        params = manifest_params(strat_name)
        for ticker in TICKERS:
            parity = measure_parity(ticker, strat_name, params)
            bars = parity["bars"]
            decisions = parity["decision_bars"]
            agreement = parity["decision_agreement"]
            mismatches = parity["mismatches"]

            total_bars_compared += bars
            total_decision_bars += decisions
            fixture_summary.append({
                "ticker": ticker,
                "strategy": strat_name,
                "bars": bars,
                "decision_bars": decisions,
                "decision_agreement": agreement,
                "mismatch_count": len(mismatches),
            })

            assert agreement == 1.0, f"Mismatch in {strat_name} on {ticker}: {mismatches[:1]}"
            assert len(mismatches) == 0

    assert total_bars_compared == 7000  # 7 strategies * 2 tickers * 500 bars
    assert total_decision_bars > 0
    # Print summary table for morning report
    print(f"\n[Signal Parity Summary] Compared {total_bars_compared} bars across 14 fixtures: {total_decision_bars} decision bars, 0 mismatches.")


# ============================================================================
# Section 4: Multi-Session Replay with AlpacaSim & Crash Recovery
# ============================================================================
