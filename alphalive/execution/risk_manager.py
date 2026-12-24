"""
Risk Manager

The RiskManager is the gatekeeper - nothing trades without its approval.
Checks position sizing, stop loss, take profit, daily limits, and circuit breakers.

Critical: This is the last line of defense against runaway losses.
"""

import logging
from datetime import datetime, date
from functools import wraps
from threading import RLock
from typing import Dict, List, Tuple, Optional
from zoneinfo import ZoneInfo

from alphalive.strategy_schema import Risk, Execution, SafetyLimits
from alphalive.utils.env_bool import read_bool_env
from alphalive.utils.fill_accounting import project_fill_risk

logger = logging.getLogger(__name__)

# US Eastern timezone for market hours
ET = ZoneInfo("America/New_York")


def pd_timestamp_iso(ts) -> str:
    """ISO string for a bar timestamp (pandas/datetime/str)."""
    return ts.isoformat() if hasattr(ts, "isoformat") else str(ts)


def _serialize_accounting(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.accounting_lock:
            return method(self, *args, **kwargs)

    return locked


class RiskManager:
    """
    Per-strategy risk management.

    Tracks daily P&L, position limits, stop/take profit levels,
    and implements circuit breakers (consecutive losses, daily loss limit).
    """

    def __init__(
        self,
        risk_config: Risk,
        execution_config: Execution,
        strategy_name: str,
        safety_limits: SafetyLimits,
        notifier=None,
        global_risk: Optional["GlobalRiskManager"] = None,
    ):
        """
        Initialize RiskManager.

        Args:
            risk_config: Risk parameters from strategy config
            execution_config: Execution parameters (cooldown, etc.)
            strategy_name: Strategy identifier for logging
            safety_limits: Safety limits from strategy config
            notifier: Telegram notifier for alerts (optional)
            global_risk: Shared GlobalRiskManager instance (optional). When
                set, can_trade() also checks its manual_paused flag, which
                is what makes Telegram /pause a genuinely global control in
                multi-strategy mode instead of only reaching whichever
                strategy's RiskManager the Telegram listener happened to be
                constructed with (see GlobalRiskManager.set_manual_pause).
        """
        self.risk_config = risk_config
        self.execution_config = execution_config
        self.strategy_name = strategy_name
        self.notifier = notifier
        self.global_risk = global_risk
        # An order manager holds the same lock while publishing a fill and
        # adopting its durable snapshot. Another writer must not persist
        # stale daily counters between those steps.
        self.accounting_lock = RLock()

        # Daily tracking
        self.daily_pnl = 0.0
        self.daily_trades: List[Dict] = []
        self.fill_history_complete = True
        self.last_reset_date: Optional[date] = None

        # Circuit breakers
        self.consecutive_losses = 0
        self.max_consecutive_losses = 3
        self.trading_paused_by_circuit_breaker = False

        # Last trade tracking (for cooldown). Legacy integer bar indices
        # (tests/replay) and, in production, the TIMESTAMP of the completed
        # bar the last order decision was made on - main.py passes the
        # fetched bars' DatetimeIndex, whose length is a constant lookback
        # window and therefore useless as a bar counter.
        self.last_trade_bar: Dict[str, int] = {}  # ticker -> bar_index
        self.last_trade_bar_ts: Dict[str, str] = {}  # ticker -> ISO bar timestamp

        # Optional persistence (see attach_state)
        self._bot_state = None
        self._state_key: Optional[str] = None

        # Cost safety limits
        self.max_trades_per_day = safety_limits.max_trades_per_day
        self.max_api_calls_per_hour = safety_limits.max_api_calls_per_hour
        self.signal_timeout_seconds = safety_limits.signal_generation_timeout_seconds
        self.broker_failure_threshold = (
            safety_limits.broker_degraded_mode_threshold_failures
        )

        # Tracking counters (reset daily/hourly)
        self.trades_today = 0
        self.api_calls_this_hour = 0
        self.last_hour_reset = datetime.now(ET).replace(
            minute=0, second=0, microsecond=0
        )
        self.broker_consecutive_failures = 0
        self.degraded_mode = False

        logger.info(
            f"RiskManager initialized | Strategy: {strategy_name} | "
            f"Stop Loss: {risk_config.stop_loss_pct}% | "
            f"Take Profit: {risk_config.take_profit_pct}% | "
            f"Max Position Size: {risk_config.max_position_size_pct}% | "
            f"Max Daily Loss: {risk_config.max_daily_loss_pct}% | "
            f"Max Trades/Day: {self.max_trades_per_day} | "
            f"Max API Calls/Hour: {self.max_api_calls_per_hour} | "
            f"Signal Timeout: {self.signal_timeout_seconds}s | "
            f"Broker Failure Threshold: {self.broker_failure_threshold}"
        )

    @_serialize_accounting
    def reset_daily(self) -> None:
        """
        Reset daily counters.

        Call this at the start of each trading day to reset:
        - daily_pnl to 0.0
        - daily_trades to empty list
        - consecutive_losses to 0
        - trading_paused_by_circuit_breaker to False
        - trades_today to 0
        """
        # US market hours are defined in ET, and main.py's day-boundary
        # detection (`current_day = datetime.now(ET).strftime(...)`) is
        # ET-based too. Using a naive datetime.now().date() here relies on
        # the host's system timezone matching or leading ET (true on UTC
        # containers like Railway, but false on any US timezone, which all
        # lag ET) - on a lagging host, main.py calls reset_daily() right
        # after ET midnight, but this naive check still reports "yesterday"
        # for several more hours, so the reset is silently skipped and
        # daily_pnl/trades_today/consecutive_losses carry over into the new
        # trading day. Must use ET here to match main.py's own day boundary.
        today = datetime.now(ET).date()

        # Only reset if it's actually a new day
        if self.last_reset_date is None or self.last_reset_date != today:
            logger.info(
                f"[{self.strategy_name}] Daily reset | "
                f"Previous P&L: ${self.daily_pnl:.2f} | "
                f"Trades: {len(self.daily_trades)} ({self.trades_today} counted) | "
                f"Consecutive Losses: {self.consecutive_losses}"
            )

            self.daily_pnl = 0.0
            self.daily_trades = []
            self.fill_history_complete = True
            self.consecutive_losses = 0
            self.trading_paused_by_circuit_breaker = False
            self.trades_today = 0  # NEW: Reset trade counter
            self._trade_limit_alerted = False
            self._daily_loss_alerted = False
            self.last_reset_date = today
            self._persist()

            logger.info(f"[{self.strategy_name}] Daily counters reset for {today}")
        else:
            logger.debug(f"[{self.strategy_name}] Already reset today")

    def calculate_position_size(
        self,
        ticker: str,
        signal: str,
        current_price: float,
        account_equity: float,
        existing_position_value: float = 0.0,
    ) -> float:
        """
        Calculate number of shares to buy/sell.

        Formula:
            max_dollars = account_equity * max_position_size_pct / 100
            shares = max_dollars / current_price, floored to 3 decimal places
                     for market orders (Alpaca supports fractional shares on
                     market DAY orders), or to a whole number for limit orders
                     (Alpaca constraint: no fractional limit orders).

        Fractional sizing matters at small account sizes: a $1,000 account
        with 10% position sizing has $100 per position - integer sizing
        rounds that to 0 shares for anything above $100/share and the
        strategy never trades. Alpaca's minimum fractional order is $1
        notional; below that we return 0.

        Args:
            ticker: Ticker symbol
            signal: "BUY" or "SELL"
            current_price: Current price per share
            account_equity: Total account equity

        Returns:
            Number of shares, possibly fractional (0 if position would be invalid)
        """
        if current_price <= 0:
            logger.warning(
                f"[{self.strategy_name}] Invalid price: {current_price} for {ticker}"
            )
            return 0

        if account_equity <= 0:
            logger.warning(f"[{self.strategy_name}] Invalid equity: {account_equity}")
            return 0

        # Calculate max dollars for this position. The cap is CUMULATIVE per
        # ticker: an add-on BUY may only use the headroom left after the
        # existing position's market value (previously each order was sized
        # to the full cap, so repeated BUYs stacked past it).
        max_dollars = account_equity * (self.risk_config.max_position_size_pct / 100.0)
        if existing_position_value > 0:
            max_dollars = max(0.0, max_dollars - existing_position_value)
            if max_dollars < 1.0:
                logger.info(
                    f"[{self.strategy_name}] {ticker}: existing position "
                    f"(${existing_position_value:.2f}) already at/over the "
                    f"{self.risk_config.max_position_size_pct}% cap - no add-on"
                )
                return 0

        if self.execution_config.order_type == "market":
            # Floor to 3 decimal places to avoid overallocation
            shares = int((max_dollars / current_price) * 1000) / 1000.0
            if shares * current_price < 1.0:  # Alpaca minimum: $1 notional
                logger.warning(
                    f"[{self.strategy_name}] Position below $1 minimum notional "
                    f"for {ticker} (${shares * current_price:.2f})"
                )
                return 0
        else:
            # Limit orders: whole shares only (always floor)
            shares = int(max_dollars / current_price)

        logger.debug(
            f"[{self.strategy_name}] Position sizing | "
            f"{ticker} @ ${current_price:.2f} | "
            f"Max: ${max_dollars:.2f} ({self.risk_config.max_position_size_pct}% of ${account_equity:.2f}) | "
            f"Shares: {shares}"
        )

        return shares

    def check_stop_loss(
        self, entry_price: float, current_price: float, side: str
    ) -> bool:
        """
        Check if stop loss should trigger.

        For long positions:
            Trigger if current_price <= entry_price * (1 - stop_loss_pct/100)

        For short positions:
            Trigger if current_price >= entry_price * (1 + stop_loss_pct/100)

        Args:
            entry_price: Entry price of the position
            current_price: Current market price
            side: "long" or "short"

        Returns:
            True if stop loss should trigger
        """
        stop_loss_multiplier = self.risk_config.stop_loss_pct / 100.0

        if side.lower() == "long":
            stop_price = entry_price * (1 - stop_loss_multiplier)
            triggered = current_price <= stop_price

            if triggered:
                loss_pct = ((current_price - entry_price) / entry_price) * 100
                logger.warning(
                    f"[{self.strategy_name}] STOP LOSS TRIGGERED (long) | "
                    f"Entry: ${entry_price:.2f} | Current: ${current_price:.2f} | "
                    f"Stop: ${stop_price:.2f} | Loss: {loss_pct:.2f}%"
                )
            return triggered

        elif side.lower() == "short":
            stop_price = entry_price * (1 + stop_loss_multiplier)
            triggered = current_price >= stop_price

            if triggered:
                loss_pct = ((entry_price - current_price) / entry_price) * 100
                logger.warning(
                    f"[{self.strategy_name}] STOP LOSS TRIGGERED (short) | "
                    f"Entry: ${entry_price:.2f} | Current: ${current_price:.2f} | "
                    f"Stop: ${stop_price:.2f} | Loss: {loss_pct:.2f}%"
                )
            return triggered

        else:
            logger.error(f"[{self.strategy_name}] Invalid side: {side}")
            return False

    def check_take_profit(
        self, entry_price: float, current_price: float, side: str
    ) -> bool:
        """
        Check if take profit should trigger.

        For long positions:
            Trigger if current_price >= entry_price * (1 + take_profit_pct/100)

        For short positions:
            Trigger if current_price <= entry_price * (1 - take_profit_pct/100)

        Args:
            entry_price: Entry price of the position
            current_price: Current market price
            side: "long" or "short"

        Returns:
            True if take profit should trigger
        """
        take_profit_multiplier = self.risk_config.take_profit_pct / 100.0

        if side.lower() == "long":
            target_price = entry_price * (1 + take_profit_multiplier)
            triggered = current_price >= target_price

            if triggered:
                profit_pct = ((current_price - entry_price) / entry_price) * 100
                logger.info(
                    f"[{self.strategy_name}] TAKE PROFIT TRIGGERED (long) | "
                    f"Entry: ${entry_price:.2f} | Current: ${current_price:.2f} | "
                    f"Target: ${target_price:.2f} | Profit: {profit_pct:.2f}%"
                )
            return triggered

        elif side.lower() == "short":
            target_price = entry_price * (1 - take_profit_multiplier)
            triggered = current_price <= target_price

            if triggered:
                profit_pct = ((entry_price - current_price) / entry_price) * 100
                logger.info(
                    f"[{self.strategy_name}] TAKE PROFIT TRIGGERED (short) | "
                    f"Entry: ${entry_price:.2f} | Current: ${current_price:.2f} | "
                    f"Target: ${target_price:.2f} | Profit: {profit_pct:.2f}%"
                )
            return triggered

        else:
            logger.error(f"[{self.strategy_name}] Invalid side: {side}")
            return False

    def check_trailing_stop(
        self,
        entry_price: float,
        highest_since_entry: float,
        current_price: float,
        side: str,
    ) -> bool:
        """
        Check if trailing stop should trigger.

        Only applies if trailing_stop_enabled in config.
        Trails from the highest price seen since entry.

        For long positions:
            Trigger if current_price <= highest_since_entry * (1 - trailing_stop_pct/100)

        For short positions:
            Trigger if current_price >= lowest_since_entry * (1 + trailing_stop_pct/100)
            Note: highest_since_entry param is actually lowest_since_entry for shorts

        Args:
            entry_price: Entry price of the position
            highest_since_entry: Highest price since entry (for longs) or lowest (for shorts)
            current_price: Current market price
            side: "long" or "short"

        Returns:
            True if trailing stop should trigger
        """
        # Only check if trailing stop is enabled
        if not self.risk_config.trailing_stop_enabled:
            return False

        if self.risk_config.trailing_stop_pct is None:
            logger.error(
                f"[{self.strategy_name}] Trailing stop enabled but trailing_stop_pct is None"
            )
            return False

        trailing_stop_multiplier = self.risk_config.trailing_stop_pct / 100.0

        if side.lower() == "long":
            trail_price = highest_since_entry * (1 - trailing_stop_multiplier)
            triggered = current_price <= trail_price

            if triggered:
                profit_from_entry_pct = (
                    (current_price - entry_price) / entry_price
                ) * 100
                logger.warning(
                    f"[{self.strategy_name}] TRAILING STOP TRIGGERED (long) | "
                    f"Entry: ${entry_price:.2f} | High: ${highest_since_entry:.2f} | "
                    f"Current: ${current_price:.2f} | Trail: ${trail_price:.2f} | "
                    f"P&L from entry: {profit_from_entry_pct:.2f}%"
                )
            return triggered

        elif side.lower() == "short":
            # For shorts, highest_since_entry is actually the lowest price
            trail_price = highest_since_entry * (1 + trailing_stop_multiplier)
            triggered = current_price >= trail_price

            if triggered:
                profit_from_entry_pct = (
                    (entry_price - current_price) / entry_price
                ) * 100
                logger.warning(
                    f"[{self.strategy_name}] TRAILING STOP TRIGGERED (short) | "
                    f"Entry: ${entry_price:.2f} | Low: ${highest_since_entry:.2f} | "
                    f"Current: ${current_price:.2f} | Trail: ${trail_price:.2f} | "
                    f"P&L from entry: {profit_from_entry_pct:.2f}%"
                )
            return triggered

        else:
            logger.error(f"[{self.strategy_name}] Invalid side: {side}")
            return False

    def check_daily_loss_limit(self, account_equity: float) -> bool:
        """
        Check if daily loss limit has been hit.

        Compare daily_pnl against max_daily_loss_pct of equity.

        Args:
            account_equity: Total account equity

        Returns:
            True if daily loss limit has been hit (trading should stop)
        """
        if self.daily_pnl >= 0:
            # No losses, continue trading
            return False

        max_daily_loss_dollars = account_equity * (
            self.risk_config.max_daily_loss_pct / 100.0
        )
        loss_pct = (abs(self.daily_pnl) / account_equity) * 100

        hit_limit = abs(self.daily_pnl) >= max_daily_loss_dollars

        if hit_limit:
            logger.critical(
                f"[{self.strategy_name}] DAILY LOSS LIMIT HIT | "
                f"P&L: ${self.daily_pnl:.2f} ({loss_pct:.2f}%) | "
                f"Limit: ${max_daily_loss_dollars:.2f} ({self.risk_config.max_daily_loss_pct}%) | "
                f"Equity: ${account_equity:.2f}"
            )
        else:
            logger.debug(
                f"[{self.strategy_name}] Daily loss check | "
                f"P&L: ${self.daily_pnl:.2f} ({loss_pct:.2f}%) | "
                f"Limit: ${max_daily_loss_dollars:.2f} ({self.risk_config.max_daily_loss_pct}%)"
            )

        return hit_limit

    def check_max_positions(self, current_positions_count: int) -> bool:
        """
        Check if we can open more positions for this strategy.

        Args:
            current_positions_count: Number of currently open positions for this strategy

        Returns:
            True if we can open more positions (False if at limit)
        """
        can_open = current_positions_count < self.risk_config.max_open_positions

        if not can_open:
            logger.warning(
                f"[{self.strategy_name}] Max positions reached | "
                f"Current: {current_positions_count} | "
                f"Limit: {self.risk_config.max_open_positions}"
            )
        else:
            logger.debug(
                f"[{self.strategy_name}] Position check | "
                f"Current: {current_positions_count} / {self.risk_config.max_open_positions}"
            )

        return can_open

    # ------------------------------------------------------------------
    # Persistence (2026-10 repair): counters used to live only in memory,
    # so a restart mid-day silently reset the daily-loss limit, the trade
    # counter and the circuit breaker.
    # ------------------------------------------------------------------

    @_serialize_accounting
    def attach_state(self, bot_state, key: str) -> None:
        """Persist/restore this manager's daily counters via BotState under
        `key`. Restores today's (ET) counters if present."""
        self._bot_state = bot_state
        self._state_key = key
        today = datetime.now(ET).date()
        saved = bot_state.get_risk_counters(key, today.isoformat())
        if saved:
            self.trades_today = int(saved.get("trades_today", 0))
            self.daily_trades = list(saved.get("daily_trades", []))
            self.fill_history_complete = saved.get(
                "fill_history_complete", "daily_trades" in saved
            )
            self.daily_pnl = float(saved.get("daily_pnl", 0.0))
            self.consecutive_losses = int(saved.get("consecutive_losses", 0))
            self.trading_paused_by_circuit_breaker = bool(
                saved.get("circuit_breaker", False)
            )
            self.last_trade_bar_ts = dict(saved.get("last_trade_bar_ts", {}))
            self.last_reset_date = today
            logger.info(
                f"[{self.strategy_name}] Risk counters restored for {today}: "
                f"trades={self.trades_today} daily_pnl=${self.daily_pnl:.2f} "
                f"consecutive_losses={self.consecutive_losses} "
                f"breaker={self.trading_paused_by_circuit_breaker}"
            )
        else:
            # Cooldown timestamps are not day-scoped - carry them over.
            any_saved = bot_state.state.get("risk_counters", {}).get(key) or {}
            self.last_trade_bar_ts = dict(any_saved.get("last_trade_bar_ts", {}))
            self.last_reset_date = today
            self._persist()

    def _persist(self) -> None:
        if self._bot_state is None or self._state_key is None:
            return
        self._bot_state.set_risk_counters(
            self._state_key,
            {
                "date": (self.last_reset_date or datetime.now(ET).date()).isoformat(),
                "trades_today": self.trades_today,
                "daily_pnl": self.daily_pnl,
                "daily_trades": list(self.daily_trades),
                "fill_history_complete": self.fill_history_complete,
                "consecutive_losses": self.consecutive_losses,
                "circuit_breaker": self.trading_paused_by_circuit_breaker,
                "last_trade_bar_ts": self.last_trade_bar_ts,
            },
        )

    @_serialize_accounting
    def record_order_submitted(self, ticker: str, bar_timestamp=None) -> None:
        """Count a submitted order (BUY or SELL) against max_trades_per_day
        and start the cooldown from the decision bar. Called for every order
        sent to the broker - strategy-driven and risk exits alike."""
        self.reset_daily()
        self.trades_today += 1
        if bar_timestamp is not None:
            self.last_trade_bar_ts[ticker] = str(pd_timestamp_iso(bar_timestamp))
        self._persist()

    @_serialize_accounting
    def record_fill_result(self, fill: Dict) -> None:
        """Book a broker-confirmed fill delta (BotState.apply_intent_fill_progress
        result): realised P&L into daily_pnl; a completed round trip updates
        the consecutive-loss circuit breaker."""
        persisted = fill.get("risk_counters")
        if persisted is None:
            self.reset_daily()
            counters = project_fill_risk(
                {
                    "daily_pnl": self.daily_pnl,
                    "consecutive_losses": self.consecutive_losses,
                    "circuit_breaker": self.trading_paused_by_circuit_breaker,
                },
                fill,
                self.max_consecutive_losses,
            )
        else:
            counters = persisted
            today = date.fromisoformat(counters["date"])
            if self.last_reset_date != today:
                self.daily_trades = []
                self._trade_limit_alerted = False
                self._daily_loss_alerted = False
                self.last_reset_date = today
                self.trades_today = counters["trades_today"]
                self.trading_paused_by_circuit_breaker = False

        previously_paused = self.trading_paused_by_circuit_breaker
        self.daily_pnl = counters["daily_pnl"]
        self.consecutive_losses = counters["consecutive_losses"]
        self.trading_paused_by_circuit_breaker = counters["circuit_breaker"]
        if self.trading_paused_by_circuit_breaker and not previously_paused:
            logger.critical(
                f"[{self.strategy_name}] CIRCUIT BREAKER TRIGGERED | "
                f"{self.consecutive_losses} consecutive losing round trips - "
                f"new entries paused for the rest of the day"
            )
            if self.notifier:
                self.notifier.send_alert(
                    f"🚨 Circuit breaker: {self.consecutive_losses} consecutive "
                    f"losing round trips ({self.strategy_name}). New entries "
                    f"paused for the day."
                )
        if persisted is not None:
            self.daily_trades = list(counters["daily_trades"])
            self.fill_history_complete = counters["fill_history_complete"]
        else:
            self.daily_trades.append(
                {
                    "ticker": fill.get("ticker"),
                    "pnl": float(fill.get("realized_pnl", 0.0)),
                    "timestamp": datetime.now(ET).isoformat(),
                }
            )
            self._persist()

    @_serialize_accounting
    def daily_performance(self):
        """Read one coherent ET-day snapshot without changing counters at midnight."""
        if (
            self.last_reset_date is not None
            and self.last_reset_date != datetime.now(ET).date()
        ):
            return [], 0.0, 0
        rows = list(self.daily_trades) if self.fill_history_complete else None
        return rows, self.daily_pnl, self.consecutive_losses

    def check_cooldown(self, ticker: str, current_bar) -> bool:
        """
        Check if enough bars have passed since last trade for this ticker.

        Args:
            ticker: Ticker symbol
            current_bar: Either the fetched bars' DatetimeIndex (production:
                bars strictly after the last decision bar are counted), or a
                legacy integer bar index.

        Returns:
            True if cooldown period has passed (can trade)
        """
        if hasattr(current_bar, "__len__") and not isinstance(current_bar, str):
            last_ts = self.last_trade_bar_ts.get(ticker)
            if last_ts is None:
                return True
            import pandas as pd

            idx = pd.DatetimeIndex(current_bar)
            last = pd.Timestamp(last_ts)
            if idx.tz is not None and last.tz is None:
                last = last.tz_localize(idx.tz)
            elif idx.tz is None and last.tz is not None:
                last = last.tz_localize(None)
            bars_since = int((idx > last).sum())
            need = self.execution_config.cooldown_bars
            if bars_since < need:
                logger.debug(
                    f"[{self.strategy_name}] Cooldown active | {ticker} | "
                    f"{bars_since} completed bars since last order (need {need})"
                )
            return bars_since >= need

        if ticker not in self.last_trade_bar:
            # Never traded this ticker before
            return True

        last_bar = self.last_trade_bar[ticker]
        bars_since_last = current_bar - last_bar
        cooldown_bars = self.execution_config.cooldown_bars

        can_trade = bars_since_last >= cooldown_bars

        if not can_trade:
            logger.debug(
                f"[{self.strategy_name}] Cooldown active | "
                f"{ticker} | Last trade: bar {last_bar} | "
                f"Current: bar {current_bar} | "
                f"Need {cooldown_bars} bars, have {bars_since_last}"
            )
        else:
            logger.debug(
                f"[{self.strategy_name}] Cooldown passed | "
                f"{ticker} | Bars since last trade: {bars_since_last} (need {cooldown_bars})"
            )

        return can_trade

    @_serialize_accounting
    def can_trade(
        self,
        ticker: str,
        signal: str,
        account_equity: float,
        current_positions_count: int,
        total_portfolio_positions: int,
        current_bar: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """
        Main gatekeeper - checks ALL limits before allowing a trade.

        Check order:
        1. TRADING_PAUSED env var (kill switch - checked first, always) - SELL-exempt
        2. Manual pause via Telegram /pause command (in-memory flag) - SELL-exempt
        3. Trade frequency limit (max trades per day)
        4. API call budget limit (max calls per hour)
        5. Degraded mode (broker connection unstable)
        6. Daily loss limit (global across all strategies) - SELL-exempt
        7. Consecutive loss circuit breaker (3 stop-outs in a row = pause for the day)
        8. Max positions limit (per-strategy) - SELL-exempt
        9. Portfolio max positions limit (across ALL strategies) - SELL-exempt
        10. Cooldown period (if current_bar provided) - SELL-exempt

        SELL exemption (audit bug 2.6, 2026-07-14): a SELL is exposure-reducing -
        it closes/reduces a position the strategy itself wants out of. Checks
        1, 2, and 6 (kill switch, manual pause, daily loss limit) now also
        exempt SELLs, alongside the pre-existing 8/9/10 exemption - blocking a
        strategy-driven exit once the daily loss limit trips or the bot is
        paused just traps the position in a worse state; the strategy already
        decided to get out. Checks 3/4/5/7 (trade-frequency, API-budget,
        degraded-mode, consecutive-loss circuit breaker) still block SELLs -
        these guard against cost/rate-limit blowouts and broker unreliability
        that apply regardless of trade direction, not risk-limit trips that
        exiting positions would actually help with. Hard stop-loss/take-profit/
        trailing-stop exits bypass can_trade() entirely (OrderManager.check_exits())
        and were never affected by any of this - only signal-driven SELLs are.

        Kill switch: Railway restarts the process when TRADING_PAUSED env var changes.
        Takes ~15-30 seconds, not instant, but reliable.
        Manual pause: Instant via Telegram /pause command (in-memory flag).

        Args:
            ticker: Ticker symbol
            signal: "BUY" or "SELL"
            account_equity: Total account equity
            current_positions_count: Number of open positions for this strategy
            total_portfolio_positions: Total positions across ALL strategies
            current_bar: Current bar index (for cooldown check)

        Returns:
            (True, "OK") if trade is allowed
            (False, "reason") if trade is blocked
        """
        # Exit policy (2026-10 repair, see README "Pause, kill-switch and exit
        # policy"): AlphaLive is long-only, so a strategy SELL can only reduce
        # or close an existing position. Every check below is an ENTRY
        # restriction; none of them may block an exit. This replaces the
        # previous partial exemption, under which the (now actually
        # functional) trade counter and circuit breaker could trap a losing
        # position by refusing its exit.
        if signal == "SELL":
            logger.info(
                f"[{self.strategy_name}] Trade approved (SELL, exposure-reducing exit) | "
                f"{ticker} | Trades today: {self.trades_today}/{self.max_trades_per_day}"
            )
            return (True, "OK")

        # 1. Check kill switch (TRADING_PAUSED env var) - exempt SELLs (bug 2.6)
        #    Railway restarts the process when env vars change (~15-30s)
        #    Not instant, but reliable
        if signal != "SELL":
            try:
                trading_paused_env = read_bool_env("TRADING_PAUSED", default=False)
            except ValueError as e:
                # A malformed TRADING_PAUSED value is genuinely ambiguous - block
                # trading rather than raise out of can_trade() (which callers
                # expect to always return a decision, not throw) or silently
                # falling through to "not paused".
                reason = f"Trading blocked: TRADING_PAUSED env var is malformed ({e})"
                logger.error(f"[{self.strategy_name}] {reason}")
                return (False, reason)
            if trading_paused_env:
                reason = "Trading paused via TRADING_PAUSED env var (kill switch)"
                logger.warning(f"[{self.strategy_name}] {reason}")
                return (False, reason)

            # 2. Check manual pause flag (Telegram /pause command) - exempt SELLs
            #    Instant in-memory flag (no restart required)
            if getattr(self, "trading_paused_manual", False):
                reason = "Trading paused via Telegram /pause command"
                logger.warning(f"[{self.strategy_name}] {reason}")
                return (False, reason)

            # 2b. Check the GLOBAL manual pause flag, shared across every
            #     strategy via GlobalRiskManager (objective 3 fix). The
            #     per-instance trading_paused_manual above only ever
            #     reached one strategy's RiskManager when Telegram wired
            #     to just the first configured strategy - this check makes
            #     /pause actually global in multi-strategy mode.
            if self.global_risk is not None and self.global_risk.is_manual_paused():
                reason = (
                    f"New entries paused globally: "
                    f"{self.global_risk.entries_paused_reason()}"
                )
                logger.warning(f"[{self.strategy_name}] {reason}")
                return (False, reason)

        # 3. NEW: Trade frequency limit
        self._maybe_reset_api_hour()
        # These two limits block entries for as long as they are breached and
        # lift on their own when the counter resets (trades_today at the daily
        # reset, api_calls_this_hour at the top of the hour). They used to set
        # trading_paused_manual, which neither reset nor /resume cleared, so a
        # halt silently lasted until a restart. Alert once per breach.
        if self.trades_today >= self.max_trades_per_day:
            if not getattr(self, "_trade_limit_alerted", False):
                self._trade_limit_alerted = True
                logger.critical(
                    f"[{self.strategy_name}] COST SAFETY LIMIT: {self.trades_today} trades today "
                    f"(limit: {self.max_trades_per_day}). New entries blocked until "
                    f"the daily reset."
                )
                if self.notifier:
                    self.notifier.send_alert(
                        f"🚨 EMERGENCY HALT\n\n"
                        f"Strategy: {self.strategy_name}\n"
                        f"Max trades per day reached: {self.trades_today}/{self.max_trades_per_day}\n"
                        f"New entries blocked until tomorrow's daily reset (exits keep "
                        f"running). Investigate for runaway signal bugs."
                    )
            return (False, f"Max trades/day limit: {self.max_trades_per_day}")

        # 4. NEW: API call budget (soft limit at 80%, hard limit at 100%)
        if self.api_calls_this_hour >= self.max_api_calls_per_hour:
            if not getattr(self, "_api_limit_alerted", False):
                self._api_limit_alerted = True
                logger.critical(
                    f"[{self.strategy_name}] COST SAFETY LIMIT: {self.api_calls_this_hour} API calls this hour "
                    f"(limit: {self.max_api_calls_per_hour}). New entries blocked until "
                    f"the hourly reset."
                )
                if self.notifier:
                    self.notifier.send_alert(
                        f"🚨 EMERGENCY HALT\n\n"
                        f"Strategy: {self.strategy_name}\n"
                        f"Max API calls/hour exceeded: {self.api_calls_this_hour}/{self.max_api_calls_per_hour}\n"
                        f"Approaching Alpaca rate limits. New entries blocked.\n"
                        f"This resets at the top of each hour."
                    )
            return (False, f"API call limit: {self.max_api_calls_per_hour}/hour")

        # Soft warning at 80% API budget
        if self.api_calls_this_hour >= self.max_api_calls_per_hour * 0.8:
            logger.warning(
                f"[{self.strategy_name}] API call budget 80% used: "
                f"{self.api_calls_this_hour}/{self.max_api_calls_per_hour}"
            )

        # 5. NEW: Degraded mode (broker connection unstable)
        if self.degraded_mode:
            return (False, "Degraded mode - broker connection unstable")

        # 6. Check daily loss limit - exempt SELLs (bug 2.6): blocking an
        #    exit once the daily loss limit trips just traps the position.
        if signal != "SELL" and self.check_daily_loss_limit(account_equity):
            loss_pct = (abs(self.daily_pnl) / account_equity) * 100
            reason = (
                f"Daily loss limit hit: ${self.daily_pnl:.2f} / {loss_pct:.2f}% "
                f"(limit: {self.risk_config.max_daily_loss_pct}%)"
            )
            logger.warning(f"[{self.strategy_name}] {reason}")
            if not getattr(self, "_daily_loss_alerted", False):
                self._daily_loss_alerted = True
                if self.notifier:
                    self.notifier.send_alert(
                        f"🚨 Daily loss limit ({self.strategy_name})\n\n{reason}\n"
                        f"New entries blocked until tomorrow. Exits keep running."
                    )
            return (False, reason)

        # 7. Check consecutive loss circuit breaker
        if self.trading_paused_by_circuit_breaker:
            reason = (
                f"Trading paused by circuit breaker: "
                f"{self.consecutive_losses} consecutive losses "
                f"(limit: {self.max_consecutive_losses})"
            )
            logger.warning(f"[{self.strategy_name}] {reason}")
            return (False, reason)

        # Checks 8-10 only apply to BUYs (position-opening trades).
        # A SELL reduces exposure - blocking it on max-positions or cooldown
        # would trap the bot fully invested with no signal-based way to exit.
        if signal == "SELL":
            logger.info(
                f"[{self.strategy_name}] Trade approved (SELL, exposure-reducing) | "
                f"{ticker} | Trades today: {self.trades_today}/{self.max_trades_per_day}"
            )
            return (True, "OK")

        # 8. Check max positions (per-strategy)
        if not self.check_max_positions(current_positions_count):
            reason = (
                f"Max positions reached for strategy: "
                f"{current_positions_count}/{self.risk_config.max_open_positions}"
            )
            logger.warning(f"[{self.strategy_name}] {reason}")
            return (False, reason)

        # 9. Check portfolio max positions (across ALL strategies)
        if total_portfolio_positions >= self.risk_config.portfolio_max_positions:
            reason = (
                f"Portfolio max positions reached: "
                f"{total_portfolio_positions}/{self.risk_config.portfolio_max_positions} "
                f"(across all strategies)"
            )
            logger.warning(f"[{self.strategy_name}] {reason}")
            return (False, reason)

        # 10. Check cooldown period (if current_bar provided)
        if current_bar is not None:
            if not self.check_cooldown(ticker, current_bar):
                reason = (
                    f"Cooldown active for {ticker}: fewer than "
                    f"{self.execution_config.cooldown_bars} completed bars since "
                    f"the last order decision"
                )
                logger.debug(f"[{self.strategy_name}] {reason}")
                return (False, reason)

        # All checks passed
        logger.info(
            f"[{self.strategy_name}] Trade approved | "
            f"{ticker} {signal} | "
            f"Positions: {current_positions_count}/{self.risk_config.max_open_positions} | "
            f"Portfolio: {total_portfolio_positions}/{self.risk_config.portfolio_max_positions} | "
            f"Trades today: {self.trades_today}/{self.max_trades_per_day} | "
            f"API calls this hour: {self.api_calls_this_hour}/{self.max_api_calls_per_hour}"
        )
        return (True, "OK")

    @_serialize_accounting
    def record_trade(
        self, ticker: str, pnl: float, current_bar: Optional[int] = None
    ) -> None:
        """
        Record a completed trade's P&L for daily tracking.

        Updates:
        - daily_pnl (cumulative)
        - daily_trades list
        - consecutive_losses counter
        - trading_paused_by_circuit_breaker flag
        - trades_today counter

        If consecutive losses >= max_consecutive_losses:
        - Set trading_paused_by_circuit_breaker = True
        - Log CRITICAL warning
        - Caller should send Telegram alert

        Args:
            ticker: Ticker symbol
            pnl: Profit/Loss in dollars (negative for losses)
            current_bar: Current bar index (for cooldown tracking)
        """
        # Update daily P&L
        self.daily_pnl += pnl

        # NEW: Increment trade counter
        self.trades_today += 1

        # Record trade
        trade_record = {
            "ticker": ticker,
            "pnl": pnl,
            "timestamp": datetime.now().isoformat(),
            "bar": current_bar,
        }
        self.daily_trades.append(trade_record)

        # Update consecutive losses counter
        if pnl < 0:
            self.consecutive_losses += 1
            logger.warning(
                f"[{self.strategy_name}] Loss recorded | "
                f"{ticker} | P&L: ${pnl:.2f} | "
                f"Consecutive losses: {self.consecutive_losses} | "
                f"Daily P&L: ${self.daily_pnl:.2f}"
            )
        else:
            # Win resets the counter
            if self.consecutive_losses > 0:
                logger.info(
                    f"[{self.strategy_name}] Win breaks losing streak | "
                    f"{ticker} | P&L: ${pnl:.2f} | "
                    f"Previous consecutive losses: {self.consecutive_losses}"
                )
            self.consecutive_losses = 0
            logger.info(
                f"[{self.strategy_name}] Win recorded | "
                f"{ticker} | P&L: ${pnl:.2f} | "
                f"Daily P&L: ${self.daily_pnl:.2f}"
            )

        # Check circuit breaker
        if self.consecutive_losses >= self.max_consecutive_losses:
            self.trading_paused_by_circuit_breaker = True
            logger.critical(
                f"[{self.strategy_name}] CIRCUIT BREAKER TRIGGERED | "
                f"{self.consecutive_losses} consecutive losses - "
                f"trading paused for the rest of the day"
            )

        # Update last trade bar for cooldown
        if current_bar is not None:
            self.last_trade_bar[ticker] = current_bar
            logger.debug(
                f"[{self.strategy_name}] Cooldown started | "
                f"{ticker} | Last trade bar: {current_bar}"
            )

        # Summary
        logger.info(
            f"[{self.strategy_name}] Trade recorded | "
            f"Total trades today: {len(self.daily_trades)} ({self.trades_today} counted) | "
            f"Daily P&L: ${self.daily_pnl:.2f} | "
            f"Consecutive losses: {self.consecutive_losses}"
        )

    def _maybe_reset_api_hour(self) -> None:
        """Reset the hourly API-call counter at the top of each hour."""
        now = datetime.now(ET)
        if (now.date(), now.hour) != (
            self.last_hour_reset.date(),
            self.last_hour_reset.hour,
        ):
            logger.info(
                f"[{self.strategy_name}] Hourly API call counter reset. "
                f"Last hour: {self.api_calls_this_hour} calls"
            )
            self.api_calls_this_hour = 0
            self._api_limit_alerted = False
            self.last_hour_reset = now.replace(minute=0, second=0, microsecond=0)

    def record_api_call(self, endpoint: str) -> None:
        """
        Track API calls for rate limit protection.

        Increments hourly counter and resets at top of each hour.

        Args:
            endpoint: API endpoint name (for logging)
        """
        self._maybe_reset_api_hour()
        self.api_calls_this_hour += 1

        logger.debug(
            f"[{self.strategy_name}] API call: {endpoint} | "
            f"Calls this hour: {self.api_calls_this_hour}/{self.max_api_calls_per_hour}"
        )

    def record_broker_failure(self, error: Exception) -> None:
        """
        Track consecutive broker failures for degraded mode.

        Args:
            error: Exception from broker call
        """
        self.broker_consecutive_failures += 1

        logger.warning(
            f"[{self.strategy_name}] Broker failure #{self.broker_consecutive_failures} | "
            f"Error: {error}"
        )

        if self.broker_consecutive_failures >= self.broker_failure_threshold:
            self.enter_degraded_mode(reason=str(error))

    def record_broker_success(self) -> None:
        """Reset failure counter on successful broker call."""
        if self.broker_consecutive_failures > 0:
            logger.info(
                f"[{self.strategy_name}] Broker connection restored after "
                f"{self.broker_consecutive_failures} failures"
            )
        self.broker_consecutive_failures = 0

    def enter_degraded_mode(self, reason: str) -> None:
        """
        Enter degraded mode: no new entries, exits on best effort with cached data.

        Degraded mode is triggered after consecutive broker failures exceed threshold.
        Trading is paused until broker connection is restored.

        Args:
            reason: Reason for entering degraded mode
        """
        if self.degraded_mode:
            return  # Already in degraded mode

        self.degraded_mode = True
        logger.critical(
            f"[{self.strategy_name}] ENTERING DEGRADED MODE: Broker connection failed "
            f"{self.broker_consecutive_failures} consecutive times. Reason: {reason}"
        )

        if self.notifier:
            self.notifier.send_alert(
                f"⚠️ DEGRADED MODE\n\n"
                f"Strategy: {self.strategy_name}\n"
                f"Broker API connection unstable ({self.broker_consecutive_failures} failures).\n"
                f"No new entries will be placed.\n"
                f"Exits will attempt on best effort (using last known prices).\n"
                f"Retrying connection every 5 minutes.\n\n"
                f"Error: {reason}"
            )

    def exit_degraded_mode(self) -> None:
        """Exit degraded mode after broker connection restored."""
        if not self.degraded_mode:
            return

        logger.info(
            f"[{self.strategy_name}] Exiting degraded mode - broker connection stable"
        )
        self.degraded_mode = False
        self.broker_consecutive_failures = 0

        if self.notifier:
            self.notifier.send_alert(
                f"✅ DEGRADED MODE CLEARED\n\n"
                f"Strategy: {self.strategy_name}\n"
                f"Broker connection restored. Normal trading resumed."
            )

    def get_safety_stats(self) -> Dict:
        """
        Get current safety limit statistics for monitoring.

        Returns:
            Dictionary with safety stats
        """
        return {
            "trades_today": self.trades_today,
            "max_trades_per_day": self.max_trades_per_day,
            "api_calls_this_hour": self.api_calls_this_hour,
            "max_api_calls_per_hour": self.max_api_calls_per_hour,
            "degraded_mode": self.degraded_mode,
            "broker_consecutive_failures": self.broker_consecutive_failures,
            "broker_failure_threshold": self.broker_failure_threshold,
        }


class GlobalRiskManager:
    """
    Global Risk Manager for Multi-Strategy Mode.

    Tracks cross-strategy metrics and enforces portfolio-level limits:
    - Global daily P&L (sum across all strategies)
    - Global daily loss limit (halts ALL strategies if exceeded)

    This wraps multiple RiskManager instances and provides global checks
    that must pass BEFORE executing any signal across all strategies.
    """

    def __init__(self, bot_state=None, notifier=None):
        """Initialize global risk manager.

        Args:
            notifier: Optional TelegramNotifier, told once when the global
                daily loss limit stops trading.
            bot_state: Optional BotState instance. When provided, the
                global manual-pause flag (Telegram /pause) is persisted
                through it and restored on construction - an operator-
                issued halt survives a restart instead of silently
                clearing, matching the durability the env-var and
                dashboard kill switches already have.
        """
        self.notifier = notifier
        # Global daily stats
        self.global_daily_stats = {
            "date": datetime.now(ET).date(),
            "total_trades": 0,
            "total_pnl": 0.0,
            "start_equity": None,
            "strategies_halted": False,
            "halt_reason": None,
        }

        # Track individual strategy managers
        self.strategy_managers: Dict[str, RiskManager] = {}

        # Global Telegram manual pause (objective 3): a single shared flag
        # every registered strategy's RiskManager.can_trade() consults, so
        # /pause and /resume are genuinely global in multi-strategy mode.
        self.bot_state = bot_state
        self.manual_paused = False
        self.manual_pause_reason: Optional[str] = None
        if bot_state is not None and bot_state.get_telegram_pause():
            self.manual_paused = True
            self.manual_pause_reason = (
                bot_state.get_telegram_pause_reason()
                or "Restored from persisted state (Telegram /pause)"
            )
            logger.warning(
                f"Global trading pause restored from persisted state: "
                f"{self.manual_pause_reason}"
            )

        logger.info("Global risk manager initialized for multi-strategy mode")

    def set_manual_pause(
        self, reason: str = "Paused via Telegram /pause command"
    ) -> None:
        """Activate the global manual pause. Persisted if bot_state is set."""
        self.manual_paused = True
        self.manual_pause_reason = reason
        if self.bot_state is not None:
            self.bot_state.set_telegram_pause(True, reason=reason)
        logger.warning(f"Global trading paused: {reason}")

    def clear_manual_pause(self) -> None:
        """Clear the global manual pause. Does NOT affect any other halt
        (env var, dashboard kill switch, per-strategy circuit breaker,
        daily loss limit) - those are independent and checked separately
        by can_trade(), by design (a resume must not silently override a
        different active safety halt)."""
        self.manual_paused = False
        self.manual_pause_reason = None
        if self.bot_state is not None:
            self.bot_state.set_telegram_pause(False)
        logger.info("Global trading manual pause cleared")

    def is_manual_paused(self) -> bool:
        """True if ANY operator pause is active: the persisted Telegram
        /pause flag, or the dashboard kill switch (its single-writer pause
        file, re-read on every call). Both share the entry-only policy -
        see entries_paused_reason()."""
        if self.manual_paused:
            return True
        return bool(
            self.bot_state is not None and self.bot_state.check_dashboard_paused()
        )

    def entries_paused_reason(self) -> Optional[str]:
        """Which operator control is pausing new entries, or None.

        Pause policy (all three controls, identical semantics):
          - no new entries (BUY) are submitted;
          - entry orders still open at the broker are cancelled
            (OrderManager.cancel_open_entry_orders), any partial fill kept;
          - fill sync, strategy exits and SL/TP/trailing exits keep running;
          - nothing is flattened automatically - /close_all is the separate,
            explicit "flatten now" action.
        TRADING_PAUSED (env, restart-scoped) is checked by the caller.
        """
        if self.manual_paused:
            return f"Telegram /pause ({self.manual_pause_reason})"
        if self.bot_state is not None and self.bot_state.check_dashboard_paused():
            return "dashboard kill switch"
        return None

    def register_strategy(self, strategy_name: str, risk_manager: RiskManager) -> None:
        """
        Register a strategy's risk manager.

        Args:
            strategy_name: Strategy identifier
            risk_manager: Strategy's RiskManager instance
        """
        self.strategy_managers[strategy_name] = risk_manager
        logger.info(f"Registered strategy: {strategy_name}")

    def check_global_daily_loss(
        self, account_equity: float, max_daily_loss_pct: float
    ) -> Tuple[bool, str]:
        """
        Check if global daily loss limit has been exceeded.

        This sums daily_pnl across ALL registered strategies and compares
        against the global limit. If exceeded, ALL strategies halt.

        Args:
            account_equity: Total account equity
            max_daily_loss_pct: Maximum daily loss percentage (e.g., 5.0 for 5%)

        Returns:
            (True, "OK") if trading can continue
            (False, "reason") if global limit hit
        """
        # Reset if new day
        self._check_daily_reset()

        # Check if already halted
        if self.global_daily_stats["strategies_halted"]:
            return (False, self.global_daily_stats["halt_reason"])

        # Set start equity on first check
        if self.global_daily_stats["start_equity"] is None:
            self.global_daily_stats["start_equity"] = account_equity
            logger.info(
                f"Global risk tracking started | Start equity: ${account_equity:.2f}"
            )

        # Calculate total daily P&L across all strategies
        total_pnl = sum(
            manager.daily_pnl for manager in self.strategy_managers.values()
        )
        if self.bot_state is not None:
            # Tickers without a strategy, sold with /close_all for example.
            others = self.bot_state.daily_pnl_except(
                {m._state_key for m in self.strategy_managers.values()}
            )
            total_pnl += others if isinstance(others, (int, float)) else 0.0

        start_equity = self.global_daily_stats["start_equity"]
        total_pnl_pct = (total_pnl / start_equity) * 100

        self.global_daily_stats["total_pnl"] = total_pnl

        # Check against limit
        if total_pnl_pct <= -max_daily_loss_pct:
            reason = (
                f"GLOBAL daily loss limit exceeded: ${total_pnl:.2f} ({total_pnl_pct:.2f}%) - "
                f"ALL strategies halted for today"
            )
            self.global_daily_stats["strategies_halted"] = True
            self.global_daily_stats["halt_reason"] = reason
            logger.critical(reason)
            if self.notifier:
                self.notifier.send_alert(
                    f"🚨 {reason}\nNo new entries. Exits keep running."
                )
            return (False, reason)

        logger.debug(f"Global daily P&L: ${total_pnl:.2f} ({total_pnl_pct:.2f}%)")
        return (True, "OK")

    def _check_daily_reset(self) -> None:
        """Reset global stats if new day."""
        # See reset_daily() above: must use ET, not naive local time, to
        # match main.py's ET-based day-boundary detection.
        today = datetime.now(ET).date()

        if self.global_daily_stats["date"] != today:
            logger.info(f"Resetting global daily stats for {today}")

            # Log previous day summary
            prev_stats = self.global_daily_stats
            logger.info(
                f"Previous day summary | "
                f"Trades: {prev_stats['total_trades']} | "
                f"P&L: ${prev_stats['total_pnl']:.2f} | "
                f"Halted: {prev_stats['strategies_halted']}"
            )

            self.global_daily_stats = {
                "date": today,
                "total_trades": 0,
                "total_pnl": 0.0,
                "start_equity": None,
                "strategies_halted": False,
                "halt_reason": None,
            }

    def record_trade(self, strategy_name: str, pnl: float) -> None:
        """
        Record a completed trade for global tracking.

        Args:
            strategy_name: Name of strategy that executed the trade
            pnl: Profit/loss from the trade
        """
        self._check_daily_reset()

        self.global_daily_stats["total_trades"] += 1
        logger.debug(
            f"Trade recorded | Strategy: {strategy_name} | "
            f"P&L: ${pnl:.2f} | Total trades today: {self.global_daily_stats['total_trades']}"
        )

    def get_global_stats(self) -> Dict:
        """
        Get global daily statistics.

        Returns:
            Dictionary with global stats
        """
        self._check_daily_reset()
        return self.global_daily_stats.copy()

    def is_trading_halted(self) -> bool:
        """
        Check if trading is globally halted.

        Returns:
            True if all strategies should be halted
        """
        self._check_daily_reset()
        return self.global_daily_stats["strategies_halted"]
