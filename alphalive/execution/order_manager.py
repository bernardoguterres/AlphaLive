"""
Order Manager

Handles order placement, tracking, and position management with:
- Order placement with retry logic
- Duplicate order prevention
- Slippage checks
- Partial fill handling
- Idempotency keys
"""

import os
import logging
import time
from math import isfinite
from threading import Lock, RLock
from decimal import Decimal, InvalidOperation
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime
from zoneinfo import ZoneInfo

from alpaca.common.exceptions import APIError as AlpacaAPIError

from alphalive.broker.base_broker import BaseBroker, OrderError
from alphalive.broker.transport import BrokerMutationBlocked
from alphalive.execution.risk_manager import GlobalRiskManager, RiskManager
from alphalive.strategy_schema import StrategySchema
from alphalive.utils.retry import RetryDecision, RetryOutcome, retry_with_backoff
from alphalive.state import (
    TERMINAL_INTENT_STATUSES,
    INTENT_ABANDONED,
    INTENT_CANCELLED,
    INTENT_EXPIRED,
    INTENT_FILLED,
    INTENT_PARTIALLY_FILLED,
    INTENT_PREPARED,
    INTENT_RECONCILED,
    INTENT_REJECTED,
    INTENT_SUBMITTED,
    INTENT_SUBMITTING,
    INTENT_UNCERTAIN,
)

logger = logging.getLogger(__name__)

# Maps an Alpaca order status string to a submission-intent status. Unknown
# strings are deliberately NOT in this table - see _map_broker_order_status.
_BROKER_STATUS_TO_INTENT_STATUS = {
    "filled": INTENT_FILLED,
    "partially_filled": INTENT_PARTIALLY_FILLED,
    "rejected": INTENT_REJECTED,
    "canceled": INTENT_CANCELLED,
    "cancelled": INTENT_CANCELLED,
    "expired": INTENT_EXPIRED,
    "new": INTENT_SUBMITTED,
    "accepted": INTENT_SUBMITTED,
    "pending_new": INTENT_SUBMITTED,
    "accepted_for_bidding": INTENT_SUBMITTED,
    "held": INTENT_SUBMITTED,
    "pending_cancel": INTENT_SUBMITTED,
    # Still open at the broker, though it may not execute for a while.
    "pending_replace": INTENT_SUBMITTED,
    "done_for_day": INTENT_SUBMITTED,
    "suspended": INTENT_SUBMITTED,
    "stopped": INTENT_SUBMITTED,
    "calculated": INTENT_SUBMITTED,
}

# A market sell normally fills within seconds. After this long it is reported.
UNSOLD_ALERT_S = 180
# A position report can lag this long behind a filled order without an alert.
POSITION_LAG_S = 60
# For this long after a fill, a position that differs from the ledger is taken
# for a late report, not for the truth.
POSITION_SETTLE_S = 120


def _map_broker_order_status(status: Optional[str]) -> Optional[str]:
    """Map a broker order status string to an intent status, or None if the
    status string isn't recognized (caller should quarantine rather than
    guess)."""
    if status is None:
        return None
    return _BROKER_STATUS_TO_INTENT_STATUS.get(status.lower())


# Quantity tolerance for close-order reconciliation (2026-09-11 pass 4):
# matches the repository's established drift-tolerance convention (see
# main.py's ledger-vs-broker qty-mismatch check, `abs(diff) > 1e-6`), kept
# as the same numeric value rather than a newly-invented threshold, but
# applied via Decimal rather than raw float subtraction to avoid binary
# floating-point artifacts when comparing share quantities.
QTY_TOLERANCE = Decimal("0.000001")


def _to_decimal(value: Any) -> Decimal:
    """Best-effort Decimal conversion for a broker-reported quantity.
    Converts via str() (never via float() directly) to avoid importing a
    float's own binary-representation error into the Decimal. None or an
    unparseable value becomes Decimal("0") - the safe (never-negative,
    never-poisons-a-comparison) default for a missing quantity."""
    if value is None:
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")


def _qty_equal(a: Any, b: Any, tolerance: Decimal = QTY_TOLERANCE) -> bool:
    """True if two quantities are equal within QTY_TOLERANCE, Decimal-safe."""
    return abs(_to_decimal(a) - _to_decimal(b)) <= tolerance


def _has_confirmed_broker_order(intent: Dict[str, Any]) -> bool:
    return bool(intent.get("broker_order_id")) or (
        _to_decimal(intent.get("filled_qty_applied")) > 0
    )


# Eastern Time (US stock market timezone)
ET = ZoneInfo("America/New_York")


def _unknown_order_grace_seconds() -> float:
    """How long an intent that MAY have reached the broker (timeout,
    lost response) may stay unresolved while the broker reports no order
    for its client_order_id before it is abandoned. Default 15 minutes -
    far longer than any acknowledgement delay; override with
    ALPHALIVE_UNKNOWN_ORDER_GRACE_SECONDS (used by the simulator scenarios)."""
    try:
        return float(os.environ.get("ALPHALIVE_UNKNOWN_ORDER_GRACE_SECONDS", "900"))
    except ValueError:
        return 900.0


class OrderManager:
    """
    Manages order lifecycle and execution.

    Wraps the broker and adds:
    - Order placement with retry logic
    - Order status tracking
    - Duplicate order prevention
    - Partial fill handling
    - Slippage checks
    - Idempotency keys
    """

    def __init__(
        self,
        broker: BaseBroker,
        risk_manager: RiskManager,
        config: StrategySchema,
        notifier=None,
        dry_run: bool = False,
        state=None,
    ):
        """
        Initialize order manager.

        Args:
            broker: Broker instance for order execution
            risk_manager: Risk manager for limit checks
            config: Strategy configuration
            notifier: Telegram notifier (optional)
            dry_run: If True, log orders without executing
            state: BotState instance for durable submission-intent tracking
                (see execute_signal). Optional for backward compatibility
                (tests, replay mode) - when None, falls back to the old
                in-process-only idempotency key with no restart recovery.
        """
        self.broker = broker
        self.risk = risk_manager
        self.config = config
        self.notifier = notifier
        self.dry_run = dry_run
        self.state = state

        # Order tracking
        # Broker-confirmed fill deltas booked by this manager (for logs/tests).
        self.fill_events: List[Dict[str, Any]] = []
        self._fill_lock = (
            risk_manager.accounting_lock
            if isinstance(risk_manager, RiskManager)
            else Lock()
        )
        # Held from the open-order check until the new intent exists. The
        # Telegram thread (/close_all) and the trading loop could otherwise
        # both see no open order and both sell the position.
        self._decision_lock = RLock()
        self.order_history: List[Dict[str, Any]] = []  # All orders placed today
        self.pending_orders: Dict[str, str] = {}  # {ticker: order_id}
        # O(1) duplicate-check index: (ticker, side) → most recent order record
        self._recent_order_index: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._alerted_at: Dict[str, datetime] = {}

        logger.info(
            f"OrderManager initialized | "
            f"Strategy: {config.strategy.name} | "
            f"Ticker: {config.ticker} | "
            f"OrderType: {config.execution.order_type} | "
            f"DryRun: {dry_run}"
        )

    def execute_signal(
        self,
        ticker: str,
        signal: Dict[str, Any],
        current_price: float,
        account_equity: float,
        current_positions_count: int,
        total_portfolio_positions: int,
        current_bar: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Execute a BUY or SELL signal.

        Args:
            ticker: Ticker symbol
            signal: Signal dict from signal engine
            current_price: Current market price
            account_equity: Total account equity, refreshed for BUYs when
                this decision's reconciliation books a fill
            current_positions_count: Current open positions for this strategy
            total_portfolio_positions: Total positions across all strategies
            current_bar: Current bar index (for cooldown)

        Returns:
            {
                "status": "success" | "blocked" | "error",
                "reason": "...",
                "retryable_before_submission": True (nothing was sent),
                "nothing_held": True (SELL with no broker position),
                "order_id": "..." (if success),
                "filled_qty": int,
                "filled_price": float,
                "slippage_pct": float (if success)
            }
        """
        with self._decision_lock:
            prepared = self._prepare_signal_order(
                ticker,
                signal,
                current_price,
                account_equity,
                current_positions_count,
                total_portfolio_positions,
                current_bar,
            )
        if isinstance(prepared, dict):
            return prepared
        return self._send_signal_order(ticker, signal, current_price, *prepared)

    def _prepare_signal_order(
        self,
        ticker: str,
        signal: Dict[str, Any],
        current_price: float,
        account_equity: float,
        current_positions_count: int,
        total_portfolio_positions: int,
        current_bar,
    ):
        """Every check before an order goes out, ending with a durable intent.

        Returns the result dict when no order should be sent, otherwise
        (action, qty, decision bar, intent, client_order_id).
        """
        signal_action = signal.get("signal", "HOLD")

        if signal_action not in ["BUY", "SELL"]:
            logger.debug(f"Ignoring non-actionable signal: {signal_action}")
            return {
                "status": "blocked",
                "reason": f"Non-actionable signal: {signal_action}",
            }

        # 1. RISK CHECK
        risk_inputs = dict(
            ticker=ticker,
            signal=signal_action,
            account_equity=account_equity,
            current_positions_count=current_positions_count,
            total_portfolio_positions=total_portfolio_positions,
            current_bar=current_bar,
        )
        can_trade, reason = self.risk.can_trade(**risk_inputs)

        if not can_trade:
            logger.info(f"Signal BLOCKED for {ticker}: {reason}")
            return {"status": "blocked", "reason": reason}

        # 2. DUPLICATE ORDER CHECK (same-process, same-decision burst guard)
        recent_order = self._check_recent_order(ticker, signal_action)
        if recent_order:
            logger.warning(
                f"Duplicate order prevented: {ticker} {signal_action} - "
                f"already placed order {recent_order['order_id']} "
                f"at {recent_order['timestamp']}"
            )
            return {
                "status": "blocked",
                "reason": f"Duplicate prevention: order placed {recent_order['age_seconds']:.0f}s ago",
            }

        # 3. IN-FLIGHT CHECK. Bring every open intent for this ticker up to
        # date with the broker first (applying any fills that happened since
        # the last sync). An intent still open afterwards is a genuinely
        # live or unresolved order - never a reason to report a NEW decision
        # as "already done" (the pre-2026-10 behaviour, which silently
        # swallowed a later legitimate BUY by returning an old filled
        # order as a "recovered" success).
        if self.state is not None and not self.dry_run:
            fill_count = len(self.fill_events)
            self.sync_open_intents()
            still_open = [
                i for i in self.state.list_open_intents() if i["ticker"] == ticker
            ]
            if still_open:
                desc = ", ".join(
                    f"{i['side']} {i['intent_id'][:8]} ({i['status']})"
                    for i in still_open
                )
                reason = (
                    f"Order in flight/unresolved for {ticker}: {desc} - no new "
                    f"{signal_action} until it resolves"
                )
                logger.warning(reason)
                return {"status": "blocked", "reason": reason}

            # Reconciliation can book fills that change entry eligibility.
            if signal_action == "BUY":
                if len(self.fill_events) != fill_count:
                    try:
                        account_equity = self.broker.get_account().equity
                        if not isfinite(account_equity) or account_equity <= 0:
                            raise ValueError(
                                f"Invalid account equity: {account_equity}"
                            )
                    except Exception as e:
                        logger.error(f"Could not refresh equity for BUY {ticker}: {e}")
                        return {
                            "status": "error",
                            "reason": f"Equity refresh failed: {e}",
                            "retryable_before_submission": True,
                        }
                    risk_inputs["account_equity"] = account_equity

                # The main loop's precheck can predate a fill booked above.
                # Reapply its configured portfolio limit using the same
                # GlobalRiskManager, which retains the day's starting equity.
                global_risk = getattr(self.risk, "global_risk", None)
                if isinstance(global_risk, GlobalRiskManager):
                    global_allowed, global_reason = global_risk.check_global_daily_loss(
                        account_equity=account_equity,
                        max_daily_loss_pct=self.config.risk.max_daily_loss_pct,
                    )
                else:
                    global_allowed, global_reason = True, "OK"

                can_trade, reason = self.risk.can_trade(**risk_inputs)
                if can_trade and not global_allowed:
                    can_trade, reason = False, global_reason
                if not can_trade:
                    logger.info(f"Signal BLOCKED for {ticker}: {reason}")
                    return {"status": "blocked", "reason": reason}

        # 4. POSITION + SIZE. SELL sells exactly the broker-confirmed held
        # quantity (never a computed size - that could open a short). BUY is
        # sized against the CUMULATIVE cap: existing position value counts.
        try:
            if signal_action == "SELL":
                held = self._qty_to_sell(ticker)
            else:
                position = self.broker.get_position(ticker)
                held = position.qty if position is not None else 0
        except Exception as e:
            logger.error(f"Could not fetch position for {signal_action} {ticker}: {e}")
            return {
                "status": "error",
                "reason": f"Position lookup failed: {e}",
                "retryable_before_submission": True,
            }
        if held is None:
            return {
                "status": "blocked",
                "reason": "position not settled after the last fill",
            }
        held_qty = float(held)

        if signal_action == "SELL":
            if held_qty <= 0:
                logger.info(
                    f"SELL signal for {ticker} with no open position - skipping "
                    f"(would open a short)"
                )
                return {
                    "status": "blocked",
                    "reason": "SELL signal with no open position",
                    "nothing_held": True,
                }
            qty = held_qty
        else:
            qty = self.risk.calculate_position_size(
                ticker=ticker,
                signal=signal_action,
                current_price=current_price,
                account_equity=account_equity,
                existing_position_value=max(held_qty, 0.0) * current_price,
            )

        if qty == 0:
            return {
                "status": "blocked",
                "reason": "Position size = 0 (below min or cumulative cap reached)",
            }

        bar_ts = None
        if (
            current_bar is not None
            and hasattr(current_bar, "__len__")
            and len(current_bar)
        ):
            bar_ts = current_bar[-1]

        # 5. DRY RUN CHECK - no broker call, no intent, no ledger change.
        if self.dry_run:
            dry_run_key = self._generate_idempotency_key(
                ticker, signal_action.lower(), datetime.now(ET)
            )
            logger.info(
                f"[DRY RUN] Would execute: {signal_action} {qty} {ticker} @ ${current_price:.2f} | "
                f"Reason: {signal.get('reason', 'N/A')}"
            )
            return {
                "status": "success",
                "order_status": "dry_run",
                "order_id": f"DRY_RUN_{dry_run_key}",
                "requested_qty": qty,
                "filled_qty": qty,
                "filled_price": current_price,
                "slippage_pct": 0.0,
            }

        # 6. SUBMISSION INTENT: durably recorded BEFORE any broker call, then
        # moved to "submitting" (also persisted) immediately before sending.
        # "prepared" on disk therefore proves the order was never sent.
        intent = None
        if self.state is not None:
            intent = self.state.create_submission_intent(
                ticker=ticker,
                side=signal_action,
                qty=qty,
                order_type=self.config.execution.order_type,
                strategy_name=self.config.strategy.name,
                decision_price=current_price,
                decision_bar_ts=(str(bar_ts) if bar_ts is not None else None),
                signal_reason=signal.get("reason"),
            )
            client_order_id = intent["client_order_id"]
            if (
                self.state.update_submission_intent(
                    intent["intent_id"], status=INTENT_SUBMITTING
                )
                is False
            ):
                unsaved = f"Order state for {ticker} could not be saved to disk"
                if signal_action == "BUY":
                    # A crash now would forget the order and the next start
                    # could buy again. Exits still go out.
                    self.state.update_submission_intent(
                        intent["intent_id"], status=INTENT_REJECTED, last_error=unsaved
                    )
                    logger.error(f"BUY not sent: {unsaved}")
                    if self.notifier:
                        self.notifier.send_error_alert(f"❌ BUY not sent. {unsaved}")
                    return {
                        "status": "error",
                        "reason": unsaved,
                        "retryable_before_submission": True,
                    }
                logger.error(f"{unsaved}; sending the exit anyway")
        else:
            # No durable state wired (tests, replay mode) - best-effort
            # timestamp-based key only; no restart recovery possible.
            client_order_id = self._generate_idempotency_key(
                ticker, signal_action.lower(), datetime.now(ET)
            )

        # Counts toward max_trades_per_day and starts the cooldown - for
        # every order actually attempted, BUY or SELL.
        self.risk.record_order_submitted(ticker, bar_ts)
        return signal_action, qty, bar_ts, intent, client_order_id

    def _send_signal_order(
        self,
        ticker: str,
        signal: Dict[str, Any],
        current_price: float,
        signal_action: str,
        qty: float,
        bar_ts,
        intent: Optional[Dict[str, Any]],
        client_order_id: str,
    ) -> Dict[str, Any]:
        """Send the order recorded by _prepare_signal_order and book the answer."""
        logger.info(f"Using client_order_id: {client_order_id}")

        # 7. ORDER TYPE SELECTION & PLACEMENT WITH RETRY
        order_type = self.config.execution.order_type
        # Set once the broker has returned the order. An exception after this
        # point is a local bookkeeping/notification failure, never a broker
        # rejection: the order is live and must stay open for reconciliation.
        accepted_order_id = None

        try:
            if order_type == "market":
                result = self._place_with_retry(
                    lambda: self.broker.place_market_order(
                        symbol=ticker,
                        qty=qty,
                        side=signal_action.lower(),
                        client_order_id=client_order_id,
                    ),
                    ticker=ticker,
                    max_retries=3,
                    client_order_id=client_order_id,
                    retry_refused=signal_action == "SELL",
                )
            else:  # limit
                limit_price = self._calculate_limit_price(
                    current_price, signal_action, self.config.execution.limit_offset_pct
                )
                result = self._place_with_retry(
                    lambda: self.broker.place_limit_order(
                        symbol=ticker,
                        qty=qty,
                        side=signal_action.lower(),
                        limit_price=limit_price,
                        client_order_id=client_order_id,
                    ),
                    ticker=ticker,
                    max_retries=3,
                    client_order_id=client_order_id,
                    retry_refused=signal_action == "SELL",
                )

            accepted_order_id = result.id
            self.risk.record_api_call(f"place_{order_type}_order")

            order_id = result.id
            raw_status = getattr(result, "status", None)
            mapped = _map_broker_order_status(raw_status)

            confirmed_qty = float(result.filled_qty) if result.filled_qty else 0.0
            confirmed_price = (
                float(result.filled_avg_price) if result.filled_avg_price else None
            )

            if self.state is not None and intent is not None:
                self._apply_order_progress(intent, result)
                current = self._publish_submit_status(
                    intent,
                    mapped,
                    broker_order_id=order_id,
                    reported_qty=confirmed_qty,
                    last_error=(
                        f"unrecognized broker status: {raw_status}"
                        if mapped is None
                        else None
                    ),
                )
                if current is not None:
                    mapped, confirmed_qty, confirmed_price = self._booked_outcome(
                        current
                    )

            slippage_pct = None
            if confirmed_qty > 0 and confirmed_price:
                slippage_pct = (
                    abs(confirmed_price - current_price) / current_price * 100
                )
                if slippage_pct > 1.0:
                    logger.warning(
                        f"HIGH SLIPPAGE on {ticker}: decision ${current_price:.2f}, "
                        f"fill ${confirmed_price:.2f} ({slippage_pct:.2f}%)"
                    )
                    if self.notifier:
                        self.notifier.send_alert(
                            f"⚠️ High slippage: {ticker} {signal_action} "
                            f"({slippage_pct:.1f}% slippage)"
                        )

            if mapped == INTENT_PARTIALLY_FILLED or (0 < confirmed_qty < qty):
                logger.warning(
                    f"PARTIAL FILL: {ticker} {signal_action} - requested {qty}, "
                    f"broker-confirmed {confirmed_qty} so far"
                )
                if self.notifier:
                    self.notifier.send_alert(
                        f"📊 Partial fill: {ticker} {confirmed_qty}/{qty} shares filled"
                    )

            _order_record = {
                "ticker": ticker,
                "side": signal_action,
                "qty": qty,
                "filled_qty": confirmed_qty,
                "price": confirmed_price,
                "order_id": order_id,
                "timestamp": datetime.now(ET),
                "signal_reason": signal.get("reason", "N/A"),
                "bar": str(bar_ts) if bar_ts is not None else None,
                "status": mapped or "uncertain",
            }
            self.order_history.append(_order_record)
            self._recent_order_index[(ticker, signal_action)] = _order_record

            logger.info(
                f"ORDER SUBMITTED: {signal_action} {qty} {ticker} (order_id: {order_id}) "
                f"| status={mapped or 'uncertain'} | confirmed filled {confirmed_qty}"
            )

            return {
                "status": "success",
                "order_status": mapped or "uncertain",
                "order_id": order_id,
                "requested_qty": qty,
                "filled_qty": confirmed_qty,
                "filled_price": confirmed_price,
                "slippage_pct": slippage_pct,
            }

        except Exception as e:
            if (
                accepted_order_id is not None
                and self.state is not None
                and intent is not None
            ):
                with self._fill_lock:
                    current = (
                        self.state.get_submission_intent(intent["intent_id"]) or {}
                    )
                    fields = {
                        "broker_order_id": accepted_order_id,
                        "last_error": str(e),
                    }
                    if current.get("status") in (INTENT_PREPARED, INTENT_SUBMITTING):
                        fields["status"] = INTENT_SUBMITTED
                    self.state.update_submission_intent(intent["intent_id"], **fields)
                logger.error(
                    f"Post-submission error for {ticker} {signal_action} (order "
                    f"{accepted_order_id} is live; left open for reconciliation): {e}",
                    exc_info=True,
                )
                return {
                    "status": "success",
                    "order_status": fields.get("status", current.get("status")),
                    "order_id": accepted_order_id,
                    "requested_qty": qty,
                    "reason": f"post-submission error: {e}",
                }
            if self.state is not None and intent is not None:
                rejected = self._is_definite_rejection(e)
                current = self._publish_submit_status(
                    intent,
                    INTENT_REJECTED if rejected else INTENT_UNCERTAIN,
                    last_error=str(e),
                )
                if current is not None:
                    mapped, confirmed_qty, confirmed_price = self._booked_outcome(
                        current
                    )
                    logger.info(
                        f"Submission exception for {ticker} {signal_action}; "
                        f"preserved reconciled status {mapped}: {e}"
                    )
                    return {
                        "status": "success",
                        "order_status": mapped,
                        "order_id": current["broker_order_id"],
                        "requested_qty": qty,
                        "filled_qty": confirmed_qty,
                        "filled_price": confirmed_price,
                        "slippage_pct": (
                            abs(confirmed_price - current_price) / current_price * 100
                            if confirmed_price is not None
                            else None
                        ),
                    }
                if rejected:
                    logger.error(
                        f"ORDER FAILED (rejected): {ticker} {signal_action} - {e}"
                    )
                else:
                    # The broker outcome is unknown. Sync will resolve or abandon
                    # this intent once the broker can be reached.
                    logger.error(
                        f"ORDER OUTCOME UNCERTAIN (quarantined): {ticker} "
                        f"{signal_action} - {e}",
                        exc_info=True,
                    )
            else:
                logger.error(
                    f"ORDER FAILED: {ticker} {signal_action} - {e}", exc_info=True
                )
            if self.notifier:
                self.notifier.send_error_alert(
                    f"❌ Order failed: {ticker} {signal_action} - {str(e)}"
                )
            return {"status": "error", "reason": str(e)}

    # ------------------------------------------------------------------
    # Broker-confirmed fill lifecycle (2026-10 repair)
    # ------------------------------------------------------------------

    def _retain_unbooked_terminal_fill(
        self,
        current: Dict[str, Any],
        mapped: Optional[str],
        reported_qty: Decimal,
        broker_order_id: Optional[str],
    ) -> Optional[str]:
        """Under the fill lock, keep an intent open while terminal fills are unbooked."""
        applied_qty = _to_decimal(current.get("filled_qty_applied"))
        terminal_qty = _to_decimal(current.get("terminal_filled_qty_seen"))
        if mapped in TERMINAL_INTENT_STATUSES:
            terminal_qty = max(terminal_qty, reported_qty)
        if terminal_qty <= applied_qty + QTY_TOLERANCE:
            return None

        detail = (
            f"terminal broker report shows {terminal_qty} filled but only "
            f"{applied_qty} is booked"
        )
        if broker_order_id is not None:
            # Remember the newer cumulative quantity across restarts. An older
            # report can match the ledger cursor while this fill is still unpriced.
            self.state.update_submission_intent(
                current["intent_id"],
                status=INTENT_UNCERTAIN,
                broker_order_id=broker_order_id,
                terminal_filled_qty_seen=float(terminal_qty),
                not_found_since=None,
                last_error=detail,
            )
        return detail

    def _publish_submit_status(
        self,
        intent: Dict[str, Any],
        mapped: Optional[str],
        *,
        broker_order_id: Optional[str] = None,
        reported_qty: Optional[float] = None,
        last_error: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Persist a submit outcome unless reconciliation already superseded it."""
        intent_id = intent["intent_id"]
        with self._fill_lock:
            current = self.state.get_submission_intent(intent_id)
            if current is not None:
                status = current["status"]
                applied_qty = _to_decimal(current.get("filled_qty_applied"))
                if status in TERMINAL_INTENT_STATUSES and (
                    status != INTENT_ABANDONED or reported_qty is None
                ):
                    return current
                if self._retain_unbooked_terminal_fill(
                    current, mapped, _to_decimal(reported_qty), broker_order_id
                ):
                    return self.state.get_submission_intent(intent_id)
                if (
                    status == INTENT_UNCERTAIN
                    and current["side"] == "CLOSE"
                    and applied_qty > 0
                    and _qty_equal(applied_qty, current["qty"])
                ):
                    # The reconciler may have quarantined a completed close
                    # that disagrees with the broker's current position.
                    return current
                if reported_qty is None:
                    # A lost response is weaker evidence than a broker order
                    # already observed by reconciliation.
                    if current.get("broker_order_id") and status in (
                        INTENT_SUBMITTED,
                        INTENT_PARTIALLY_FILLED,
                    ):
                        return current
                elif (
                    _to_decimal(reported_qty) + QTY_TOLERANCE < applied_qty
                    or status == INTENT_PARTIALLY_FILLED
                    and mapped in (INTENT_SUBMITTED, None)
                ):
                    return current

            fields = {"status": mapped or INTENT_UNCERTAIN}
            if broker_order_id is not None:
                fields["broker_order_id"] = broker_order_id
            if last_error is not None:
                fields["last_error"] = last_error
            self.state.update_submission_intent(intent_id, **fields)
            return None

    @staticmethod
    def _booked_outcome(intent: Dict[str, Any]) -> Tuple[str, float, Optional[float]]:
        status = intent["status"]
        qty = _to_decimal(intent.get("filled_qty_applied"))
        value = _to_decimal(intent.get("filled_value_applied"))
        if intent["side"] == "CLOSE":
            if status == INTENT_RECONCILED and _qty_equal(qty, intent["qty"]):
                status = INTENT_FILLED
            elif status == INTENT_FILLED:
                # The broker order is filled but the close reconciler may
                # still be checking whether the position is flat.
                status = INTENT_UNCERTAIN
        return status, float(qty), float(value / qty) if qty > 0 else None

    def _apply_order_progress(self, intent: Dict[str, Any], order) -> Optional[Dict]:
        """Apply any NEW broker-confirmed fill on `order` to the ledger and
        risk counters exactly once (see BotState.apply_intent_fill_progress).
        Every path that observes a broker order - submit response, periodic
        sync, startup reconciliation, close reconciliation - goes through
        here, so a fill is booked once no matter how often it is seen."""
        if self.state is None or order is None:
            return None
        filled = getattr(order, "filled_qty", None)
        price = getattr(order, "filled_avg_price", None)
        if not filled or not price:
            return None
        # Serialize publication and adoption against other risk-counter
        # writers, including submissions and the trading-day reset.
        with self._fill_lock:
            fill = self.state.apply_intent_fill_progress(
                intent["intent_id"],
                filled,
                price,
                commission=float(self.config.risk.commission_per_trade or 0.0),
                loss_limit=getattr(self.risk, "max_consecutive_losses", None),
            )
            if fill is None:
                return None
            # A manager can follow up the order of a ticker without a strategy;
            # its result must not replace the counters of its own ticker.
            if fill["ticker"] == self.config.ticker:
                self.risk.record_fill_result(fill)
        # Global stats count completed round trips, not individual fill reports.
        if fill.get("round_trip_closed"):
            self._alerted_at.clear()  # problems of the next position are new ones
        if self.risk.global_risk is not None and fill.get("round_trip_closed"):
            self.risk.global_risk.record_trade(
                strategy_name=self.config.strategy.name,
                pnl=fill.get("round_trip_pnl") or 0.0,
            )
        ticker = fill["ticker"]
        self.fill_events.append(fill)
        if self.notifier:
            try:
                self.notifier.send_trade_notification(
                    ticker=ticker,
                    side=fill["side"] if fill["side"] != "CLOSE" else "SELL",
                    qty=fill["delta_qty"],
                    price=fill["delta_price"],
                    reason=(
                        f"{intent.get('signal_reason') or 'order'} - confirmed by "
                        f"the broker (intent {intent['intent_id'][:8]})"
                    ),
                )
            except Exception as e:  # notifications must never break booking
                logger.warning(f"Fill notification failed: {e}")
        return fill

    def _settle_working_orders_before_close(
        self, ticker: str, reason: str
    ) -> Optional[Dict[str, Any]]:
        """A protective close must not race a strategy order that is still
        working at the broker. A working SELL already reduces the position,
        so no second sell is sent, but a limit SELL may never fill and is
        cancelled first. A working entry BUY is cancelled first
        (its partial fill is kept and booked); closing while it can still
        fill would leave the CLOSE "filled but not flat" and quarantine the
        ticker. Returns "pending" for a working order, "blocked" when a
        previously confirmed order cannot be reconciled, or None when the
        close may proceed. An uncertain intent the broker still does not
        know does not hold the close back."""
        live = (INTENT_SUBMITTING, INTENT_SUBMITTED, INTENT_PARTIALLY_FILLED)

        def could_be_working(intent: Dict[str, Any]) -> bool:
            return intent["status"] in live or (
                intent["status"] == INTENT_UNCERTAIN
                and _has_confirmed_broker_order(intent)
            )

        def working(side: str) -> Optional[Dict[str, Any]]:
            intent = self.state.get_open_intent(ticker, side)
            if intent is None:
                return None
            if intent["status"] == INTENT_SUBMITTING:
                return intent
            # An order whose answer was lost may be working after all: ask.
            if not (could_be_working(intent) or intent["status"] == INTENT_UNCERTAIN):
                return None
            self._reconcile_intent(intent)
            intent = self.state.get_open_intent(ticker, side)
            return intent if intent and could_be_working(intent) else None

        sell = working("SELL")
        # While another thread is still sending the order there is nothing to
        # cancel yet, and looking for it would only mark it as lost.
        if (
            sell is not None
            and sell.get("order_type") == "limit"
            and sell["status"] != INTENT_SUBMITTING
        ):
            self._cancel_working_order(sell, f"protective close: {reason}")
            for attempt in range(3):
                sell = self.state.get_submission_intent(sell["intent_id"])
                if attempt == 2 or not could_be_working(sell):
                    break
                time.sleep(1)  # the cancellation can take a moment
                self._reconcile_intent(sell)
            if sell["status"] in TERMINAL_INTENT_STATUSES:
                # Close only what the order left, and only once the broker's
                # position agrees; otherwise the next check does it.
                left = _to_decimal(sell["qty"]) - _to_decimal(
                    sell.get("filled_qty_applied")
                )
                try:
                    if left > QTY_TOLERANCE and _qty_equal(
                        self._held_qty(ticker, expected=left), left
                    ):
                        sell = None
                except Exception as e:
                    logger.error(f"Could not confirm the {ticker} position: {e}")
                if sell is not None and left > QTY_TOLERANCE:
                    detail = (
                        "the strategy's limit sell is cancelled, but the position "
                        "is not confirmed yet; no sell order is working"
                    )
                    logger.warning(f"Close for {ticker} blocked: {detail} ({reason})")
                    return {
                        "status": "blocked",
                        "order_id": sell.get("broker_order_id"),
                        "reason": f"{reason} ({detail})",
                        "fill_status": sell["status"],
                    }
        initial_buy = working("BUY") if sell is None else None
        unresolved = sell or initial_buy
        if unresolved is not None and unresolved["status"] == INTENT_UNCERTAIN:
            detail = f"previously confirmed strategy {unresolved['side']} needs reconciliation"
            logger.warning(f"Close for {ticker} blocked: {detail} ({reason})")
            return {
                "status": "blocked",
                "order_id": unresolved.get("broker_order_id"),
                "reason": f"{reason} ({detail})",
                "fill_status": INTENT_UNCERTAIN,
            }
        if sell is not None:
            logger.info(
                f"Close for {ticker} deferred: strategy SELL "
                f"{sell.get('broker_order_id')} is still working ({reason})"
            )
            return {
                "status": "pending",
                "order_id": sell.get("broker_order_id"),
                "reason": f"{reason} (strategy SELL already working)",
                "filled_price": None,
                "filled_qty": None,
                "fill_status": sell["status"],
            }
        if initial_buy is not None:
            self.cancel_open_entry_orders(f"protective close: {reason}")
            buy = working("BUY")
            if buy is None:
                open_buy = self.state.get_open_intent(ticker, "BUY")
                if open_buy and open_buy.get("intent_id") == initial_buy.get(
                    "intent_id"
                ):
                    buy = open_buy
            if buy is not None:
                now = datetime.now(ET)
                last = buy.get("close_waiting_last")
                waiting = {"close_waiting_last": now.isoformat()}
                # Exits are tried every few minutes. After a longer break the
                # price had recovered, and this is a new sale.
                if (
                    not last
                    or (now - datetime.fromisoformat(last)).total_seconds() > 1800
                ):
                    waiting["close_waiting_since"] = now.isoformat()
                self.state.update_submission_intent(buy["intent_id"], **waiting)
                logger.warning(
                    f"Close for {ticker} deferred until entry order "
                    f"{buy.get('broker_order_id')} is cancelled ({reason})"
                )
                return {
                    "status": "pending",
                    "order_id": buy.get("broker_order_id"),
                    "reason": f"{reason} (waiting for entry order to cancel)",
                    "filled_price": None,
                    "filled_qty": None,
                    "fill_status": buy["status"],
                }
        return None

    def has_open_entry_order(self) -> bool:
        """True while a BUY of this strategy may still fill."""
        if self.state is None or self.dry_run:
            return False
        return any(
            i["ticker"] == self.config.ticker and i["side"] == "BUY"
            for i in self.state.list_open_intents()
        )

    def cancel_open_entry_orders(self, reason: str) -> int:
        """Cancel BUY orders still working at the broker (pause policy: a
        paused bot takes on no new exposure). Exit/close orders are never
        cancelled here. Any partial fill already executed is kept and
        booked by the following reconciliation. Returns orders cancelled."""
        if self.state is None or self.dry_run:
            return 0
        n = 0
        for intent in self.state.list_open_intents():
            if intent["ticker"] != self.config.ticker or intent["side"] != "BUY":
                continue
            if intent["status"] not in (
                INTENT_SUBMITTING,
                INTENT_SUBMITTED,
                INTENT_PARTIALLY_FILLED,
            ):
                continue
            n += self._cancel_working_order(intent, reason)
        return n

    def _cancel_working_order(self, intent: Dict[str, Any], reason: str) -> bool:
        """Cancel one order at the broker and book what it filled until then.
        True when the broker accepted the cancellation."""
        order_id = intent.get("broker_order_id")
        if not order_id and intent["status"] == INTENT_SUBMITTING:
            self._reconcile_intent(intent)
            fresh = self.state.get_submission_intent(intent["intent_id"])
            order_id = fresh.get("broker_order_id") if fresh else None
        if not order_id:
            return False
        cancelled = False
        try:
            self.broker.cancel_order(str(order_id))
            cancelled = True
            logger.warning(
                f"Cancelled open {intent['side']} order {order_id} for "
                f"{intent['ticker']} ({reason})"
            )
        except Exception as e:
            logger.error(f"Could not cancel {intent['side']} order {order_id}: {e}")
        self._reconcile_intent(self.state.get_submission_intent(intent["intent_id"]))
        return cancelled

    def _held_qty(self, ticker: str, expected: Decimal) -> Decimal:
        """Quantity the broker reports as held. An answer other than `expected`
        is asked for again: the position can lag behind the order."""
        qty = Decimal("0")
        for attempt in range(3):
            if attempt:
                time.sleep(1)
            position = self.broker.get_position(ticker)
            qty = _to_decimal(position.qty) if position is not None else Decimal("0")
            if _qty_equal(qty, expected):
                break
        return qty

    def _qty_to_sell(self, ticker: str) -> Optional[Decimal]:
        """The held quantity to size a sell from, or None while it is unclear.

        Right after a fill the broker can still report the old position. Selling
        that would sell the same shares twice."""
        position = self.broker.get_position(ticker)
        qty = _to_decimal(position.qty) if position is not None else Decimal("0")
        if self.state is None:
            return qty
        now = datetime.now(ET)
        if not any(
            i["ticker"] == ticker
            and i.get("filled_qty_applied")
            and (now - datetime.fromisoformat(i["updated_at"])).total_seconds()
            < POSITION_SETTLE_S
            for i in self.state.list_all_intents()
        ):
            return qty
        ledger = self.state.get_open_positions().get(ticker) or {}
        expected = _to_decimal(ledger.get("qty"))
        if not _qty_equal(qty, expected):
            qty = self._held_qty(ticker, expected)
        if _qty_equal(qty, expected):
            return qty
        logger.warning(
            f"{ticker}: Alpaca reports {qty} shares, {expected} expected after the "
            f"last fill. Not selling until that is clear."
        )
        return None

    def alert_due(self, key: str) -> bool:
        """False when `key` had an alert within the last hour. Exits are repeated
        every few minutes for as long as they fail."""
        now = datetime.now(ET)
        last = self._alerted_at.get(key)
        if last is not None and (now - last).total_seconds() < 3600:
            return False
        self._alerted_at[key] = now
        return True

    def _alert_stuck_close(
        self, intent: Dict[str, Any], detail: str, remedy: str
    ) -> None:
        """Tell the operator, once per `detail`, that a ticker is locked."""
        if self.notifier is None or intent.get("alerted") == detail:
            return
        self.state.update_submission_intent(intent["intent_id"], alerted=detail)
        self.alert_due(f"unsold {intent['ticker']}")  # not a second one from there
        self.notifier.send_error_alert(
            f"⛔ {intent['ticker']} is locked: {detail}. No order is sent for it, "
            f"its stop-loss included. Check the position at Alpaca. {remedy}"
        )

    def _report_unsold(self, ticker: str, reason: str, result: Dict[str, Any]) -> None:
        """Tell the operator, hourly, about a position that should have been
        sold minutes ago. Nothing else protects it in the meantime."""
        status = result["status"]
        if (
            self.notifier is None
            or self.state is None
            or status not in ("blocked", "pending", "partial")
        ):
            return
        now = datetime.now(ET)
        # An entry order can be old; what counts is how long the sale waits for it.
        since = [
            (
                i["created_at"]
                if i["side"] != "BUY" or status == "blocked"
                else i.get("close_waiting_since")
            )
            for i in self.state.list_open_intents()
            if i["ticker"] == ticker
        ]
        ages = [
            (now - datetime.fromisoformat(t)).total_seconds() for t in since if t
        ]
        if max(ages, default=0) < UNSOLD_ALERT_S:
            return
        if self.alert_due(f"unsold {ticker}"):
            self.notifier.send_error_alert(
                f"⛔ {ticker}: the position is not sold yet, although it should be "
                f"({reason}). For {max(ages) / 60:.0f} minutes an earlier order is "
                f"{result.get('fill_status') or status}, and no other sell is sent. "
                f"Check the order and the position at Alpaca."
            )

    def sync_open_intents(self, ticker: Optional[str] = None) -> List[Dict[str, Any]]:
        """Reconcile every open intent for this manager's ticker (or another
        `ticker`, which has no manager of its own) against the broker: book new fills, move finished orders to their terminal
        status, abandon never-sent/never-seen ones. Called every main-loop
        iteration, at startup, and before any new order decision. Returns
        the per-intent reconciliation results (for logs/tests)."""
        if self.state is None or self.dry_run:
            return []
        results = []
        for intent in self.state.list_open_intents():
            if intent["ticker"] != (ticker or self.config.ticker):
                continue
            try:
                if intent["side"] == "CLOSE":
                    # The order is finished before its remainder is confirmed.
                    # No other thread may size a sell in between.
                    with self._decision_lock:
                        res = self._reconcile_open_close_intent(intent)
                else:
                    res = self._reconcile_intent(intent)
            except Exception as e:
                logger.error(f"Intent sync failed for {intent['intent_id']}: {e}")
                continue
            results.append({"intent_id": intent["intent_id"], **res})
        return results

    def _is_definite_rejection(self, e: Exception) -> bool:
        """True if `e` represents a definite pre-acceptance rejection (Alpaca
        never created an order for this client_order_id) rather than a
        network/5xx/429/ambiguous-409 case where the broker's true state is
        unknown.

        ValueError/RuntimeError are raised explicitly inside
        _place_with_retry's classify() for 403 (insufficient buying power)
        and the two guarded 422 sub-cases (market closed, invalid symbol) -
        all pre-acceptance rejections. A 422 that reaches here as an
        AlpacaAPIError/OrderError (the "other 422" FATAL branch: bad
        qty/params) is also a definite rejection. Everything else
        (unresolved 409, 5xx/429 after retries exhausted, bare network
        errors) is ambiguous.
        """
        if isinstance(e, (ValueError, RuntimeError)):
            return True
        if isinstance(e, (AlpacaAPIError, OrderError)):
            return e.status_code == 422
        return False

    def _reconcile_intent(self, intent: Dict[str, Any]) -> Dict[str, Any]:
        """Reconcile one non-terminal submission intent against the broker.

        Books any new broker-confirmed fill (once - see
        _apply_order_progress) BEFORE updating the intent's status, so a
        terminal status can never be recorded without its fills.

        Returns a dict with an "action" key:
            "filled"     - broker reports the order fully filled (terminal).
            "in_flight"  - order live at the broker (new/accepted/partially
                           filled); includes the broker order and effective
                           status and cumulative fill for reporting.
            "terminal"   - rejected/cancelled/expired (any partial fill
                           before that has been booked); "order" holds it.
            "abandoned"  - the order never reached the broker ("prepared"
                           at reconciliation time), or a never-confirmed order
                           still cannot be found after the uncertainty grace
                           period. Its expired decision is never resubmitted.
            "quarantine" - outcome unknown (lookup failed, confirmed order
                           missing, unconfirmed order within grace, or
                           unrecognized or contradictory status). No new order
                           while it remains unresolved.
            "superseded" - another reconciliation finalized this intent.
        """
        intent_id = intent["intent_id"]
        client_order_id = intent["client_order_id"]

        lookup_error = None
        try:
            broker_order = self.broker.get_order_by_client_id(client_order_id)
        except Exception as exc:
            broker_order = None
            lookup_error = exc

        if broker_order is None:
            # A concurrent reconciliation may have settled the intent while
            # the broker lookup was in flight. Check and update under the
            # same lock as successful broker observations.
            with self._fill_lock:
                current = self.state.get_submission_intent(intent_id)
                if current is None or current["status"] in TERMINAL_INTENT_STATUSES:
                    return {"action": "superseded", "detail": "intent no longer open"}

                if lookup_error is not None:
                    logger.warning(
                        f"Reconciliation: broker lookup failed for intent {intent_id} "
                        f"({client_order_id}): {lookup_error}. Quarantining - not safe to "
                        f"retry or treat as failed."
                    )
                    if current["status"] != INTENT_UNCERTAIN:
                        self.state.update_submission_intent(
                            intent_id,
                            status=INTENT_UNCERTAIN,
                            last_error=str(lookup_error),
                        )
                    return {
                        "action": "quarantine",
                        "detail": f"broker lookup unavailable: {lookup_error}",
                        "lookup_failed": True,
                    }

                if current.get("is_quarantine") or str(
                    current.get("last_error") or ""
                ).startswith("post-cancellation position"):
                    # The last_error prefix covers discrepancy quarantines persisted
                    # before the is_quarantine flag existed.
                    return {
                        "action": "quarantine",
                        "detail": "discrepancy quarantine intent (requires operator resolution)",
                    }

                if current["status"] == INTENT_PREPARED:
                    # Persisted before "submitting" was written, so it was never
                    # sent. Abandon - a stale decision must not be replayed.
                    self.state.update_submission_intent(
                        intent_id,
                        status=INTENT_ABANDONED,
                        last_error="never submitted (prepared at reconciliation)",
                    )
                    return {
                        "action": "abandoned",
                        "detail": "prepared, never submitted",
                    }

                now = datetime.now(ET)
                first_missing = current.get("not_found_since")
                if _has_confirmed_broker_order(current):
                    # A 404 cannot undo an acknowledged order or a booked fill.
                    # Replacing it could overlap an order still working at the broker.
                    detail = "previously confirmed broker order cannot be found"
                    if first_missing is None or current["status"] != INTENT_UNCERTAIN:
                        self.state.update_submission_intent(
                            intent_id,
                            status=INTENT_UNCERTAIN,
                            not_found_since=first_missing or now.isoformat(),
                            last_error=detail,
                        )
                    logger.warning(
                        f"Reconciliation: intent {intent_id} ({client_order_id}): "
                        f"{detail}. Keeping it quarantined."
                    )
                    return {"action": "quarantine", "detail": detail}

                if first_missing is None:
                    self.state.update_submission_intent(
                        intent_id,
                        status=INTENT_UNCERTAIN,
                        not_found_since=now.isoformat(),
                    )
                    first_missing = now.isoformat()
                age = (now - datetime.fromisoformat(first_missing)).total_seconds()
                grace = _unknown_order_grace_seconds()
                if age >= grace:
                    msg = (
                        f"Intent {intent_id} ({current['ticker']} {current['side']}): broker "
                        f"has had no order for client_order_id {client_order_id} for "
                        f"{age:.0f}s (grace {grace:.0f}s) - abandoning. Nothing was "
                        f"booked for it."
                    )
                    logger.warning(msg)
                    self.state.update_submission_intent(
                        intent_id, status=INTENT_ABANDONED, last_error=msg
                    )
                    if self.notifier:
                        self.notifier.send_alert(f"⚠️ {msg}")
                    return {
                        "action": "abandoned",
                        "detail": "not found after grace period",
                    }
                logger.warning(
                    f"Reconciliation: intent {intent_id} status={current['status']} but "
                    f"broker has no order for {client_order_id} yet ({age:.0f}s of "
                    f"{grace:.0f}s grace). Quarantined."
                )
                return {
                    "action": "quarantine",
                    "detail": "broker has no record of a submitted order (within grace)",
                }

        mapped = _map_broker_order_status(getattr(broker_order, "status", None))
        self._apply_order_progress(intent, broker_order)
        with self._fill_lock:
            # Compare against current durable fill progress, not the snapshot
            # taken before the broker lookup. Another caller may have applied
            # a fill or completed reconciliation in the meantime.
            current = self.state.get_submission_intent(intent_id)
            if current is None:
                return {"action": "superseded", "detail": "intent no longer open"}

            reported_qty = _to_decimal(getattr(broker_order, "filled_qty", None))
            applied_qty = _to_decimal(current.get("filled_qty_applied"))
            if current["status"] in TERMINAL_INTENT_STATUSES:
                # An explicit repeat lookup of the same settled outcome is
                # idempotent. An in-flight caller superseded by another
                # reconciliation must not act on its stale context.
                if not (
                    intent["status"] == current["status"] == mapped
                    and _qty_equal(reported_qty, applied_qty)
                ):
                    return {"action": "superseded", "detail": "intent no longer open"}
            elif detail := self._retain_unbooked_terminal_fill(
                current, mapped, reported_qty, broker_order.id
            ):
                logger.warning(f"Reconciliation: intent {intent_id}: {detail}")
                return {"action": "quarantine", "detail": detail}
            elif (
                mapped in TERMINAL_INTENT_STATUSES
                and reported_qty + QTY_TOLERANCE < applied_qty
            ):
                detail = (
                    f"terminal broker status {mapped} reports {reported_qty} filled "
                    f"but {applied_qty} is already booked"
                )
                logger.warning(f"Reconciliation: intent {intent_id}: {detail}")
                # The stale terminal response cannot settle a previously
                # confirmed partial order. Keep it working for close/cancel
                # coordination and retry reconciliation on the original ID.
                self.state.update_submission_intent(
                    intent_id,
                    status=INTENT_PARTIALLY_FILLED,
                    broker_order_id=broker_order.id,
                    last_error=detail,
                )
                return {"action": "quarantine", "detail": detail}

            elif mapped is None:
                logger.warning(
                    f"Reconciliation: intent {intent_id} has unrecognized broker "
                    f"status '{broker_order.status}'. Quarantining."
                )
                self.state.update_submission_intent(
                    intent_id, status=INTENT_UNCERTAIN, broker_order_id=broker_order.id
                )
                return {
                    "action": "quarantine",
                    "detail": f"unrecognized broker status: {broker_order.status}",
                }

            else:
                if (
                    mapped in (INTENT_PARTIALLY_FILLED, INTENT_SUBMITTED)
                    and current["status"] == INTENT_UNCERTAIN
                    and current["side"] == "CLOSE"
                    and applied_qty > 0
                    and _qty_equal(applied_qty, current["qty"])
                ):
                    # An older working snapshot cannot resolve a full close
                    # that still requires confirmation of the broker position.
                    self.state.update_submission_intent(intent_id, not_found_since=None)
                    return {
                        "action": "quarantine",
                        "detail": current.get("last_error")
                        or "full close still needs position reconciliation",
                    }
                if mapped == INTENT_SUBMITTED and applied_qty > 0:
                    mapped = INTENT_PARTIALLY_FILLED
                self.state.update_submission_intent(
                    intent_id,
                    status=mapped,
                    broker_order_id=broker_order.id,
                    not_found_since=None,
                )
                if mapped in (INTENT_PARTIALLY_FILLED, INTENT_SUBMITTED):
                    # A working snapshot may predate the fill already booked.
                    if applied_qty > 0:
                        _, filled_qty, filled_price = self._booked_outcome(current)
                    else:
                        filled_qty = float(reported_qty)
                        price = getattr(broker_order, "filled_avg_price", None)
                        filled_price = float(price) if price else None
                    return {
                        "action": "in_flight",
                        "order": broker_order,
                        "detail": mapped,
                        "filled_qty": filled_qty,
                        "filled_price": filled_price,
                    }

        if mapped == INTENT_FILLED:
            return {"action": "filled", "order": broker_order, "detail": mapped}
        return {"action": "terminal", "order": broker_order, "detail": mapped}

    def _place_with_retry(
        self,
        order_func,
        ticker: str,
        max_retries: int = 3,
        client_order_id: Optional[str] = None,
        retry_refused: bool = False,
    ):
        """
        Place order with exponential backoff retry.

        Routes on HTTP status code (AlpacaAPIError.status_code, or
        OrderError.status_code when the broker has wrapped the original
        APIError - see AlpacaBroker._execute()), not error strings:
        - 403 Forbidden          → refused (buying power, held shares); no retry
                                   unless retry_refused
        - 409 Conflict           → duplicate client_order_id, no retry
        - 422 Unprocessable      → no retry; sub-case by message (market closed / bad symbol)
        - 429 Too Many Requests  → retry with 4s/8s/16s backoff
        - 5xx / unknown 4xx      → retry with 2s/4s/8s backoff
        - Non-API exceptions     → retry with 2s/4s/8s backoff (network, timeout)

        A 403/409/422 only refuses the attempt it answers. An earlier attempt
        whose response was lost may already have created the order, so such a
        refusal is first checked against the broker by client_order_id (see
        _submit_or_recover).

        Args:
            order_func: Zero-argument callable that places the order.
            ticker: Ticker symbol (for error messages).
            max_retries: Maximum retry attempts.
            client_order_id: Idempotency key the order was placed with -
                used to recover an order an earlier attempt created.
            retry_refused: Retry a 403 before giving up. Set for sells: an
                order cancelled a moment ago can still hold the shares.

        Returns:
            Order object from broker.

        Raises:
            Exception if all retries exhausted or a fatal (non-retryable) error occurs.
        """
        # Independent attempt counter, incremented once per classify() call.
        # classify() is invoked exactly once per failed attempt inside
        # retry_with_backoff's loop, in order, so this stays in lockstep
        # with that loop's own attempt number - needed here (unlike the
        # other three retry call sites) because the 429 and generic-backoff
        # delays are computed from the attempt number itself, not just a
        # running "delay *= multiplier" state.
        attempt_state = {"n": 0, "unknown": False}

        def _classify(e: Exception) -> RetryOutcome:
            attempt_state["n"] += 1
            attempt = attempt_state["n"]
            is_last = attempt >= max_retries

            # Refused by the read-only transport: definitely never sent.
            if isinstance(e, BrokerMutationBlocked):
                return RetryOutcome(RetryDecision.FATAL)

            if isinstance(e, (AlpacaAPIError, OrderError)):
                status = e.status_code

                if status is None:
                    # OrderError with no status_code (e.g. a non-APIError
                    # failure the broker wrapped, like a network error) -
                    # not one of the routable HTTP-status cases below, so
                    # treat it like any other non-API exception: retry with
                    # backoff rather than falling into the 403/409/422/429
                    # branches with a None status.
                    if is_last:
                        logger.error(
                            f"All {max_retries} retry attempts exhausted for {ticker}"
                        )
                        return RetryOutcome(RetryDecision.RETRY)
                    wait_time = 2**attempt
                    return RetryOutcome(
                        RetryDecision.RETRY,
                        delay_override=wait_time,
                        log_message=(
                            f"Non-API broker error on {ticker} "
                            f"(attempt {attempt}/{max_retries}): {e}. "
                            f"Retrying in {wait_time}s..."
                        ),
                    )

                if status == 403:
                    if retry_refused and not is_last:
                        wait_time = 2**attempt
                        return RetryOutcome(
                            RetryDecision.RETRY,
                            delay_override=wait_time,
                            log_message=(
                                f"Sell refused for {ticker} (attempt "
                                f"{attempt}/{max_retries}): {e}. "
                                f"Retrying in {wait_time}s..."
                            ),
                        )
                    logger.error(f"ORDER REJECTED (403) for {ticker}: {e}")
                    if self.notifier and self.alert_due(f"refused {ticker}"):
                        self.notifier.send_alert(
                            f"❌ ORDER REFUSED BY BROKER\n"
                            f"Cannot place order for {ticker}.\n"
                            f"Reason: {e}"
                        )
                    raise ValueError(f"Insufficient buying power or shares: {e}")

                if status == 409:
                    # Duplicate whose order could not be found: outcome
                    # unknown, and resubmitting the same ID cannot help.
                    return RetryOutcome(RetryDecision.FATAL)

                if status == 422:
                    # Two distinct 422 sub-cases share this status code; minimal string
                    # check is the only way to distinguish them.
                    error_str = str(e).lower()
                    if "closed" in error_str:
                        logger.critical(
                            f"CRITICAL: Order attempted while market closed for {ticker}. "
                            f"is_market_open() check failed!"
                        )
                        if self.notifier:
                            self.notifier.send_alert(
                                f"🚨 CRITICAL BUG: Order attempted while market closed.\n"
                                f"Ticker: {ticker}\n"
                                f"Check is_market_open() logic immediately."
                            )
                        raise RuntimeError("Market closed (bot logic error)")
                    if "symbol" in error_str or "unknown" in error_str:
                        logger.critical(
                            f"CRITICAL: Invalid symbol {ticker} in strategy config. "
                            f"Halting bot."
                        )
                        if self.notifier:
                            self.notifier.send_alert(
                                f"🚨 CRITICAL CONFIG ERROR\n"
                                f"Invalid ticker: {ticker}\n"
                                f"Fix strategy config and redeploy.\n"
                                f"⛔ Trading halted."
                            )
                        os.environ["TRADING_PAUSED"] = "true"
                        raise ValueError(f"Invalid symbol: {ticker}")
                    # Other 422 (invalid quantity, bad params) - no retry
                    logger.error(f"ORDER REJECTED (422): {ticker} - {e}")
                    return RetryOutcome(RetryDecision.FATAL)

                if status == 429:
                    if is_last:
                        logger.error(f"Rate limit retries exhausted for {ticker}")
                        return RetryOutcome(RetryDecision.RETRY)
                    wait_time = (2**attempt) * 2  # 4s, 8s, 16s
                    return RetryOutcome(
                        RetryDecision.RETRY,
                        delay_override=wait_time,
                        log_message=(
                            f"Rate limited on order for {ticker}. "
                            f"Retrying in {wait_time}s..."
                        ),
                    )

                # Any other API error (5xx, unknown 4xx) - retry with backoff
                if is_last:
                    logger.error(
                        f"All {max_retries} retry attempts exhausted for {ticker}"
                    )
                    return RetryOutcome(RetryDecision.RETRY)
                wait_time = 2**attempt  # 2s, 4s, 8s
                return RetryOutcome(
                    RetryDecision.RETRY,
                    delay_override=wait_time,
                    log_message=(
                        f"API error on {ticker} (attempt {attempt}/{max_retries}, "
                        f"HTTP {status}): {e}. Retrying in {wait_time}s..."
                    ),
                )

            # Non-API errors: network timeout, connection reset, etc.
            if is_last:
                logger.error(f"All {max_retries} retry attempts exhausted for {ticker}")
                return RetryOutcome(RetryDecision.RETRY)
            wait_time = 2**attempt  # 2s, 4s, 8s
            return RetryOutcome(
                RetryDecision.RETRY,
                delay_override=wait_time,
                log_message=(
                    f"Order placement failed (attempt {attempt}/{max_retries}): {e}. "
                    f"Retrying in {wait_time}s..."
                ),
            )

        return retry_with_backoff(
            lambda: self._submit_or_recover(
                order_func, ticker, client_order_id, attempt_state
            ),
            classify=_classify,
            max_retries=max_retries,
            base_delay=2.0,
            multiplier=2.0,
        )

    def _submit_or_recover(
        self,
        order_func,
        ticker: str,
        client_order_id: Optional[str],
        attempt_state: Dict[str, Any],
    ):
        """Submit once; if the broker refuses, return the order an earlier
        attempt already created under this client_order_id, if there is one.

        Alpaca refuses a reused client_order_id with 409 or 422, and a retry
        can also be refused for its own reasons (market just closed, buying
        power now reserved by the first attempt). None of these say the first
        attempt failed. A refusal is final only if every earlier attempt was
        answered too; then no lookup is needed. Otherwise it stays unknown
        until the broker shows the order.
        """
        try:
            return order_func()
        except BrokerMutationBlocked:
            raise
        except Exception as e:
            status = getattr(e, "status_code", None)
            if status not in (403, 409, 422):
                if (
                    status is None
                    or status == 408  # the server gave up waiting, not a refusal
                    or status >= 500
                    or getattr(e, "earlier_attempt_unknown", False)
                ):
                    attempt_state["unknown"] = True
                raise
            id_taken = status == 409 or "client_order_id" in str(e).lower()
            if client_order_id is None or not (
                id_taken
                or attempt_state["unknown"]
                or getattr(e, "earlier_attempt_unknown", False)
            ):
                raise
            attempt_state["unknown"] = True
            try:
                existing = self.broker.get_order_by_client_id(client_order_id)
            except Exception as lookup_error:
                # No status_code: the outcome is unknown, not rejected.
                raise OrderError(
                    f"Order refused ({e}) and the lookup of {client_order_id} "
                    f"failed: {lookup_error}"
                ) from e
            if existing is not None:
                logger.info(
                    f"{ticker}: retry refused ({e}) but order {existing.id} exists "
                    f"for client_order_id {client_order_id} - using it"
                )
                return existing
            if status == 409:
                raise
            if id_taken:
                # The broker says the ID is taken but cannot show the order.
                raise OrderError(str(e), status_code=409) from e
            # A new order can take a moment to become visible. Retrying under
            # the same ID either finds it, is refused as a duplicate or places
            # the one order.
            raise OrderError(
                f"Order refused ({e}) after an unanswered attempt; "
                f"{client_order_id} not found yet"
            ) from e

    def _check_recent_order(self, ticker: str, side: str) -> Optional[Dict[str, Any]]:
        """
        Check if we placed an order for this ticker+side in the last 60s.

        This prevents duplicate orders if:
        - Signal fires multiple times in quick succession
        - Bot restarts mid-execution
        - Network issues cause double-submit

        Args:
            ticker: Ticker symbol
            side: "BUY" or "SELL"

        Returns:
            Dict with order details if recent order found, None otherwise
        """
        now = datetime.now(ET)

        order = self._recent_order_index.get((ticker, side))
        if order is not None:
            age_seconds = (now - order["timestamp"]).total_seconds()
            if age_seconds < 60:
                return {
                    "order_id": order["order_id"],
                    "timestamp": order["timestamp"],
                    "age_seconds": age_seconds,
                }

        return None

    def _generate_idempotency_key(
        self, ticker: str, side: str, signal_timestamp: datetime
    ) -> str:
        """
        Generate idempotency key for order.

        Format: {ticker}_{side}_{YYYYMMDD}_{HHMMSS}
        Example: AAPL_buy_20260305_093500

        Prevents duplicate orders if the bot restarts mid-signal-check.
        Pass as client_order_id to Alpaca's place_*_order().

        Alpaca will reject a duplicate client_order_id within the same
        trading day, making this idempotent across restarts.

        Args:
            ticker: Ticker symbol
            side: "buy" or "sell"
            signal_timestamp: Timestamp of signal generation

        Returns:
            Idempotency key string
        """
        return f"{ticker}_{side}_{signal_timestamp.strftime('%Y%m%d_%H%M%S')}"

    def _calculate_limit_price(
        self, current_price: float, side: str, offset_pct: float
    ) -> float:
        """
        Calculate limit price with offset.

        For BUY: limit slightly above current price (willing to pay more)
        For SELL: limit slightly below current price (willing to accept less)

        Args:
            current_price: Current market price
            side: "BUY" or "SELL"
            offset_pct: Offset percentage (e.g., 0.1 for 0.1%)

        Returns:
            Limit price
        """
        sign = 1 if side.upper() == "BUY" else -1
        price = current_price * (1 + sign * offset_pct / 100)
        # Alpaca refuses prices with more than 2 decimals (4 below $1).
        decimals = 2 if price >= 1 else 4
        limit = round(price, decimals)
        if (limit - current_price) * sign < 0:
            # Rounding ate the offset: the order would rest instead of filling.
            limit = round(limit + sign * 10**-decimals, decimals)
        return limit

    def check_exits(
        self, positions: List[Dict[str, Any]], current_prices: Dict[str, float]
    ) -> List[Dict[str, Any]]:
        """
        Check all open positions for exit conditions.

        Checks:
        - Stop loss
        - Take profit
        - Trailing stop (if enabled)

        Args:
            positions: List of position dicts with keys:
                       ticker, avg_entry, side, highest_since_entry (optional)
            current_prices: Dict of {ticker: current_price}

        Returns:
            List of exit signals: [
                {"ticker": "AAPL", "reason": "Stop loss hit", "current_price": 180.5},
                ...
            ]
        """
        exits = []

        for pos in positions:
            ticker = pos["ticker"]
            current_price = current_prices.get(ticker)

            if current_price is None:
                logger.warning(f"No current price for {ticker}, skipping exit check")
                continue

            # Stop loss check
            if self.risk.check_stop_loss(
                entry_price=pos["avg_entry"],
                current_price=current_price,
                side=pos["side"],
            ):
                exits.append(
                    {
                        "ticker": ticker,
                        "reason": (
                            f"Stop loss hit (entry ${pos['avg_entry']:.2f}, "
                            f"now ${current_price:.2f})"
                        ),
                        "current_price": current_price,
                    }
                )
                continue

            # Take profit check
            if self.risk.check_take_profit(
                entry_price=pos["avg_entry"],
                current_price=current_price,
                side=pos["side"],
            ):
                exits.append(
                    {
                        "ticker": ticker,
                        "reason": (
                            f"Take profit hit (entry ${pos['avg_entry']:.2f}, "
                            f"now ${current_price:.2f})"
                        ),
                        "current_price": current_price,
                    }
                )
                continue

            # Trailing stop check (if enabled)
            if self.risk.risk_config.trailing_stop_enabled:
                highest = pos.get("highest_since_entry", pos["avg_entry"])
                if self.risk.check_trailing_stop(
                    entry_price=pos["avg_entry"],
                    highest_since_entry=highest,
                    current_price=current_price,
                    side=pos["side"],
                ):
                    exits.append(
                        {
                            "ticker": ticker,
                            "reason": (
                                f"Trailing stop hit (high ${highest:.2f}, "
                                f"now ${current_price:.2f})"
                            ),
                            "current_price": current_price,
                        }
                    )

        return exits

    def _reconcile_open_close_intent(self, existing: Dict[str, Any]) -> Dict[str, Any]:
        """Reconcile a previously-recorded, non-terminal CLOSE intent
        against the broker, applying the fully-filled-but-not-flat /
        partial-fill / cancelled / rejected state machine (2026-09-11 pass
        4 - see close_position's docstring for the full rationale).

        Returns a dict with an "outcome" key:
            "success"    - confirmed flat; done, no new order needed.
            "in_flight"  - order still open (submitted/partially_filled);
                           report, no new order.
            "quarantine" - contradictory or unverifiable state; halt, no
                           new order. Requires a later reconciliation
                           attempt or deliberate operator/drift-resolution
                           action.
            "rejected"   - the order was rejected with zero fill; halt
                           THIS call (no automatic resubmission loop) - a
                           later, separate close_position()/close_all call
                           may create a fresh logical intent.
            "reuse"      - the prior attempt never reached the broker;
                           safe to resubmit with the SAME client_order_id.
            "proceed"    - safe to submit a fresh close order sized at
                           "qty" (Decimal) - only reached via a cancelled/
                           expired order whose expected remainder
                           (persisted pre-close qty minus cumulative
                           filled qty) matches the broker's current
                           position within QTY_TOLERANCE.
        """
        ticker = existing["ticker"]
        reconciliation = self._reconcile_intent(existing)
        action = reconciliation["action"]

        if action in ("quarantine", "superseded"):
            return {
                "outcome": "quarantine",
                "detail": reconciliation["detail"],
                "lookup_failed": reconciliation.get("lookup_failed", False),
            }

        if action == "abandoned":
            # Never sent (or never seen by the broker past the grace
            # period): nothing to reconcile - size a fresh close from a
            # fresh position read.
            return {"outcome": "fresh"}

        order = reconciliation.get("order")
        if action == "in_flight":
            return {
                "outcome": "in_flight",
                "mapped": reconciliation["detail"],
                "order": order,
                "filled_qty": reconciliation["filled_qty"],
                "filled_price": reconciliation["filled_price"],
            }

        requested_qty = _to_decimal(existing.get("qty"))
        cumulative_filled = _to_decimal(getattr(order, "filled_qty", None))
        filled_price = (
            float(order.filled_avg_price)
            if order is not None and order.filled_avg_price
            else None
        )

        if action == "filled":
            # Broker reports the order itself fully filled - this alone is
            # NOT proof the position is flat (A). Confirm against the
            # broker's own position endpoint before declaring success.
            try:
                pos = self.broker.get_position(ticker)
            except Exception as e:
                self.state.update_submission_intent(
                    existing["intent_id"],
                    status=INTENT_UNCERTAIN,
                    last_error=f"filled but could not confirm flat: {e}",
                )
                return {
                    "outcome": "quarantine",
                    "detail": f"position lookup failed after fill: {e}",
                }

            actual_qty = _to_decimal(pos.qty) if pos is not None else Decimal("0")
            actual_side = getattr(pos, "side", None) if pos is not None else None

            if pos is None or _qty_equal(actual_qty, Decimal("0")):
                self.state.update_submission_intent(
                    existing["intent_id"], status=INTENT_RECONCILED
                )
                return {
                    "outcome": "success",
                    "order": order,
                    "filled_qty": float(cumulative_filled),
                    "filled_price": filled_price,
                }

            if actual_side == "short":
                # Sign reversal - never auto-correct with a market order;
                # that would itself be an unreviewed directional trade.
                self.state.update_submission_intent(
                    existing["intent_id"],
                    status=INTENT_UNCERTAIN,
                    last_error=(
                        f"position reversed to short ({actual_qty}) after a "
                        f"reported full fill of {requested_qty}"
                    ),
                )
                logger.critical(
                    f"{ticker}: close order filled requested qty "
                    f"{requested_qty} but broker now reports a SHORT "
                    f"position of {actual_qty} - contradictory. "
                    f"Quarantining; never auto-submitting a corrective order."
                )
                self._alert_stuck_close(
                    existing,
                    "the position is short",
                    "The lock ends when no short position is left.",
                )
                return {
                    "outcome": "quarantine",
                    "detail": "position reversed to short after a reported full fill",
                }

            # Nonzero same-direction position remains despite a reported
            # full fill of the ENTIRE requested quantity - contradictory
            # (e.g. a stale broker position snapshot, or a genuine
            # unaccounted discrepancy). Never silently resubmit a close for
            # what the position endpoint claims remains - that is exactly
            # the unsafe behavior this reconciliation model replaces.
            self.state.update_submission_intent(
                existing["intent_id"],
                status=INTENT_UNCERTAIN,
                last_error=(
                    f"order filled requested qty {requested_qty} but broker "
                    f"still reports {actual_qty} shares - contradictory"
                ),
            )
            logger.critical(
                f"{ticker}: close order filled the entire requested "
                f"quantity ({requested_qty}) but the broker still reports "
                f"{actual_qty} shares - contradictory position state. "
                f"Quarantining; requires reconciliation (the position may "
                f"simply be stale) or operator review, never an automatic "
                f"corrective order."
            )
            now = datetime.now(ET)
            since = existing.get("not_flat_since")
            if since is None:
                self.state.update_submission_intent(
                    existing["intent_id"], not_flat_since=now.isoformat()
                )
            elif (
                now - datetime.fromisoformat(since)
            ).total_seconds() >= POSITION_LAG_S:
                self._alert_stuck_close(
                    existing,
                    f"the sell of {requested_qty} is filled but Alpaca still "
                    f"reports {actual_qty} shares",
                    "If the shares are really there, sell them by hand; the lock "
                    "ends when Alpaca reports no position.",
                )
            return {
                "outcome": "quarantine",
                "detail": "filled-but-not-flat contradiction",
            }

        # action == "terminal": rejected / cancelled / expired.
        mapped = _map_broker_order_status(getattr(order, "status", None))

        if mapped == INTENT_REJECTED:
            self.state.update_submission_intent(
                existing["intent_id"], status=INTENT_RECONCILED
            )
            return {"outcome": "rejected", "detail": "order rejected with zero fill"}

        # Cancelled/expired, possibly after a partial fill.
        self.state.update_submission_intent(
            existing["intent_id"], status=INTENT_RECONCILED
        )
        expected_remaining = requested_qty - cumulative_filled
        if expected_remaining < 0:
            expected_remaining = Decimal("0")

        try:
            actual_qty = self._held_qty(ticker, expected=expected_remaining)
        except Exception as e:
            return {
                "outcome": "quarantine",
                "detail": f"position lookup failed after cancellation: {e}",
            }

        if _qty_equal(actual_qty, Decimal("0")):
            return {
                "outcome": "success",
                "order": order,
                "filled_qty": float(cumulative_filled),
                "filled_price": filled_price,
            }

        if not _qty_equal(actual_qty, expected_remaining):
            logger.critical(
                f"{ticker}: cancelled close order's expected remainder "
                f"({expected_remaining} = requested {requested_qty} - filled "
                f"{cumulative_filled}) does not match broker-reported "
                f"position ({actual_qty}) - quarantining rather than "
                f"guessing a safe close quantity."
            )
            quarantine_intent = self.state.create_submission_intent(
                ticker=ticker,
                side="CLOSE",
                qty=float(actual_qty),
                order_type="market",
                strategy_name=self.config.strategy.name,
            )
            self.state.update_submission_intent(
                quarantine_intent["intent_id"],
                status=INTENT_UNCERTAIN,
                is_quarantine=True,
                last_error=(
                    f"post-cancellation position ({actual_qty}) inconsistent "
                    f"with expected remainder ({expected_remaining})"
                ),
            )
            self._alert_stuck_close(
                quarantine_intent,
                f"after a partly filled sell {expected_remaining} shares should be "
                f"left, but Alpaca reports {actual_qty}",
                "Then stop the bot and release the lock with "
                "scripts/release_quarantine.py.",
            )
            return {
                "outcome": "quarantine",
                "detail": "post-cancellation position inconsistent with expected remainder",
            }

        # Broker order state and position state are mutually consistent -
        # safe to size a new logical close from the confirmed remainder.
        return {"outcome": "proceed", "qty": actual_qty}

    def close_position(self, ticker: str, reason: str) -> Dict[str, Any]:
        """
        Close a position by submitting an ordinary market SELL through the
        same client_order_id-capable order path as execute_signal's BUY/SELL.

        Why this design, not the broker's close-position endpoint:
        Alpaca's close-position endpoint (AlpacaBroker.close_position) takes
        no client_order_id, so a lost response there is unrecoverable except
        by checking whether the position vanished - and "no position" only
        proves the close eventually landed, not that a SPECIFIC earlier
        attempt is the one that isn't still in flight, partially filled, or
        about to duplicate. An ordinary place_market_order SELL, sized from
        the currently confirmed position and carrying a durable
        client_order_id, gets everything execute_signal's BUY/SELL path
        already has: Alpaca-side idempotency via get_order_by_client_id.

        Fully-filled-but-not-flat reconciliation (2026-09-11 pass 4): a
        reported full fill of the requested quantity is NOT by itself proof
        the position is flat - the broker's position endpoint can lag, and
        treating any nonzero position read as "still needs closing" risked
        submitting a second close order on top of a merely-stale read
        (real duplicate exposure risk). _reconcile_open_close_intent now
        persists and compares: the quantity confirmed before submission
        (the intent's own "qty"), the broker's cumulative filled quantity,
        the expected remaining quantity derived from those two, and the
        broker's latest actual position quantity/side - Decimal-safe,
        QTY_TOLERANCE-bounded. A filled-but-nonzero-remaining contradiction,
        or a sign reversal, is quarantined ("uncertain") rather than acted
        on automatically; only a cancelled/expired order whose expected
        remainder matches the confirmed position is treated as safe to
        retry, and only for that confirmed remainder - never the original
        requested quantity. A rejected (zero-fill) order halts this call
        outright rather than auto-looping; a later, separate invocation may
        create a fresh logical intent after a fresh position read.

        Returns a dict with:
            status: "success" (confirmed flat), "partial" (order partially
                filled, position still open), "pending" (order accepted,
                not yet filled), "blocked" (quarantined - outcome unknown,
                do not treat as closed OR failed), "error" (definite
                rejection or a pre-submission failure).
            fill_status: the underlying mapped intent status, or
                "already_flat" / "rejected" / "unknown".
            order_id, filled_price, filled_qty, reason: as before.
        """
        if self.dry_run:
            logger.info(f"[DRY RUN] Would close position: {ticker} | Reason: {reason}")
            return {"status": "success", "reason": "Dry run", "fill_status": "filled"}

        with self._decision_lock:
            prepared = self._prepare_close(ticker, reason)
        if isinstance(prepared, dict):
            self._report_unsold(ticker, reason, prepared)
            return prepared
        return self._send_close(ticker, reason, *prepared)

    def _prepare_close(self, ticker: str, reason: str):
        """Settle earlier orders, confirm the position and record the intent.

        Returns the result dict when no order should be sent, otherwise
        (qty, intent, client_order_id).
        """
        intent = None
        preconfirmed_qty: Optional[Decimal] = None

        if self.state is not None:
            waiting = self._settle_working_orders_before_close(ticker, reason)
            if waiting is not None:
                return waiting
            existing = self.state.get_open_intent(ticker, "CLOSE")
            if existing is not None:
                recon = self._reconcile_open_close_intent(existing)
                outcome = recon["outcome"]

                if outcome == "quarantine":
                    msg = (
                        f"Close intent {existing['intent_id']} for {ticker} is "
                        f"uncertain ({recon['detail']}) - quarantined until "
                        f"reconciliation succeeds or an operator resolves it "
                        f"(see the existing broker-position drift-resolution "
                        f"process). No new close order will be placed, and no "
                        f"new entry/exit order for {ticker} is safe until "
                        f"this resolves."
                    )
                    logger.warning(msg)
                    return {
                        "status": "blocked",
                        "reason": msg,
                        "fill_status": "uncertain",
                    }

                if outcome == "rejected":
                    msg = (
                        f"Prior close order for {ticker} was rejected "
                        f"(zero fill) - not automatically resubmitting. A "
                        f"later /close_all (or the next exit-check cycle) "
                        f"will create a fresh logical intent after "
                        f"confirming the current position."
                    )
                    logger.error(msg)
                    return {"status": "error", "reason": msg, "fill_status": "rejected"}

                if outcome == "in_flight":
                    mapped = recon["mapped"]
                    logger.info(
                        f"Close for {ticker} already in flight (order "
                        f"{recon['order'].id}, {mapped}) - not resubmitting"
                    )
                    return {
                        "status": (
                            "partial"
                            if mapped == INTENT_PARTIALLY_FILLED
                            else "pending"
                        ),
                        "order_id": recon["order"].id,
                        "reason": reason,
                        "filled_price": recon["filled_price"],
                        "filled_qty": recon["filled_qty"],
                        "fill_status": mapped,
                    }

                if outcome == "success":
                    order = recon["order"]
                    return {
                        "status": "success",
                        "order_id": order.id if order is not None else None,
                        "reason": reason,
                        "filled_price": recon["filled_price"],
                        "filled_qty": recon["filled_qty"],
                        "fill_status": "filled",
                    }

                if outcome == "proceed":
                    preconfirmed_qty = recon["qty"]
                # outcome == "fresh": fall through to a fresh position read.

        if intent is None:
            if preconfirmed_qty is not None:
                # A cancelled/expired order's confirmed, consistent
                # remainder - never the original requested quantity.
                qty_decimal = preconfirmed_qty
            else:
                # No prior open intent (or nothing usable from it) -
                # determine the CONFIRMED remaining position fresh. Never
                # trust a stale qty from a previous decision.
                try:
                    qty_decimal = self._qty_to_sell(ticker)
                except Exception as e:
                    return {
                        "status": "error",
                        "reason": f"Could not confirm position before close: {e}",
                        "fill_status": "unknown",
                    }

                if qty_decimal is None:
                    return {
                        "status": "blocked",
                        "reason": f"{reason} (position not settled after the last fill)",
                        "fill_status": "unknown",
                    }
                if _qty_equal(qty_decimal, Decimal("0")):
                    return {
                        "status": "success",
                        "order_id": None,
                        "reason": f"{reason} (already flat)",
                        "filled_price": None,
                        "filled_qty": None,
                        "fill_status": "already_flat",
                    }

            qty = float(qty_decimal)

            if self.state is not None:
                intent = self.state.create_submission_intent(
                    ticker=ticker,
                    side="CLOSE",
                    qty=qty,
                    order_type="market",
                    strategy_name=self.config.strategy.name,
                    signal_reason=reason,
                )
                self.state.update_submission_intent(
                    intent["intent_id"], status=INTENT_SUBMITTING
                )
                client_order_id = intent["client_order_id"]
            else:
                client_order_id = self._generate_idempotency_key(
                    ticker, "close", datetime.now(ET)
                )

        self.risk.record_order_submitted(ticker)
        return qty, intent, client_order_id

    def _send_close(
        self,
        ticker: str,
        reason: str,
        qty: float,
        intent: Optional[Dict[str, Any]],
        client_order_id: str,
    ) -> Dict[str, Any]:
        """Send the close recorded by _prepare_close and book the answer."""
        try:
            result = self._place_with_retry(
                lambda: self.broker.place_market_order(
                    symbol=ticker,
                    qty=qty,
                    side="sell",
                    client_order_id=client_order_id,
                ),
                ticker=ticker,
                max_retries=3,
                client_order_id=client_order_id,
                retry_refused=True,
            )
            self.risk.record_api_call("close_position")

            order_id = result.id
            filled_qty = float(result.filled_qty) if result.filled_qty else 0.0
            filled_price = (
                float(result.filled_avg_price) if result.filled_avg_price else None
            )
            mapped = _map_broker_order_status(getattr(result, "status", None))

            if self.state is not None and intent is not None:
                self._apply_order_progress(intent, result)
                current = self._publish_submit_status(
                    intent,
                    mapped,
                    broker_order_id=order_id,
                    reported_qty=filled_qty,
                    last_error=(
                        f"unrecognized broker status: {getattr(result, 'status', None)}"
                        if mapped is None
                        else None
                    ),
                )
                if current is not None:
                    mapped, filled_qty, filled_price = self._booked_outcome(current)

            logger.info(
                f"Close order placed: {ticker} qty={qty} | OrderID: {order_id} | "
                f"status={mapped} | Reason: {reason}"
            )
            return self._close_submit_result(
                ticker, reason, order_id, mapped, filled_qty, filled_price
            )

        except Exception as e:
            fill_status = "unknown"
            if self.state is not None and intent is not None:
                fill_status = (
                    INTENT_REJECTED
                    if self._is_definite_rejection(e)
                    else INTENT_UNCERTAIN
                )
                current = self._publish_submit_status(
                    intent, fill_status, last_error=str(e)
                )
                if current is not None:
                    mapped, filled_qty, filled_price = self._booked_outcome(current)
                    logger.info(
                        f"Close submission exception for {ticker}; "
                        f"preserved reconciled status {mapped}: {e}"
                    )
                    return self._close_submit_result(
                        ticker,
                        reason,
                        current["broker_order_id"],
                        mapped,
                        filled_qty,
                        filled_price,
                    )
            logger.error(f"Failed to close position {ticker}: {e}", exc_info=True)
            kind = f"{type(e).__name__} {getattr(e, 'status_code', '')}"
            if self.notifier and self.alert_due(f"close failed {ticker} {kind}"):
                self.notifier.send_error_alert(
                    f"❌ Failed to close position: {ticker} - {str(e)}"
                )
            status = "error" if fill_status == INTENT_REJECTED else "blocked"
            return {"status": status, "reason": str(e), "fill_status": fill_status}

    def _close_submit_result(
        self, ticker, reason, order_id, mapped, filled_qty, filled_price
    ):
        if mapped == INTENT_FILLED:
            status = "success"
        elif mapped is None:
            status = "blocked"
            mapped = INTENT_UNCERTAIN
            reason = f"Unrecognized broker status for {ticker} close order"
        elif mapped == INTENT_UNCERTAIN:
            status = "blocked"
            reason = f"Close outcome for {ticker} still needs reconciliation"
        elif mapped == INTENT_PARTIALLY_FILLED:
            status = "partial"
        elif mapped in (INTENT_REJECTED, INTENT_CANCELLED, INTENT_EXPIRED):
            status = "error"
            reason = (
                f"Close order for {ticker} is {mapped} "
                f"({filled_qty or 0:g} shares filled); position still open"
            )
            logger.error(reason)
            if self.notifier:
                self.notifier.send_error_alert(f"❌ {reason}")
        else:
            status = "pending"
        return {
            "status": status,
            "order_id": order_id,
            "reason": reason,
            "filled_price": filled_price,
            "filled_qty": filled_qty,
            "fill_status": mapped,
        }

    def get_order_history(self) -> List[Dict[str, Any]]:
        """
        Get order history for today.

        Returns:
            List of order dicts
        """
        return self.order_history.copy()

    def reset_daily(self) -> None:
        """
        Reset daily tracking.

        Call at start of each trading day.
        """
        logger.info(
            f"OrderManager daily reset | Orders today: {len(self.order_history)}"
        )
        self.order_history = []
        self.pending_orders = {}
        self._recent_order_index = {}
