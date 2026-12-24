"""
Signal Generation Engine

Generates buy/sell signals based on strategy logic and market data.
Supports 8 strategies with exact AlphaLab parity.

CRITICAL: Signal logic must match AlphaLab backtest exactly.
Any divergence means live results won't match backtest expectations.

Performance Budget: <5 seconds per strategy (all indicators + signal logic)
Expected: <0.5s for 200 bars on Railway's shared vCPU
"""

import logging
import os
import time
from copy import deepcopy
from typing import Callable, Dict, Any, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from alphalive.strategy_schema import StrategySchema
from alphalive.strategy import indicators
from alphalive.utils.env_bool import parse_bool_env

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

# Strategies whose position state lives in the engine (_in_position) and
# whose AlphaLab twin keeps its own state machine running through a
# risk-overlay exit. ma_crossover is event-driven (and its opt-in re-entry
# needs the engine flat); the deterministic-replay strategies recompute
# their state from history and already ignore risk exits.
SHADOW_STRATEGIES = frozenset(
    {"bollinger_rsi_combo", "trend_adaptive_rsi", "greenblatt_weekly", "vwap_reversion"}
)
_MA_CROSSOVER_DEFAULT_COOLDOWN = 5
SMA_200_BEAR_FILTER_MIN_BARS = 221
# Bars left for a strategy to replay once its indicators are ready.
_REPLAY_BARS = 150


def ma_crossover_history_bars(params: dict) -> int:
    """Minimum bars for both SMAs on the latest and previous bar."""
    return max(params.get("fast_period", 10), params.get("slow_period", 20)) + 1


def ma_crossover_replay_bars(params: dict) -> int:
    """Fetch enough SMA history to detect crosses across the latest cooldown interval."""
    return ma_crossover_history_bars(params) + params.get(
        "cooldown_days", _MA_CROSSOVER_DEFAULT_COOLDOWN
    )


def strategy_history_bars(params: dict) -> int:
    """History for the strategies other than the MA crossover.

    The longest rolling window has to fill, and then leave bars over: several
    strategies work out their current position by replaying the window. RSI is
    smoothed over all earlier bars; after 14 periods the part that is missing
    weighs less than one millionth. A replay starts flat. After a few whole
    trades, each as long as the holding limit and cooldown, it nearly always has
    the same position as the full history; with very long holding limits not
    always (main._holding_limit_reached covers that).
    """

    def largest(*keys):
        return max((params.get(key) or 0 for key in keys), default=0)

    window = largest(
        "lookback",
        "period",
        "bb_period",
        "volume_ma_period",
        "vwap_period",
        "vwap_std_period",
        "fast_sma",
        "slow_sma",
    )
    window = max(window, largest("trend_sma") + largest("trend_lookback"))
    replay = max(
        _REPLAY_BARS, 3 * (largest("max_holding_days") + largest("cooldown_days"))
    )
    return max(window + replay, 14 * largest("rsi_period", "period") + 1)


def bear_market_filter_bars(strategy_name: str, params: dict) -> int:
    """Bars _is_bear_market needs before it can block an entry."""
    if strategy_name == "greenblatt_weekly":
        return params.get("slow_sma", 50) + 21
    return SMA_200_BEAR_FILTER_MIN_BARS


def bear_market_filter_enabled(execution, params) -> bool:
    """Resolve the execution override, legacy strategy parameter, and environment."""
    choice = getattr(execution, "bear_market_filter", None)
    if choice is None and isinstance(execution, dict):
        choice = execution.get("bear_market_filter")
    if choice is None:
        if hasattr(params, "get"):
            choice = params.get("bear_market_filter")
        else:
            choice = getattr(params, "bear_market_filter", None)
    if choice is not None:
        return bool(choice)

    try:
        return parse_bool_env(
            os.environ.get("ENABLE_BEAR_MARKET_FILTER"),
            var_name="ENABLE_BEAR_MARKET_FILTER",
            default=True,
        )
    except ValueError:
        # Preserve the default-on behavior for malformed legacy settings.
        return True


class SignalEngine:
    """
    Generates trading signals based on strategy configuration.

    Each strategy has its own signal generation logic that must
    match AlphaLab's backtest implementation exactly.
    """

    def __init__(self, config: StrategySchema):
        """
        Initialize signal engine.

        Args:
            config: Strategy configuration from AlphaLab export
        """
        self.config = config
        self.strategy_name = config.strategy.name
        self.params = config.strategy.parameters

        # State for stateful strategies (mirrors AlphaLab's in_position tracking)
        self._in_position = False
        self._entry_price: float = 0.0
        self._peak_price: float = 0.0  # for greenblatt_weekly trailing stop
        # Bar timestamp the peak was observed on. Signal bars are adjusted
        # history, whose scale changes after a split/dividend - the peak is
        # re-read from the CURRENT history at this timestamp each check so a
        # re-basing can't fake a trailing-stop breach.
        self._peak_bar_ts: Optional[str] = None

        # VWAP strategy position and completed-bar cooldown.
        self._vwap_position: int = 0  # 0=flat, 1=long
        self._vwap_bars_since_signal: int = 10**9  # large = no cooldown at start
        self._vwap_last_bar_ts: Optional[pd.Timestamp] = None

        # ma_crossover re-entry after a protective exit (opt-in via
        # reentry_after_protective_exit). ISO timestamp (ET) of the last
        # stop-loss/take-profit/trailing exit, set by main.py's exit path via
        # mark_protective_exit(); cleared by a bearish cross or once the
        # ledger shows the position re-opened. Persisted in get_state().
        self._protective_exit_ts: Optional[str] = None

        # Shadow position after a protective exit (X1 parity fix). AlphaLab's
        # stateful strategies never learn that a stop-loss/take-profit/trailing
        # overlay closed the position: their own state machine stays "long"
        # until it emits its own exit, and only then can it enter again. The
        # live engine used to be reset to flat on a risk exit, so it re-bought
        # on the next entry bar (trend_adaptive_rsi SPY: 14 live round trips
        # vs 4 in the backtest). While this flag is set the engine keeps the
        # strategy's own position state although the ledger is flat; the
        # strategy's own later SELL is turned into a no-order HOLD and clears it.
        self._shadow_position: bool = False

        # Minimum-hold gate for greenblatt_weekly's opt-in exits. Wired by
        # main.py to BotState.is_min_hold_met(); zero-arg, returns True when
        # the exit is allowed. None = no enforcement (tests, replay).
        # Must be checked INSIDE the signal method, before _in_position flips -
        # a veto after the SELL is emitted would desync engine state.
        self.min_hold_checker: Optional[Callable[[], bool]] = None

        # Keep snapshots of the inputs so caller corrections invalidate the cache.
        self._cached_raw_df: Optional[pd.DataFrame] = None
        self._cached_indicator_settings: Optional[tuple[str, Dict[str, Any]]] = None
        self._cached_df: Optional[pd.DataFrame] = None

        # Dispatch table, derived from indicators.py's strategy registry rather
        # than a second hardcoded name list - adding a new strategy means one
        # @register_strategy_indicators-decorated function in indicators.py
        # plus one `_{name}_signal` method here, with only one place (the
        # indicator registry) declaring which strategies exist.
        self._dispatch: Dict[str, Callable] = {}
        for name in indicators.registered_strategy_names():
            handler = getattr(self, f"_{name}_signal", None)
            if handler is None:
                raise ValueError(
                    f"Strategy '{name}' is registered in indicators.py but has "
                    f"no matching SignalEngine._{name}_signal method"
                )
            self._dispatch[name] = handler

        logger.info(
            f"Signal engine initialized | Strategy: {self.strategy_name} | "
            f"Params: {self.params}"
        )

    def sync_position(
        self, has_position: bool, entry_price: float = 0.0, peak_price: float = 0.0
    ) -> None:
        """Align the engine's long/flat flag with the broker-confirmed
        position ledger during normal operation (not only at restart).

        A BUY the engine emitted may never fill (blocked by risk, sentiment,
        rejection); a position may be closed by a risk exit. Ledger wins.
        Deterministic-replay strategies don't read these fields, so this is
        a no-op for their decisions."""
        try:
            ep = (
                float(entry_price)
                if isinstance(entry_price, (int, float, str))
                and not isinstance(entry_price, bool)
                else 0.0
            )
        except (ValueError, TypeError):
            ep = 0.0
        try:
            pp = (
                float(peak_price)
                if isinstance(peak_price, (int, float, str))
                and not isinstance(peak_price, bool)
                else 0.0
            )
        except (ValueError, TypeError):
            pp = 0.0

        if not has_position and self._shadow_position:
            # Flat ledger is expected while shadowing the strategy's own
            # position after a protective exit - keep the strategy state.
            return

        if has_position:
            if self._shadow_position:
                self._shadow_position = False  # a real position again
            if self._protective_exit_ts is not None:
                self._protective_exit_ts = None  # re-entered: window closed
            if not self._in_position:
                self._in_position = True
                self._entry_price = ep
                self._peak_price = max(pp, self._entry_price)
                if self.strategy_name == "vwap_reversion":
                    self._vwap_position = 1
                logger.info(
                    f"Engine position synced to ledger: LONG (entry ${self._entry_price:.2f})"
                )
            else:
                if ep > 0.0:
                    self._entry_price = ep
                if pp > self._peak_price:
                    self._peak_price = pp
                if self.strategy_name == "vwap_reversion" and self._vwap_position == 0:
                    self._vwap_position = 1
        else:
            if (
                self._in_position
                or self._entry_price != 0.0
                or self._peak_price != 0.0
                or self._peak_bar_ts is not None
            ):
                self._in_position = False
                self._entry_price = 0.0
                self._peak_price = 0.0
                self._peak_bar_ts = None
                if self.strategy_name == "vwap_reversion" and self._vwap_position == 1:
                    self._vwap_position = 0
                logger.info("Engine position synced to ledger: FLAT")

    def get_state(self) -> Dict[str, Any]:
        """Snapshot the stateful-strategy fields for persistence.

        Without persistence, a Railway restart mid-position makes stateful
        strategies (bollinger_rsi_combo, trend_adaptive_rsi, greenblatt_weekly)
        think they're flat: they can double-buy and never emit their exit,
        and the greenblatt trailing-stop peak resets to the post-restart price.
        """
        state = {
            "strategy": f"{self.strategy_name}/{self.config.timeframe}",
            "in_position": self._in_position,
            "entry_price": self._entry_price,
            "peak_price": self._peak_price,
            "peak_bar_ts": self._peak_bar_ts,
            "vwap_position": self._vwap_position,
            "vwap_bars_since_signal": self._vwap_bars_since_signal,
            "protective_exit_ts": self._protective_exit_ts,
            "shadow_position": self._shadow_position,
        }
        if self.strategy_name == "vwap_reversion":
            state["vwap_last_bar_ts"] = (
                self._vwap_last_bar_ts.isoformat()
                if self._vwap_last_bar_ts is not None
                else None
            )
        return state

    def on_protective_exit(self, when: Any, confirmed_flat: bool = True) -> bool:
        """Update the engine after a stop-loss/take-profit/trailing exit.

        Stateful strategies (SHADOW_STRATEGIES) keep their own position state,
        as AlphaLab's strategy does, until they emit their own exit; returns
        True when that shadow is engaged. Other strategies are reset to flat
        once the close is confirmed (confirmed_flat), as before. Always opens
        the opt-in ma_crossover re-entry window."""
        self.mark_protective_exit(when)
        if self.strategy_name in SHADOW_STRATEGIES and self._in_position:
            if not self._shadow_position:
                logger.info(
                    f"Protective exit: {self.strategy_name} keeps its own position "
                    "state until it signals its own exit (no re-entry before then, "
                    "same as the AlphaLab backtest)"
                )
            self._shadow_position = True
            return True
        if confirmed_flat:
            self._shadow_position = False
            self._in_position = False
            self._entry_price = 0.0
            self._peak_price = 0.0
            self._peak_bar_ts = None
            if self.strategy_name == "vwap_reversion" and self._vwap_position == 1:
                self._vwap_position = 0
        return False

    def mark_protective_exit(self, when: Any) -> None:
        """Record that a stop-loss/take-profit/trailing exit just closed the
        position (main.py's exit path). Only ma_crossover with
        reentry_after_protective_exit=True reads it."""
        ts = pd.Timestamp(when)
        if ts.tzinfo is None:
            ts = ts.tz_localize(ET)
        self._protective_exit_ts = ts.tz_convert(ET).isoformat()

    def _bars_since_protective_exit(self, df: pd.DataFrame) -> Optional[int]:
        """Completed bars in df that start strictly after the protective exit.
        Daily bars are labelled at the session date's midnight ET, so the exit
        day's own bar never counts (same as AlphaLab: exit decided on bar t,
        re-entry allowed at bar i once i - t > wait)."""
        if self._protective_exit_ts is None:
            return None
        exit_ts = pd.Timestamp(self._protective_exit_ts)
        idx = pd.DatetimeIndex(df.index)
        if idx.tz is None:
            exit_ts = exit_ts.tz_convert(ET).tz_localize(None)
        else:
            exit_ts = exit_ts.tz_convert(idx.tz)
        return int((idx > exit_ts).sum())

    def copy_with_state(self, state: Optional[Dict[str, Any]]) -> "SignalEngine":
        """A separate engine with the same setup and the given state, for when
        a timed-out call may still be running on this one."""
        engine = SignalEngine(self.config)
        engine.min_hold_checker = self.min_hold_checker
        engine.restore_state(state)
        return engine

    def restore_state(self, state: Optional[Dict[str, Any]]) -> None:
        """Restore fields captured by get_state(). None/missing keys keep defaults."""
        if not state:
            return
        self._in_position = bool(state.get("in_position", False))
        self._entry_price = float(state.get("entry_price", 0.0) or 0.0)
        self._peak_price = float(state.get("peak_price", 0.0) or 0.0)
        self._peak_bar_ts = state.get("peak_bar_ts")
        self._vwap_position = int(state.get("vwap_position", 0) or 0)
        cooldown_count = state.get("vwap_bars_since_signal")
        self._vwap_bars_since_signal = (
            10**9 if cooldown_count is None else int(cooldown_count)
        )
        if self.strategy_name == "vwap_reversion":
            self._vwap_last_bar_ts = pd.to_datetime(
                state.get("vwap_last_bar_ts"), utc=True
            )
        self._protective_exit_ts = state.get("protective_exit_ts")
        self._shadow_position = bool(state.get("shadow_position", False))
        if self.strategy_name == "vwap_reversion" and self._vwap_position == -1:
            # A legacy short was never held. Its position and signal cooldown
            # are both phantom, even when the snapshot says in_position.
            self._vwap_position = 0
            self._vwap_bars_since_signal = 10**9
            self._in_position = False
            self._shadow_position = False
            self._entry_price = 0.0
            self._peak_price = 0.0
            self._peak_bar_ts = None
        if self._in_position:
            logger.info(
                f"Signal engine state restored | {self.strategy_name}: in position "
                f"(entry ${self._entry_price:.2f}, peak ${self._peak_price:.2f})"
            )

    def generate_signal(
        self, df: pd.DataFrame, *, history_start_known: bool = True
    ) -> Dict[str, Any]:
        """
        Generate signal for the LAST row of the DataFrame.

        Args:
            df: DataFrame with OHLCV columns (open, high, low, close, volume)
                Must have at least enough rows for indicator warmup
            history_start_known: Whether MA crossover cooldown is clear at the
                start of this history. Pass False for a rolling live window.

        Returns:
            Dictionary with:
            - signal: "BUY" | "SELL" | "HOLD"
            - confidence: float 0.0-1.0
            - reason: str (human-readable explanation)
            - indicators: dict (indicator values at last row)
            - warmup_complete: bool (False if the available history is insufficient)
            - generation_time_ms: int (time taken in milliseconds)

        Note:
            warmup_complete=False means not enough historical data yet.
            This is critical after Railway restarts mid-day.
        """
        start_time = time.time()

        # Validate input
        if df.empty or len(df) < 2:
            logger.warning(
                "Insufficient data for signal generation (need at least 2 rows)"
            )
            return self._no_signal(
                "Insufficient data",
                start_time,
                warmup_complete=self.strategy_name != "ma_crossover",
            )

        # Ensure required columns exist
        required_cols = ["open", "high", "low", "close", "volume"]
        missing_cols = [col for col in required_cols if col not in df.columns]
        if missing_cols:
            logger.error(f"Missing required columns: {missing_cols}")
            return self._no_signal(f"Missing columns: {missing_cols}", start_time)

        settings = (self.strategy_name, self.params)
        if (
            self._cached_df is not None
            and settings == self._cached_indicator_settings
            and df.equals(self._cached_raw_df)
        ):
            df = self._cached_df
        else:
            try:
                raw_snapshot = df.copy()
                settings_snapshot = deepcopy(settings)
                df = indicators.add_all_for_strategy(raw_snapshot, *settings_snapshot)
            except Exception as e:
                logger.error(f"Failed to add indicators: {e}", exc_info=True)
                return self._no_signal(
                    f"Indicator calculation failed: {e}", start_time, failed=True
                )
            self._cached_raw_df = raw_snapshot
            self._cached_indicator_settings = settings_snapshot
            self._cached_df = df

        # Route to strategy-specific logic. The strategy ALWAYS runs first,
        # so its exits are never pre-empted by a live-only entry filter.
        position_snapshot = self.get_state()
        try:
            handler = self._dispatch.get(self.strategy_name)
            if handler is None:
                logger.error(f"Unknown strategy: {self.strategy_name}")
                return self._no_signal(
                    f"Unknown strategy: {self.strategy_name}", start_time
                )
            if self.strategy_name == "ma_crossover":
                result = handler(df, history_start_known=history_start_known)
            else:
                result = handler(df)

        except Exception as e:
            logger.error(f"Signal generation failed: {e}", exc_info=True)
            return self._no_signal(
                f"Signal generation error: {e}", start_time, failed=True
            )

        # Shadow position (see __init__): the strategy's own exit after a
        # protective exit closes the shadow; there is nothing left to sell.
        if self._shadow_position and not self._in_position:
            self._shadow_position = False
            if result.get("signal") == "SELL":
                result = {
                    **result,
                    "signal": "HOLD",
                    "confidence": 0.0,
                    "reason": (
                        "Strategy exit while already flat (a protective exit "
                        "closed the position earlier) - no order; entries "
                        f"allowed again. Strategy reason: {result.get('reason', '')}"
                    ),
                    "shadow_exit": True,
                    "strategy_reason": result.get("reason", ""),
                }
                logger.info(result["reason"])

        # Bear market filter (AlphaLive-only ENTRY filter, default on): a BUY
        # while price is below a declining trend SMA is converted to HOLD.
        # It never touches SELL/HOLD. Previously this check ran BEFORE the
        # strategy whenever the engine believed it was flat - and the four
        # strategies that never track _in_position always looked flat, so
        # their exit signals were replaced by "BUY blocked" HOLDs during
        # downtrends (2026-10 audit: rsi_mean_reversion held through -37%).
        if result.get("signal") == "BUY" and self._is_bear_market(df):
            # Undo only the position fields the strategy set for this BUY;
            # its own signal bookkeeping (e.g. cooldown counters) keeps the
            # fact that the strategy DID signal - the trade was filtered.
            self._in_position = bool(position_snapshot.get("in_position", False))
            self._entry_price = float(position_snapshot.get("entry_price", 0.0) or 0.0)
            self._peak_price = float(position_snapshot.get("peak_price", 0.0) or 0.0)
            self._vwap_position = int(position_snapshot.get("vwap_position", 0) or 0)
            trend_col = (
                f"sma_{self.params.get('slow_sma', 50)}"
                if self.strategy_name == "greenblatt_weekly"
                else "sma_200"
            )
            result = {
                "signal": "HOLD",
                "confidence": 0.0,
                "reason": (
                    f"Bear market filter: strategy BUY suppressed - price "
                    f"{df['close'].iloc[-1]:.2f} below declining {trend_col.upper()} "
                    f"(strategy reason: {result.get('reason', '')})"
                ),
                "indicators": result.get("indicators", {}),
                "warmup_complete": True,
                "filtered_signal": "BUY",
            }
            logger.debug(f"Bear market filter triggered: {result['reason']}")

        # Add generation time
        elapsed = time.time() - start_time
        result["generation_time_ms"] = int(elapsed * 1000)

        # Performance warning
        if elapsed > 5.0:
            logger.warning(
                f"Signal generation SLOW: {self.strategy_name} took {elapsed:.2f}s "
                f"(budget: 5s). Optimize indicators or reduce lookback."
            )
        else:
            logger.debug(f"Signal generation time: {elapsed:.3f}s")

        # Log signal
        if result["signal"] != "HOLD":
            logger.info(
                f"SIGNAL: {result['signal']} | Confidence: {result['confidence']:.2%} | "
                f"Reason: {result['reason']}"
            )
        else:
            logger.debug(f"No signal: {result['reason']}")

        return result

    # =========================================================================
    # Strategy Implementations (must match AlphaLab exactly)
    # =========================================================================

    @staticmethod
    def _latest_ma_cooldown_signal(
        raw_signal: pd.Series, cooldown: int, *, history_start_known: bool
    ) -> Optional[int]:
        """Replay possible cooldowns, returning None when the last BUY is uncertain."""
        latest = int(raw_signal.iloc[-1])
        if latest != 1 or cooldown <= 0:
            return latest

        # Each value counts how many upcoming bars still suppress a BUY.
        # Every SELL resets cooldown. An eligible BUY resets it only when clear.
        remaining = {0} if history_start_known else set(range(cooldown + 1))
        for raw in raw_signal.to_numpy()[:-1]:
            if raw == -1:
                remaining = {cooldown}
            elif raw == 1:
                remaining = {cooldown if bars == 0 else bars - 1 for bars in remaining}
            else:
                remaining = {max(bars - 1, 0) for bars in remaining}

        if 0 not in remaining:
            return 0
        return 1 if len(remaining) == 1 else None

    def _ma_crossover_signal(
        self, df: pd.DataFrame, *, history_start_known: bool = True
    ) -> Dict[str, Any]:
        """
        Moving Average Crossover Strategy.

        BUY: Fast SMA crosses above Slow SMA
        SELL: Fast SMA crosses below Slow SMA
        Confidence: Based on distance between SMAs as % of price

        AlphaLab Parity: Must detect crossover at exact same bar, under the
        same volume_confirmation / min_separation_pct / cooldown_days filters
        AlphaLab's MovingAverageCrossover.generate_signals() applies (fixed
        2026-08-15 - these were previously accepted by the schema but never
        actually applied here, a real parity gap found by fresh runtime
        validation, see FINAL_ENGINEERING_AUDIT.md / END_TO_END_VALIDATION.md).
        """
        fast_period = self.params.get("fast_period", 10)
        slow_period = self.params.get("slow_period", 20)
        volume_confirmation = self.params.get("volume_confirmation", False)
        volume_avg_period = self.params.get("volume_avg_period", 20)
        min_separation_pct = self.params.get("min_separation_pct", 0.0)
        cooldown_days = self.params.get("cooldown_days", _MA_CROSSOVER_DEFAULT_COOLDOWN)

        fast_col = f"sma_{fast_period}"
        slow_col = f"sma_{slow_period}"

        fast = df[fast_col]
        slow = df[slow_col]
        if fast.tail(2).isna().any() or slow.tail(2).isna().any():
            min_bars = ma_crossover_history_bars(self.params)
            return self._no_signal(
                f"Warmup incomplete (need {min_bars} bars with both SMAs ready "
                "on the last two)",
                time.time(),
                warmup_complete=False,
            )

        current_price = df["close"].iloc[-1]

        prev_fast = fast.shift(1)
        prev_slow = slow.shift(1)

        # Raw crossover detection over the FULL window - identical formula to
        # AlphaLab's MovingAverageCrossover.generate_signals().
        cross_up = (prev_fast <= prev_slow) & (fast > slow)
        cross_down = (prev_fast >= prev_slow) & (fast < slow)

        # Min separation filter: MAs must have been >= min_separation_pct
        # apart *before* the cross (whipsaw guard).
        prev_sep = ((prev_fast - prev_slow).abs() / prev_slow * 100).fillna(0)
        sep_ok = prev_sep >= min_separation_pct

        # Volume confirmation
        vol_ok = pd.Series(True, index=df.index)
        volume_ma_col = f"volume_ma_{volume_avg_period}"
        if volume_confirmation and volume_ma_col in df.columns:
            vol_ok = df["volume"] > df[volume_ma_col]

        buy_mask = cross_up & sep_ok & vol_ok
        # Separation and volume filters screen ENTRIES only - applied to the
        # death cross they dropped exits on quiet days and trapped positions
        # (AAPL held through the 2022 bear market). Mirrors AlphaLab.
        sell_mask = cross_down

        raw_signal = pd.Series(0, index=df.index)
        raw_signal[buy_mask] = 1
        raw_signal[sell_mask] = -1

        if not history_start_known and cooldown_days > 0 and buy_mask.iloc[-1]:
            # Start at the last contiguous run of comparable bars. Leading
            # SMA warmup rows (or gaps) cannot clear an unknown cooldown.
            comparable = (
                fast.notna() & slow.notna() & prev_fast.notna() & prev_slow.notna()
            )
            if volume_confirmation and volume_ma_col in df.columns:
                # A possible earlier BUY with no volume average is uncertain.
                comparable &= ~(cross_up & sep_ok & df[volume_ma_col].isna())
            gaps = np.flatnonzero(~comparable.to_numpy())
            if gaps.size:
                raw_signal = raw_signal.iloc[gaps[-1] + 1 :]

        last_signal = self._latest_ma_cooldown_signal(
            raw_signal, cooldown_days, history_start_known=history_start_known
        )
        if last_signal is None:
            return {
                **self._no_signal(
                    "MA crossover cooldown is ambiguous with the available history",
                    time.time(),
                    warmup_complete=False,
                ),
                "cooldown_ambiguous": True,
            }

        fast_curr = fast.iloc[-1]
        slow_curr = slow.iloc[-1]
        indicators = {fast_col: fast_curr, slow_col: slow_curr, "price": current_price}

        if last_signal == 1:
            spread_pct = ((fast_curr - slow_curr) / current_price) * 100
            confidence = min(1.0, spread_pct / 2.0)  # 2% spread = 100% confidence

            return {
                "signal": "BUY",
                "confidence": confidence,
                "reason": (
                    f"Bullish MA crossover: Fast SMA({fast_period})={fast_curr:.2f} "
                    f"crossed above Slow SMA({slow_period})={slow_curr:.2f}"
                ),
                "indicators": indicators,
                "warmup_complete": True,
            }

        elif last_signal == -1:
            self._protective_exit_ts = None  # trend over: re-entry window closed
            spread_pct = ((slow_curr - fast_curr) / current_price) * 100
            confidence = min(1.0, spread_pct / 2.0)

            return {
                "signal": "SELL",
                "confidence": confidence,
                "reason": (
                    f"Bearish MA crossover: Fast SMA({fast_period})={fast_curr:.2f} "
                    f"crossed below Slow SMA({slow_period})={slow_curr:.2f}"
                ),
                "indicators": indicators,
                "warmup_complete": True,
            }

        else:
            # Opt-in re-entry after a protective exit (mirrors AlphaLab's
            # BacktestEngine rule): flat, trend still up, and more than
            # reentry_wait_bars completed bars since the exit bar.
            if (
                self.params.get("reentry_after_protective_exit", False)
                and self._protective_exit_ts is not None
                and not self._in_position
                and fast_curr > slow_curr
            ):
                wait = int(self.params.get("reentry_wait_bars", 1))
                bars_after = self._bars_since_protective_exit(df) or 0
                if bars_after > wait:
                    spread_pct = ((fast_curr - slow_curr) / current_price) * 100
                    return {
                        "signal": "BUY",
                        "confidence": min(1.0, spread_pct / 2.0),
                        "reason": (
                            f"Re-entry after protective exit: Fast SMA({fast_period})="
                            f"{fast_curr:.2f} still above Slow SMA({slow_period})="
                            f"{slow_curr:.2f} ({bars_after} bars since exit)"
                        ),
                        "indicators": indicators,
                        "warmup_complete": True,
                    }

            # No crossover, or suppressed by min_separation_pct/volume/cooldown
            return {
                "signal": "HOLD",
                "confidence": 0.0,
                "reason": f"No crossover (Fast={fast_curr:.2f}, Slow={slow_curr:.2f})",
                "indicators": indicators,
                "warmup_complete": True,
            }

    def _rsi_mean_reversion_signal(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        RSI Mean Reversion Strategy - full state machine, ported from
        AlphaLab's RSIMeanReversion.generate_signals() (Prompt 2.5
        remediation, 2026-08-15 - see FINAL_ENGINEERING_AUDIT.md /
        END_TO_END_VALIDATION.md).

        Previously this method was a stateless single-bar RSI threshold
        check: it re-fired BUY every bar RSI stayed below oversold, with no
        position tracking, cooldown, stop-loss, max-holding-period, or
        BB/ADX confirmation at all - a real, previously-hidden parity gap
        (masked by the RSI-value divergence fixed alongside this). AlphaLab
        enters once, then only exits on RSI-overbought / stop-loss /
        max-holding-period, ignoring further oversold dips while already in
        a position.

        Reconstructed DETERMINISTICALLY from the full bar history supplied
        each call - no persistent engine state required (same pattern as
        ma_crossover's cooldown fix): re-runs AlphaLab's exact loop over the
        whole window and returns only the last bar's outcome. Correctness
        depends on the caller supplying enough leading history to contain
        the true entry point of any currently-open position - true for this
        parity harness (full history from bar 0) and true in production
        (200-250 bar fetches vs. max_holding_days typically well under 100).

        AlphaLab Parity: RSI calculation, thresholds, and now entry/exit
        state machine semantics must match exactly.
        """
        period = self.params.get("period", 14)
        oversold = self.params.get("oversold", 30)
        overbought = self.params.get("overbought", 70)
        use_bb_confirmation = self.params.get("use_bb_confirmation", False)
        use_adx_filter = self.params.get("use_adx_filter", False)
        adx_threshold = self.params.get("adx_threshold", 25)
        stop_loss_atr_mult = self.params.get("stop_loss_atr_mult", 2.0)
        max_holding_days = self.params.get("max_holding_days", 40)
        cooldown_days = self.params.get("cooldown_days", 3)

        rsi_col = f"rsi_{period}"

        # Check warmup
        if pd.isna(df[rsi_col].iloc[-1]):
            return self._no_signal(
                f"Warmup incomplete (need {period + 1} bars)",
                time.time(),
                warmup_complete=False,
            )

        rsi = df[rsi_col]
        close = df["close"]
        atr = (
            df["atr_14"]
            if "atr_14" in df.columns
            else pd.Series(np.nan, index=df.index)
        )

        in_position = False
        entry_price = 0.0
        entry_bar = 0
        stop_loss = 0.0
        last_signal_bar = -cooldown_days - 1
        last_action = None  # (signal, reason, confidence) for the final bar only

        for i in range(len(df)):
            if pd.isna(rsi.iloc[i]):
                continue

            action = None

            if in_position:
                exit_reason = None
                current_close = close.iloc[i]

                overbought_now = rsi.iloc[i] > overbought
                if overbought_now:
                    bb_sell = True
                    if use_bb_confirmation and "bb_upper" in df.columns:
                        bb_sell = current_close >= df["bb_upper"].iloc[i]
                    if bb_sell:
                        exit_reason = "RSI overbought"
                        if use_bb_confirmation:
                            exit_reason += " + BB upper touch"

                if exit_reason is None and current_close <= stop_loss:
                    loss_pct = (current_close / entry_price - 1) * 100
                    exit_reason = f"Stop-loss hit ({loss_pct:.1f}%)"

                if exit_reason is None and (i - entry_bar) >= max_holding_days:
                    pnl = (current_close / entry_price - 1) * 100
                    exit_reason = f"Max hold {max_holding_days}d ({pnl:+.1f}%)"

                if exit_reason is not None:
                    conf = (rsi.iloc[i] - overbought) / (100 - overbought)
                    action = ("SELL", exit_reason, max(0.3, min(1.0, conf)))
                    in_position = False
                    last_signal_bar = i

            else:
                if i - last_signal_bar <= cooldown_days:
                    continue

                oversold_now = rsi.iloc[i] < oversold
                if not oversold_now:
                    continue

                if use_bb_confirmation and "bb_lower" in df.columns:
                    if close.iloc[i] > df["bb_lower"].iloc[i]:
                        continue

                if use_adx_filter and "adx_14" in df.columns:
                    adx_val = df["adx_14"].iloc[i]
                    if pd.isna(adx_val):
                        continue
                    if adx_val > adx_threshold:
                        continue

                buy_conf = (oversold - rsi.iloc[i]) / oversold
                reason = "RSI oversold"
                if use_bb_confirmation:
                    reason += " + BB lower touch"
                action = ("BUY", reason, min(1.0, buy_conf))

                in_position = True
                entry_price = close.iloc[i]
                entry_bar = i
                atr_val = (
                    atr.iloc[i] if not pd.isna(atr.iloc[i]) else entry_price * 0.02
                )
                stop_loss = entry_price - stop_loss_atr_mult * atr_val
                last_signal_bar = i

            if i == len(df) - 1:
                last_action = action

        rsi_curr = rsi.iloc[-1]
        current_price = close.iloc[-1]
        indicators = {
            rsi_col: rsi_curr,
            "oversold": oversold,
            "overbought": overbought,
            "price": current_price,
        }

        if last_action is None:
            return {
                "signal": "HOLD",
                "confidence": 0.0,
                "reason": f"RSI neutral: {rsi_curr:.2f} (range: {oversold}-{overbought})",
                "indicators": indicators,
                "warmup_complete": True,
            }

        signal, reason, confidence = last_action
        return {
            "signal": signal,
            "confidence": confidence,
            "reason": reason,
            "indicators": indicators,
            "warmup_complete": True,
        }

    def _momentum_breakout_signal(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Momentum Breakout - full AlphaLab state machine (2026-10 port).

        Entry (flat, outside cooldown): close > previous bar's N-day high,
        volume > volume average x surge_pct, RSI(14, EWM) > rsi_min.
        Exit (long): close <= hard stop (entry - stop_loss_atr_mult x ATR),
        close <= trailing stop (peak - trailing_stop_atr_mult x ATR, ratcheted
        on new peaks), or close < previous bar's N-day low.

        Reconstructed deterministically by replaying AlphaLab's loop over the
        supplied window and returning the last bar's outcome (same pattern
        as rsi_mean_reversion). Previously AlphaLive had a stateless
        breakout check with no RSI filter, no exits, no cooldown, and
        ignored rsi_min / stop_loss_atr_mult / trailing_stop_atr_mult /
        cooldown_days from the export (25-50% decision agreement in the
        2026-10 audit).
        """
        p = self.params
        lookback = p.get("lookback", 20)
        surge = p.get("surge_pct", 1.5)
        vmp = p.get("volume_ma_period", 20)
        atr_period = p.get("atr_period", 14)
        rsi_min = p.get("rsi_min", 50)
        sl_mult = p.get("stop_loss_atr_mult", 2.0)
        ts_mult = p.get("trailing_stop_atr_mult", 3.0)
        cooldown = p.get("cooldown_days", 3)

        n = len(df)
        if n <= lookback:
            return self._no_signal(
                f"Warmup incomplete (need > {lookback} bars)",
                time.time(),
                warmup_complete=False,
            )
        close = df["close"].to_numpy()
        volume = df["volume"].to_numpy()
        atr_col = (
            f"atr_ewm_{atr_period}"
            if f"atr_ewm_{atr_period}" in df.columns
            else "atr_ewm_14"
        )
        atr = df[atr_col].to_numpy()
        rsi = df["rsi_ewm_14"].to_numpy()
        hi = df["rolling_high"].to_numpy()
        lo = df["rolling_low"].to_numpy()
        vavg = df[f"volume_ma_{vmp}"].to_numpy()

        in_pos = False
        entry = stop = trail = peak = 0.0
        last_sig = -cooldown - 1
        outcome, reason = 0, "No breakout"
        for i in range(lookback, n):
            c = close[i]
            outcome, reason = 0, "No signal"
            if in_pos:
                if c > peak:
                    peak = c
                    a = atr[i] if not np.isnan(atr[i]) else peak * 0.02
                    trail = peak - ts_mult * a
                if c <= stop:
                    outcome, reason = (
                        -1,
                        f"Stop-loss hit ({(c / entry - 1) * 100:.1f}%)",
                    )
                elif c <= trail:
                    outcome, reason = (
                        -1,
                        f"Trailing stop ({(c / entry - 1) * 100:+.1f}%)",
                    )
                elif not np.isnan(lo[i]) and c < lo[i]:
                    outcome, reason = -1, (
                        f"Breakdown below {lookback}-day low ({(c / entry - 1) * 100:+.1f}%)"
                    )
                if outcome == -1:
                    in_pos = False
                    last_sig = i
            else:
                if i - last_sig <= cooldown:
                    continue
                if np.isnan(hi[i]) or c <= hi[i]:
                    continue
                if np.isnan(vavg[i]) or vavg[i] <= 0 or volume[i] <= vavg[i] * surge:
                    continue
                if np.isnan(rsi[i]) or rsi[i] <= rsi_min:
                    continue
                a = atr[i] if not np.isnan(atr[i]) else c * 0.02
                entry, peak = c, c
                stop = entry - sl_mult * a
                trail = entry - ts_mult * a
                in_pos = True
                last_sig = i
                outcome, reason = 1, (
                    f"Breakout above {lookback}-day high with volume surge "
                    f"{volume[i] / vavg[i]:.2f}x and RSI {rsi[i]:.1f}"
                )

        indicators = {
            "price": float(close[-1]),
            "rolling_high": float(hi[-1]),
            "rolling_low": float(lo[-1]),
            "atr_14": float(atr[-1]),
            "rsi_14": float(rsi[-1]),
        }
        signal = {1: "BUY", -1: "SELL"}.get(outcome, "HOLD")
        return {
            "signal": signal,
            "confidence": 0.5 if outcome else 0.0,
            "reason": reason,
            "indicators": indicators,
            "warmup_complete": True,
        }

    def _bollinger_breakout_signal(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Long-only Bollinger breakout - AlphaLab's state machine (2026-10).

        Entry (flat, outside cooldown): `confirmation_bars` consecutive closes
        above the upper band (sample std) and, if volume_filter, volume >=
        20-bar average x volume_threshold. Exit (long): close <= middle x 1.01.
        Replayed deterministically over the supplied window.

        Previously: stateless; the volume threshold was hard-coded at 1.5
        (volume_filter/volume_threshold/cooldown_days from the export were
        ignored); a lower-band breakdown was emitted as SELL whatever the
        position; bands used population std (ddof=0).
        """
        p = self.params
        confirmation = p.get("confirmation_bars", 2)
        volume_filter = p.get("volume_filter", True)
        threshold = p.get("volume_threshold", 1.5)
        cooldown = p.get("cooldown_days", 3)
        vmp = p.get("volume_ma_period", 20)

        close = df["close"]
        upper = df["bb_upper"]
        middle = df["bb_middle"]
        if pd.isna(upper.iloc[-1]):
            return self._no_signal(
                "Warmup incomplete (Bollinger bands)",
                time.time(),
                warmup_complete=False,
            )
        above = (close > upper).astype(int)
        consec = (above.rolling(confirmation).sum() >= confirmation).to_numpy()
        exit_zone = (close <= middle * 1.01).to_numpy()
        vma_col = (
            f"volume_ma_{vmp}" if f"volume_ma_{vmp}" in df.columns else "volume_ma_20"
        )
        if volume_filter:
            vol_ok = (df["volume"] >= df[vma_col] * threshold).to_numpy()
        else:
            vol_ok = np.ones(len(df), dtype=bool)

        in_pos = False
        last_sig = -cooldown - 1
        outcome = 0
        for i in range(len(df)):
            outcome = 0
            if not in_pos:
                if i - last_sig <= cooldown:
                    continue
                if consec[i] and vol_ok[i]:
                    outcome, in_pos, last_sig = 1, True, i
            elif exit_zone[i]:
                outcome, in_pos, last_sig = -1, False, i

        indicators = {
            "price": float(close.iloc[-1]),
            "bb_upper": float(upper.iloc[-1]),
            "bb_middle": float(middle.iloc[-1]),
            "bb_lower": float(df["bb_lower"].iloc[-1]),
        }
        if outcome == 1:
            return {
                "signal": "BUY",
                "confidence": 0.5,
                "reason": f"{confirmation} closes above upper BB",
                "indicators": indicators,
                "warmup_complete": True,
            }
        if outcome == -1:
            return {
                "signal": "SELL",
                "confidence": 0.5,
                "reason": "Price returned to middle band",
                "indicators": indicators,
                "warmup_complete": True,
            }
        return {
            "signal": "HOLD",
            "confidence": 0.0,
            "reason": "No Bollinger breakout entry/exit",
            "indicators": indicators,
            "warmup_complete": True,
        }

    def _vwap_reversion_signal(self, df: pd.DataFrame) -> Dict[str, Any]:
        """Trade long VWAP mean reversion with a completed-bar cooldown.

        Enter below the lower deviation band with oversold RSI. Exit an
        open long when the price returns to VWAP.
        """
        deviation_threshold = self.params.get("deviation_threshold", 2.0)
        rsi_period = self.params.get("rsi_period", 14)
        oversold = self.params.get("oversold", 30)
        cooldown = self.params.get("cooldown_days", 3)

        rsi_col = f"rsi_{rsi_period}"

        # Legacy snapshots have no timestamp, so their first observation counts.
        # History corrections can refresh indicators without advancing the clock.
        latest_bar_ts = pd.to_datetime(df.index[-1], utc=True)
        if pd.notna(latest_bar_ts) and (
            self._vwap_last_bar_ts is None or latest_bar_ts > self._vwap_last_bar_ts
        ):
            self._vwap_last_bar_ts = latest_bar_ts
            if self._vwap_bars_since_signal < 10**9:
                self._vwap_bars_since_signal += 1

        # Check warmup
        vwap = df["vwap"].iloc[-1]
        vwap_std = df["vwap_std"].iloc[-1]
        rsi = df[rsi_col].iloc[-1]

        if pd.isna(vwap) or pd.isna(vwap_std) or pd.isna(rsi):
            return self._no_signal(
                "Warmup incomplete (VWAP/std/RSI not ready)",
                time.time(),
                warmup_complete=False,
            )

        current_price = df["close"].iloc[-1]
        upper_band = vwap + (deviation_threshold * vwap_std)
        lower_band = vwap - (deviation_threshold * vwap_std)
        deviation = (current_price - vwap) / vwap_std if vwap_std > 0 else 0

        indicators = {
            "price": current_price,
            "vwap": vwap,
            "vwap_std": vwap_std,
            "upper_band": upper_band,
            "lower_band": lower_band,
            "deviation": deviation,
            rsi_col: rsi,
            "position": self._vwap_position,
        }

        def _hold(reason: str) -> Dict[str, Any]:
            return {
                "signal": "HOLD",
                "confidence": 0.0,
                "reason": reason,
                "indicators": indicators,
                "warmup_complete": True,
            }

        def _emit(signal: str, confidence: float, reason: str) -> Dict[str, Any]:
            self._vwap_bars_since_signal = 0
            return {
                "signal": signal,
                "confidence": confidence,
                "reason": reason,
                "indicators": indicators,
                "warmup_complete": True,
            }

        # Cooldown - mirrors AlphaLab's `i - last_signal_idx <= cooldown`
        if self._vwap_bars_since_signal <= cooldown:
            return _hold(
                f"Cooldown: {self._vwap_bars_since_signal}/{cooldown} bars since last signal"
            )

        if self._vwap_position == 0:
            if current_price < lower_band and rsi < oversold:
                self._vwap_position = 1
                self._in_position = True
                return _emit(
                    "BUY",
                    min(1.0, (lower_band - current_price) / lower_band * 10),
                    (
                        f"VWAP oversold reversion: Price {current_price:.2f} < "
                        f"VWAP-{deviation_threshold}σ={lower_band:.2f}, "
                        f"RSI={rsi:.2f} < {oversold}"
                    ),
                )
            return _hold(
                f"No entry: deviation {deviation:.2f}σ, RSI {rsi:.1f} "
                f"(need <{oversold} below -{deviation_threshold}σ)"
            )

        if current_price >= vwap:
            self._vwap_position = 0
            self._in_position = False
            return _emit(
                "SELL",
                0.8,
                f"Exit long: price {current_price:.2f} returned to VWAP {vwap:.2f}",
            )
        return _hold(f"Holding long: price {current_price:.2f} below VWAP {vwap:.2f}")

    def _bollinger_rsi_combo_signal(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Bollinger Bands + RSI Combination Strategy.

        BUY: Price <= Lower BB AND RSI < oversold (default 45) - only when not in position
        SELL: Price >= Middle BB OR RSI > overbought (default 55) - only when in position

        Stateful: tracks in_position via self._in_position to match AlphaLab exactly.
        AlphaLab Parity: Matches bollinger_rsi_combo.py implementation.
        """
        bb_period = self.params.get("bb_period", 20)
        rsi_period = self.params.get("rsi_period", 14)
        rsi_oversold = self.params.get("rsi_oversold", 45)
        rsi_overbought = self.params.get("rsi_overbought", 55)
        exit_at_middle = self.params.get("exit_at_middle", True)

        bb_lower = df["bb_lower"].iloc[-1]
        bb_middle = df["bb_middle"].iloc[-1]
        bb_upper = df["bb_upper"].iloc[-1]
        rsi_col = f"rsi_{rsi_period}"
        rsi = df[rsi_col].iloc[-1]

        if pd.isna(bb_lower) or pd.isna(bb_middle) or pd.isna(rsi):
            return self._no_signal(
                f"Warmup incomplete (need {max(bb_period, rsi_period)} bars)",
                time.time(),
                warmup_complete=False,
            )

        current_price = df["close"].iloc[-1]

        indicators = {
            "price": current_price,
            "bb_lower": bb_lower,
            "bb_middle": bb_middle,
            "bb_upper": bb_upper,
            rsi_col: rsi,
        }

        if self._in_position:
            # Look for exit: price reached middle BB or RSI overbought
            exit_reason = None
            if exit_at_middle and current_price >= bb_middle:
                pnl_pct = (
                    (current_price - self._entry_price) / self._entry_price
                ) * 100
                exit_reason = f"BB middle reached (+{pnl_pct:.1f}%)"
            elif rsi > rsi_overbought:
                pnl_pct = (
                    (current_price - self._entry_price) / self._entry_price
                ) * 100
                exit_reason = f"RSI overbought {rsi:.1f} ({pnl_pct:+.1f}%)"

            if exit_reason:
                conf = min(1.0, (rsi - rsi_overbought) / (100 - rsi_overbought) + 0.5)
                self._in_position = False
                return {
                    "signal": "SELL",
                    "confidence": conf,
                    "reason": exit_reason,
                    "indicators": indicators,
                    "warmup_complete": True,
                }
        else:
            # Look for entry: price at/below lower BB AND RSI oversold
            if current_price <= bb_lower and rsi < rsi_oversold:
                bb_penetration = (bb_lower - current_price) / bb_lower * 100
                rsi_distance = (rsi_oversold - rsi) / rsi_oversold
                confidence = min(
                    1.0, max(0.3, (bb_penetration * 10 + rsi_distance) / 2)
                )
                self._in_position = True
                self._entry_price = current_price
                return {
                    "signal": "BUY",
                    "confidence": confidence,
                    "reason": f"BB lower touch + RSI {rsi:.1f}",
                    "indicators": indicators,
                    "warmup_complete": True,
                }

        return {
            "signal": "HOLD",
            "confidence": 0.0,
            "reason": (
                f"No setup: Price {current_price:.2f} in range "
                f"[{bb_lower:.2f}, {bb_middle:.2f}], RSI {rsi:.2f}"
            ),
            "indicators": indicators,
            "warmup_complete": True,
        }

    def _trend_adaptive_rsi_signal(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Trend-Adaptive RSI Strategy.

        Adjusts RSI thresholds based on market regime:
        - Uptrend: Buy at RSI 45, Sell at RSI 65
        - Downtrend: Buy at RSI 35, Sell at RSI 55
        - Range: Buy at RSI 35, Sell at RSI 65

        Stateful: tracks in_position via self._in_position to match AlphaLab exactly.
        AlphaLab Parity: Matches trend_adaptive_rsi.py implementation.
        """
        rsi_period = self.params.get("rsi_period", 14)
        trend_sma = self.params.get("trend_sma", 50)
        trend_lookback = self.params.get("trend_lookback", 5)

        uptrend_buy = self.params.get("uptrend_buy", 45)
        uptrend_sell = self.params.get("uptrend_sell", 65)
        downtrend_buy = self.params.get("downtrend_buy", 35)
        downtrend_sell = self.params.get("downtrend_sell", 55)
        range_buy = self.params.get("range_buy", 35)
        range_sell = self.params.get("range_sell", 65)

        if len(df) < trend_lookback + 1:
            return self._no_signal(
                f"Need {trend_lookback + 1} bars for trend detection",
                time.time(),
                warmup_complete=False,
            )

        sma_col = f"sma_{trend_sma}"
        rsi_col = f"rsi_{rsi_period}"

        if sma_col not in df.columns or rsi_col not in df.columns:
            return self._no_signal(
                f"Missing required indicators: {sma_col}, {rsi_col}",
                time.time(),
                warmup_complete=False,
            )

        current_price = df["close"].iloc[-1]
        sma_curr = df[sma_col].iloc[-1]
        rsi_curr = df[rsi_col].iloc[-1]

        if pd.isna(sma_curr) or pd.isna(rsi_curr):
            return self._no_signal(
                f"Warmup incomplete (need {max(trend_sma, rsi_period)} bars)",
                time.time(),
                warmup_complete=False,
            )

        # Detect market regime
        above_sma = current_price > sma_curr
        sma_prev = df[sma_col].iloc[-trend_lookback - 1]
        sma_slope = (sma_curr - sma_prev) / sma_prev if sma_prev > 0 else 0

        if above_sma and sma_slope > 0.005:
            regime = "uptrend"
            buy_threshold = uptrend_buy
            sell_threshold = uptrend_sell
        elif not above_sma and sma_slope < -0.005:
            regime = "downtrend"
            buy_threshold = downtrend_buy
            sell_threshold = downtrend_sell
        else:
            regime = "range"
            buy_threshold = range_buy
            sell_threshold = range_sell

        indicators = {
            "price": current_price,
            sma_col: sma_curr,
            rsi_col: rsi_curr,
            "regime": regime,
            "buy_threshold": buy_threshold,
            "sell_threshold": sell_threshold,
        }

        if self._in_position:
            # Exit when RSI crosses above sell threshold
            if rsi_curr > sell_threshold:
                distance = rsi_curr - sell_threshold
                confidence = min(1.0, distance / (100 - sell_threshold))
                self._in_position = False
                return {
                    "signal": "SELL",
                    "confidence": confidence,
                    "reason": f"Sell {regime}: RSI {rsi_curr:.2f} > {sell_threshold}",
                    "indicators": indicators,
                    "warmup_complete": True,
                }
        else:
            # Enter when RSI drops below buy threshold
            if rsi_curr < buy_threshold:
                distance = buy_threshold - rsi_curr
                confidence = min(1.0, distance / buy_threshold)
                self._in_position = True
                return {
                    "signal": "BUY",
                    "confidence": confidence,
                    "reason": f"Buy {regime}: RSI {rsi_curr:.2f} < {buy_threshold}",
                    "indicators": indicators,
                    "warmup_complete": True,
                }

        return {
            "signal": "HOLD",
            "confidence": 0.0,
            "reason": (
                f"No signal ({regime}): RSI {rsi_curr:.2f} in neutral zone "
                f"[{buy_threshold}, {sell_threshold}]"
            ),
            "indicators": indicators,
            "warmup_complete": True,
        }

    # =========================================================================
    # Helper Methods
    # =========================================================================

    def _greenblatt_weekly_signal(self, df: pd.DataFrame) -> Dict[str, Any]:
        """Greenblatt Weekly strategy on the last weekly bar.

        Entry: Weekly RSI < rsi_oversold OR 10w/50w golden cross.
        Exit:  Trailing stop (20% below peak) always fires - bypasses min hold.
               RSI/SMA exits only if exit_rsi_overbought/exit_sma_cross=True,
               and only once self.min_hold_checker() returns True (wired by
               main.py to BotState.is_min_hold_met(); entry timestamps are
               recorded on every real BUY fill). Suppressed exits return HOLD
               without flipping _in_position.
        """
        p = self.params
        fast_sma = p.get("fast_sma", 10)
        slow_sma = p.get("slow_sma", 50)
        rsi_oversold = p.get("rsi_oversold", 35)
        rsi_overbought = p.get("rsi_overbought", 65)
        trailing_stop_fraction = p.get("trailing_stop_fraction", 0.20)
        exit_rsi = p.get("exit_rsi_overbought", False)
        exit_sma = p.get("exit_sma_cross", False)

        fast_col = f"sma_{fast_sma}"
        slow_col = f"sma_{slow_sma}"
        rsi_col = f"rsi_{p.get('rsi_period', 14)}"

        if len(df) < 2:
            return self._no_signal("Insufficient weekly bars", 0, warmup_complete=False)

        for col in [fast_col, slow_col, rsi_col]:
            if col not in df.columns or pd.isna(df[col].iloc[-1]):
                return self._no_signal(
                    f"Warmup incomplete: {col} not ready", 0, warmup_complete=False
                )

        cur = df.iloc[-1]
        prev = df.iloc[-2]

        price_now = cur["close"]
        rsi_now = cur[rsi_col]
        fast_now = cur[fast_col]
        slow_now = cur[slow_col]
        fast_prev = prev[fast_col]
        slow_prev = prev[slow_col]

        indicators_out = {
            "price": price_now,
            f"sma_{fast_sma}": fast_now,
            f"sma_{slow_sma}": slow_now,
            "rsi": rsi_now,
        }

        # Re-anchor the peak to the current adjustment basis (see
        # _peak_bar_ts), then update it with this bar.
        if self._in_position and self._peak_bar_ts is not None:
            try:
                ts = pd.Timestamp(self._peak_bar_ts)
                if df.index.tz is not None and ts.tz is None:
                    ts = ts.tz_localize(df.index.tz)
                since = df.loc[df.index >= ts, "close"]
                if len(since):
                    self._peak_price = float(since.max())
                    self._peak_bar_ts = str(since.idxmax())
            except Exception as e:  # never let bookkeeping break exits
                logger.debug(f"Peak re-anchor skipped: {e}")
        if self._in_position and price_now > self._peak_price:
            self._peak_price = price_now
            self._peak_bar_ts = str(df.index[-1])

        # --- EXIT logic ---
        if self._in_position:
            trailing_stop_level = self._peak_price * (1 - trailing_stop_fraction)
            if price_now <= trailing_stop_level:
                self._in_position = False
                self._entry_price = 0.0
                peak, self._peak_price = self._peak_price, 0.0
                return {
                    "signal": "SELL",
                    "confidence": 0.95,
                    "reason": (
                        f"Trailing stop: {price_now:.2f} ≤ {trailing_stop_level:.2f} "
                        f"({trailing_stop_fraction:.0%} below peak {peak:.2f})"
                    ),
                    "indicators": indicators_out,
                    "warmup_complete": True,
                }

            sma_cross_down = (fast_now < slow_now) and (fast_prev >= slow_prev)
            rsi_ob = rsi_now > rsi_overbought

            # Optional exits - gated on minimum hold (trailing stop above is
            # NOT gated: it bypasses min hold by design). Checked BEFORE the
            # state flip so a suppressed exit leaves the engine in-position.
            if (exit_rsi and rsi_ob) or (exit_sma and sma_cross_down):
                if self.min_hold_checker is not None and not self.min_hold_checker():
                    return {
                        "signal": "HOLD",
                        "confidence": 0.0,
                        "reason": (
                            "Optional exit condition met but minimum hold "
                            "not elapsed - exit suppressed"
                        ),
                        "indicators": indicators_out,
                        "warmup_complete": True,
                    }
                reason = (
                    f"RSI overbought ({rsi_now:.1f} > {rsi_overbought})"
                    if (exit_rsi and rsi_ob)
                    else f"SMA death-cross: SMA{fast_sma}={fast_now:.2f} < SMA{slow_sma}={slow_now:.2f}"
                )
                self._in_position = False
                self._entry_price = 0.0
                self._peak_price = 0.0
                return {
                    "signal": "SELL",
                    "confidence": 0.75,
                    "reason": reason,
                    "indicators": indicators_out,
                    "warmup_complete": True,
                }

        # --- ENTRY logic ---
        sma_cross_up = (fast_now > slow_now) and (fast_prev <= slow_prev)
        rsi_os = rsi_now < rsi_oversold

        if not self._in_position and (rsi_os or sma_cross_up):
            reasons, confidence = [], 0.0
            if rsi_os:
                reasons.append(f"Weekly RSI oversold ({rsi_now:.1f} < {rsi_oversold})")
                confidence = max(confidence, 0.75)
            if sma_cross_up:
                reasons.append(
                    f"Weekly golden cross: SMA{fast_sma}={fast_now:.2f} > SMA{slow_sma}={slow_now:.2f}"
                )
                confidence = max(confidence, 0.80)
            if rsi_os and sma_cross_up:
                confidence = 0.90

            self._in_position = True
            self._entry_price = price_now
            self._peak_price = price_now
            self._peak_bar_ts = str(df.index[-1])
            return {
                "signal": "BUY",
                "confidence": confidence,
                "reason": " + ".join(reasons),
                "indicators": indicators_out,
                "warmup_complete": True,
            }

        return {
            "signal": "HOLD",
            "confidence": 0.0,
            "reason": (
                f"Holding: RSI={rsi_now:.1f}, peak={self._peak_price:.2f}, "
                f"stop={self._peak_price*(1-trailing_stop_fraction):.2f}"
                if self._in_position
                else f"No entry: RSI={rsi_now:.1f}, SMA{fast_sma}={fast_now:.2f} vs SMA{slow_sma}={slow_now:.2f}"
            ),
            "indicators": indicators_out,
            "warmup_complete": True,
        }

    def _is_bear_market(self, df: pd.DataFrame) -> bool:
        """Return True if price is below a declining trend SMA (bear market condition).

        For daily strategies: uses SMA_200 (200-day moving average).
        For greenblatt_weekly: uses the strategy's slow_sma (default 50 weeks ≈ 200 trading days -
        AlphaLab's FeatureEngineer only computes SMA_10/20/50/100/200, SMA_40 does not exist).

        Requires both:
          1. Current price < trend SMA
          2. Trend SMA today < trend SMA 20 bars ago (declining)

        Returns False if insufficient data so the filter never blocks during warmup.
        """
        if not bear_market_filter_enabled(
            getattr(self.config, "execution", None), self.params
        ):
            return False

        # Weekly strategies use slow_sma as the trend filter equivalent of SMA_200
        if self.strategy_name == "greenblatt_weekly":
            slow = self.params.get("slow_sma", 50)
            col = f"sma_{slow}"
            if col not in df.columns or len(df) < slow + 21:
                return False
            sma_now = df[col].iloc[-1]
            if pd.isna(sma_now):
                return False
            price_below = df["close"].iloc[-1] < sma_now
            if len(df) < 21:
                return False
            sma_prev = df[col].iloc[-21]
            if pd.isna(sma_prev) or sma_prev == 0:
                return False
            return bool(price_below and (sma_now < sma_prev))

        # Daily strategies: standard SMA_200 filter
        if "sma_200" not in df.columns or len(df) < SMA_200_BEAR_FILTER_MIN_BARS:
            return False

        sma_now = df["sma_200"].iloc[-1]
        if pd.isna(sma_now):
            return False

        price_below = df["close"].iloc[-1] < sma_now

        sma_prev = df["sma_200"].iloc[-21]  # 20 bars ago
        if pd.isna(sma_prev) or sma_prev == 0:
            return False

        sma_declining = sma_now < sma_prev

        return bool(price_below and sma_declining)

    def _no_signal(
        self,
        reason: str,
        start_time: float,
        warmup_complete: bool = True,
        failed: bool = False,
    ) -> Dict[str, Any]:
        """Return a HOLD signal with reason. `failed` marks a HOLD that comes
        from an error, not from the strategy."""
        elapsed = time.time() - start_time

        return {
            "signal": "HOLD",
            "confidence": 0.0,
            "reason": reason,
            "indicators": {},
            "warmup_complete": warmup_complete,
            "failed": failed,
            "generation_time_ms": int(elapsed * 1000),
        }
