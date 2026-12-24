#!/usr/bin/env python3
"""
Live Signal Monitor - show what the bot would decide on the latest bar.

Uses the bot's own config loader, market data and signal engine, so the signal,
the bars and the indicators are the ones the bot sees. Read-only: no orders.

The engine starts without a position. A running bot that holds the ticker can
give a SELL where this shows HOLD.

Usage:
    python scripts/live_signal_monitor.py --config configs/production/rsi_simple_SPY_15Min.json
    python scripts/live_signal_monitor.py --config configs/production/rsi_simple_SPY_15Min.json --watch
"""

import argparse
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from alphalive.config import load_strategy
from alphalive.data.market_data import MarketDataFetcher
from alphalive.main import _evaluate_runtime_signal, _signal_lookback
from alphalive.strategy.signal_engine import SignalEngine


def resolve_config_path(config_path: str) -> str:
    """Accept a path relative to the current or the AlphaLive directory."""
    project = Path(__file__).resolve().parent.parent / config_path
    for path in (Path(config_path), project):
        if path.exists():
            return str(path)
    sys.exit(f"Error: Config file not found: {config_path} (also tried {project})")


def check(config, market_data) -> dict:
    """Signal, indicators and last bar for one strategy."""
    df = market_data.get_latest_bars(
        ticker=config.ticker,
        timeframe=config.timeframe,
        lookback_bars=_signal_lookback(config, 200),
    )
    df, result = _evaluate_runtime_signal(
        config, market_data, df, SignalEngine(config).generate_signal
    )
    return {**result, "bar": df.index[-1], "close": float(df["close"].iloc[-1])}


def show(config, result: dict) -> None:
    print("=" * 80)
    print(f"{config.strategy.name} on {config.ticker} @ {config.timeframe}")
    print("=" * 80)
    print(f"Last completed bar: {result['bar']} | Close: ${result['close']:.2f}")
    print(f"Signal: {result['signal']} ({result.get('confidence', 0.0):.0%})")
    print(f"Reason: {result.get('reason', '')}")
    if not result.get("warmup_complete", True):
        print("Warm-up is not complete: too few bars for this strategy")
    for name, value in (result.get("indicators") or {}).items():
        shown = f"{value:.4f}" if isinstance(value, float) else value
        print(f"  {name}: {shown}")


def main():
    parser = argparse.ArgumentParser(description="Show the bot's current signal")
    parser.add_argument("--config", required=True, help="Path to strategy config file")
    parser.add_argument("--watch", action="store_true", help="Repeat until Ctrl+C")
    parser.add_argument(
        "--interval", type=int, default=60, help="Seconds between checks (--watch)"
    )
    args = parser.parse_args()

    api_key = os.getenv("ALPACA_API_KEY")
    secret_key = os.getenv("ALPACA_SECRET_KEY")
    if not api_key or not secret_key:
        sys.exit("Error: set ALPACA_API_KEY and ALPACA_SECRET_KEY")

    logging.basicConfig(level=logging.CRITICAL)
    config = load_strategy(resolve_config_path(args.config))
    market_data = MarketDataFetcher(api_key, secret_key)
    try:
        while True:
            try:
                show(config, check(config, market_data))
            except Exception as e:
                if not args.watch:
                    sys.exit(f"Error: {e}")
                print(f"Error: {e}")
            if not args.watch:
                return
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nStopped")


if __name__ == "__main__":
    main()
