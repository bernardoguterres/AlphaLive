"""
AlphaLive Dashboard Server v2

New in v2:
- WebSocket /ws endpoint (pushes combined payload every 5s)
- GET /api/bars/{ticker} - last N daily bars for position sparklines
- HTTP Basic Auth via DASHBOARD_PASSWORD env var (no-op when unset)

Usage (from project root):
    uvicorn dashboard.server:app --host 0.0.0.0 --port 8888 --reload

Required env vars:  ALPACA_API_KEY, ALPACA_SECRET_KEY
Optional env vars:  ALPACA_PAPER (default true), STATE_FILE,
                    STRATEGY_CONFIG or STRATEGY_CONFIG_DIR,
                    DASHBOARD_PASSWORD (enables HTTP Basic Auth),
                    DASHBOARD_DEV_RELOAD (default false - dev-only browser
                    auto-refresh when dashboard/*.html changes on disk; see
                    "Dev live-reload" section below)
"""

import asyncio
import base64
import json
import logging
import math
import os
import re
import secrets
import sys
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response

try:
    from dotenv import load_dotenv

    if Path(".env").exists():
        load_dotenv()
except ImportError:
    pass

from alphalive.broker.alpaca_broker import AlpacaBroker
from alphalive.config import BrokerConfig, broker_mode_issue
from alphalive.utils.env_bool import read_bool_env
from alphalive.utils.fill_matching import EPS, match_fills_fifo
from alphalive.state import ET, default_state_file_path

# Resolved once so every STATE_FILE fallback in this module (and the bot's
# own alphalive/config.py) agrees on the same default path - required for
# the dashboard kill switch, which derives its pause-file path from
# STATE_FILE and only works when the dashboard and bot share it.
_DEFAULT_STATE_FILE = default_state_file_path()

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(name)s  %(message)s")
logger = logging.getLogger(__name__)

app = FastAPI(title="AlphaLive Dashboard", version="2.0.0")
DASHBOARD_DIR = Path(__file__).parent

# ---------------------------------------------------------------------------
# HTTP Basic Auth
# Applied to every plain HTTP request via the middleware below when
# DASHBOARD_PASSWORD is set. Starlette's `@app.middleware("http")` ONLY
# wraps the ASGI "http" scope - it structurally does not run for the
# "websocket" scope used by @app.websocket("/ws") below, regardless of what
# a browser's Authorization header happens to contain during the upgrade
# handshake (audit 2026-07-13 bug 2.2: a code comment here previously
# claimed this middleware covered "HTTP and WebSocket upgrade" - it never
# did, and an unauthenticated client could stream full account/position/P&L
# data from /ws even with DASHBOARD_PASSWORD set). The websocket handler
# below now checks auth explicitly, before accepting the connection.
# ---------------------------------------------------------------------------

_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")


def _basic_auth_ok(headers) -> bool:
    """Shared Basic Auth check for both plain HTTP requests and the
    websocket handshake. `headers` is any mapping with a case-insensitive
    .get() - both Starlette's Request.headers and WebSocket.headers satisfy
    this. Returns True when no password is configured (auth disabled)."""
    if not _PASSWORD:
        return True
    auth = headers.get("authorization", "")
    if not auth.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth[6:]).decode("utf-8", errors="replace")
        _, _, given = decoded.partition(":")
        return secrets.compare_digest(given.encode(), _PASSWORD.encode())
    except Exception:
        return False


def _from_another_site(headers) -> bool:
    """True if a page of another website started this request. The browser adds
    the saved password to it by itself, so the password is no protection."""
    origin = headers.get("origin")
    # Sec-Fetch-Site: set by the browser on https and localhost, not by a page.
    site = headers.get("sec-fetch-site")
    if origin is None or site == "same-origin":
        return False
    if site:
        return True

    # A proxy may change Host. Another website cannot add X-Forwarded-Host
    # without asking this server first (CORS), which never agrees.
    def plain(host):
        return re.sub(r":(80|443)$", "", host.strip().lower())

    # Each proxy in a row adds a name to X-Forwarded-Host.
    hosts = [headers.get("host", "")]
    hosts += headers.get("x-forwarded-host", "").split(",")
    netloc = plain(origin.partition("://")[2])
    return not netloc or netloc not in map(plain, hosts)


@app.middleware("http")
async def _basic_auth(request: Request, call_next):
    if not _basic_auth_ok(request.headers):
        return Response(
            content="Authentication required",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="AlphaLive Dashboard"'},
        )
    if request.method not in ("GET", "HEAD") and _from_another_site(request.headers):
        logger.warning(f"{request.url.path} refused: sent by another website")
        return Response(content="Cross-site request refused", status_code=403)
    return await call_next(request)


# ---------------------------------------------------------------------------
# Broker singleton
# ---------------------------------------------------------------------------

_broker: Optional[AlpacaBroker] = None
_broker_error: Optional[str] = None


class _BrokerUnavailable(Exception):
    pass


def _paper_flag() -> bool:
    """ALPACA_PAPER for display; an unreadable value is shown as live."""
    try:
        return read_bool_env("ALPACA_PAPER", default=True)
    except ValueError:
        return False


def _get_broker() -> AlpacaBroker:
    """Get or reconnect broker. Raises _BrokerUnavailable on failure."""
    global _broker, _broker_error

    if _broker is not None and _broker.connected:
        return _broker

    api_key = os.getenv("ALPACA_API_KEY", "")
    secret_key = os.getenv("ALPACA_SECRET_KEY", "")

    if not api_key or not secret_key:
        _broker_error = "ALPACA_API_KEY or ALPACA_SECRET_KEY not set"
        raise _BrokerUnavailable(_broker_error)

    # Same shared parser as the bot's own ALPACA_PAPER read (audit bug 2.1) -
    # this dashboard-side read was a 4th ad-hoc implementation the audit's
    # location list missed; a malformed value here would only mislabel the
    # dashboard's own broker connection (paper vs live display), not flip
    # real trading, but it deserves the same fail-loud-on-garbage treatment
    # for consistency and to avoid ever silently misreporting live as paper.
    try:
        paper = read_bool_env("ALPACA_PAPER", default=True)
    except ValueError as exc:
        _broker_error = str(exc)
        raise _BrokerUnavailable(_broker_error) from exc

    try:
        # Same endpoint rules as the bot, so the dashboard shows the account the
        # bot trades and never labels a live endpoint as paper.
        config = BrokerConfig(
            api_key=api_key,
            secret_key=secret_key,
            paper=paper,
            base_url=os.getenv("ALPACA_BASE_URL"),
        )
        mode_issue = broker_mode_issue(config)
        if mode_issue:
            raise _BrokerUnavailable(mode_issue)
        broker = AlpacaBroker(
            api_key=config.api_key,
            secret_key=config.secret_key,
            paper=config.paper,
            base_url=config.base_url,
        )
        broker.connect()
        _broker = broker
        _broker_error = None
        logger.info("Dashboard broker connected")
        return _broker
    except Exception as exc:
        _broker = None
        _broker_error = str(exc)
        raise _BrokerUnavailable(str(exc))


def _require_broker() -> AlpacaBroker:
    """HTTP-route wrapper - raises HTTPException on broker failure."""
    try:
        return _get_broker()
    except _BrokerUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc))


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------

_DEFAULT_STATE: Dict[str, Any] = {
    "last_morning_check_date": None,
    "last_eod_summary_date": None,
    "daily_pnl": 0.0,
    "trades_today": [],
    "position_highs": {},
    "entry_timestamps": {},
    "last_startup": None,
    "last_saved": None,
    "version": "1.0",
}


def _read_state() -> Dict[str, Any]:
    """The bot's state; defaults plus a `state_error` when it cannot be read,
    so that a wrong path is not shown as a quiet day."""
    path = os.getenv("STATE_FILE", _DEFAULT_STATE_FILE)
    try:
        with open(path) as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("not a JSON object")
        return state
    except FileNotFoundError:
        error = "State file not found"
    except Exception as exc:
        logger.warning(f"Could not read state file: {exc}")
        error = "State file cannot be read"
    return {**_DEFAULT_STATE, "state_error": error}


# ---------------------------------------------------------------------------
# Strategy config (optional)
# ---------------------------------------------------------------------------

_strategies: Optional[List] = None


def _load_strategies() -> List:
    global _strategies
    if _strategies is not None:
        return _strategies
    config_path = os.getenv("STRATEGY_CONFIG") or os.getenv("STRATEGY_CONFIG_DIR")
    if not config_path:
        _strategies = []
        return _strategies
    try:
        from alphalive.config import load_config_path

        _strategies = load_config_path(config_path)
        logger.info(f"Loaded {len(_strategies)} strategies for dashboard")
    except Exception as exc:
        logger.warning(f"Strategy config unavailable: {exc}")
        _strategies = []
    return _strategies


def _strategy_rules(name: str, p: Dict[str, Any]) -> Dict[str, str]:
    """Plain-language entry/exit rules for the strategy panel, from the
    loaded parameters (mirrors signal_engine.py; long-only)."""
    g = p.get
    if name == "bollinger_rsi_combo":
        exit_ = f"RSI above {g('rsi_overbought', 55)}"
        if g("exit_at_middle", True):
            exit_ = f"Close at or above the middle band, or {exit_}"
        return {
            "entry": (
                f"Close at or below the lower Bollinger band ({g('bb_period', 20)}, "
                f"{g('bb_std', 2.0)} std) and RSI({g('rsi_period', 14)}) below "
                f"{g('rsi_oversold', 45)}"
            ),
            "exit": exit_,
        }
    if name == "ma_crossover":
        f, s = g("fast_period", 10), g("slow_period", 20)
        return {
            "entry": f"SMA({f}) crosses above SMA({s})",
            "exit": f"SMA({f}) crosses below SMA({s})",
        }
    if name == "rsi_mean_reversion":
        n = g("rsi_period") or g("period", 14)
        return {
            "entry": f"RSI({n}) below {g('oversold', 30)}",
            "exit": (
                f"RSI({n}) back above 50, an ATR stop "
                f"({g('stop_loss_atr_mult', 2.0)}x) or after "
                f"{g('max_holding_days', 40)} bars"
            ),
        }
    if name == "momentum_breakout":
        n = g("lookback", 20)
        return {
            "entry": (
                f"Close above the prior {n}-bar high, volume over "
                f"{g('surge_pct', 1.5)}x its average and RSI at least {g('rsi_min', 50)}"
            ),
            "exit": (
                f"Trailing ATR stop ({g('trailing_stop_atr_mult', 3.0)}x) or a "
                f"{n}-bar low breakdown"
            ),
        }
    if name == "bollinger_breakout":
        return {
            "entry": (
                f"{g('confirmation_bars', 2)} closes above the upper band "
                f"({g('period', 20)}, {g('std_dev', 2.0)} std)"
                + (
                    f" with volume over {g('volume_threshold', 1.5)}x average"
                    if g("volume_filter", True)
                    else ""
                )
            ),
            "exit": "Close at or below the middle band x 1.01",
        }
    if name == "vwap_reversion":
        return {
            "entry": (
                f"Price more than {g('deviation_threshold', 2.0)} std below VWAP "
                f"({g('vwap_period', 20)}) with RSI below {g('oversold', 30)}"
            ),
            "exit": "Price back at VWAP",
        }
    if name == "trend_adaptive_rsi":
        return {
            "entry": (
                f"RSI below a trend-dependent level: {g('uptrend_buy', 45)} in an "
                f"uptrend, {g('downtrend_buy', 35)} in a downtrend, "
                f"{g('range_buy', 35)} in a range (SMA {g('trend_sma', 50)})"
            ),
            "exit": (
                f"RSI above {g('uptrend_sell', 65)} (uptrend) / "
                f"{g('downtrend_sell', 55)} (downtrend)"
            ),
        }
    if name == "greenblatt_weekly":
        return {
            "entry": (
                f"Weekly RSI below {g('rsi_oversold', 35)} or SMA({g('fast_sma', 10)}) "
                f"crossing above SMA({g('slow_sma', 50)})"
            ),
            "exit": (
                f"{float(g('trailing_stop_pct', 0.2)) * 100:.0f}% trailing stop from "
                f"peak; minimum hold {g('min_hold_bars', 52)} weeks for other exits"
            ),
        }
    return {"entry": "See parameters", "exit": "See parameters"}


def _strategy_summary(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """What each loaded strategy trades, its rules and risk limits, the
    engine's position state and the bot's last recorded decision."""
    engines = state.get("engine_state") or {}
    last_signals = state.get("last_signals") or {}
    out = []
    for s in _load_strategies():
        params = s.strategy.parameters
        params = params if isinstance(params, dict) else dict(params)
        eng = engines.get(s.ticker) or {}
        out.append(
            {
                "name": s.strategy.name,
                "ticker": s.ticker,
                "timeframe": s.timeframe,
                "description": s.strategy.description,
                "rules": _strategy_rules(s.strategy.name, params),
                "parameters": {k: v for k, v in params.items() if k != "strategy_type"},
                "risk": {
                    "stop_loss_pct": s.risk.stop_loss_pct,
                    "take_profit_pct": s.risk.take_profit_pct,
                    "max_position_size_pct": s.risk.max_position_size_pct,
                    "max_daily_loss_pct": s.risk.max_daily_loss_pct,
                    "trailing_stop_pct": (
                        s.risk.trailing_stop_pct
                        if s.risk.trailing_stop_enabled
                        else None
                    ),
                    "max_trades_per_day": s.safety_limits.max_trades_per_day,
                    "cooldown_bars": s.execution.cooldown_bars,
                    "order_type": s.execution.order_type,
                },
                "engine": {
                    "in_position": bool(eng.get("in_position", False)),
                    "shadow_position": bool(eng.get("shadow_position", False)),
                },
                "last_signal": last_signals.get(s.ticker),
            }
        )
    return out


def _trailing_stop_pct(ticker: str) -> Optional[float]:
    for s in _load_strategies():
        if s.ticker.upper() == ticker.upper() and s.risk.trailing_stop_enabled:
            return s.risk.trailing_stop_pct
    return None


def _max_daily_loss_pct() -> Optional[float]:
    """The strictest limit: the first one to stop entries for every strategy."""
    limits = [s.risk.max_daily_loss_pct for s in _load_strategies()]
    return min(limits) if limits else None


def _risk_summary(state: Dict[str, Any], equity: Optional[float]) -> Dict[str, Any]:
    """Daily P&L, loss limit used, and every reason why no entry is opened."""
    from alphalive.state import BotState

    daily_pnl = _todays_daily_pnl(state)
    limit_pct = _max_daily_loss_pct()
    limit_dollars = used_pct = None
    if limit_pct and equity:
        limit_dollars = equity * (limit_pct / 100)
        used_pct = 0.0
        if daily_pnl < 0:
            used_pct = min(abs(daily_pnl) / limit_dollars * 100, 100.0)

    halts = []
    try:
        env_paused = read_bool_env("TRADING_PAUSED", default=False)
    except ValueError:
        env_paused = True  # the bot fails safe on a malformed value too
    if env_paused:
        halts.append("TRADING_PAUSED setting")
    dash_paused = BotState(
        os.getenv("STATE_FILE", _DEFAULT_STATE_FILE)
    ).check_dashboard_paused()
    if dash_paused:
        halts.append("dashboard pause")
    if state.get("telegram_paused"):
        halts.append("Telegram /pause")
    if used_pct is not None and used_pct >= 100:
        halts.append("daily loss limit")
    today = datetime.now(ET).date().isoformat()
    for ticker, counters in (state.get("risk_counters") or {}).items():
        if counters.get("circuit_breaker") and counters.get("date") == today:
            halts.append(f"{ticker} loss streak")
    return {
        "daily_pnl": daily_pnl,
        "trading_paused": bool(halts),
        "halts": halts,
        "trading_paused_env": env_paused,
        "trading_paused_dashboard": dash_paused,
        "dry_run": read_bool_env("DRY_RUN", default=False),
        "equity": equity,
        "daily_loss_limit_pct": limit_pct,
        "daily_loss_limit_dollars": limit_dollars,
        "daily_loss_used_pct": used_pct,
    }


def _server_time() -> str:
    """With its offset: the browser may be in another time zone."""
    return datetime.now(timezone.utc).isoformat()


# The trading loop passes every 30 seconds while the market is open (minutes, if
# requests have to be repeated) and at least every 30 minutes otherwise.
_SILENT_AFTER_S = {True: 600, False: 2700}


def _bot_status(state: Dict[str, Any], market: Optional[Dict[str, Any]]) -> dict:
    """Last sign of life and last daily check. bot_silent is None if the bot
    never left a sign of life."""
    try:
        with open(os.getenv("STATE_FILE", _DEFAULT_STATE_FILE) + ".alive") as f:
            seen = datetime.fromisoformat(f.read().strip())
        age = (datetime.now(timezone.utc) - seen).total_seconds()
        silent = age > _SILENT_AFTER_S[bool(market and market["is_open"])]
    except (OSError, ValueError, TypeError):
        seen = silent = None
    return {
        "bot_last_seen": _dt_str(seen),
        "bot_silent": silent,
        "last_morning_check_date": max(
            state.get("daily_eval_dates", {}).values(), default=None
        ),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _dt_str(val) -> Optional[str]:
    if val is None:
        return None
    return val.isoformat() if hasattr(val, "isoformat") else str(val)


def _enum_val(val) -> str:
    return val.value if hasattr(val, "value") else str(val)


# ---------------------------------------------------------------------------
# Payload builder (synchronous - called via run_in_executor from WS handler)
# ---------------------------------------------------------------------------


def _build_payload() -> Dict[str, Any]:
    """
    Gather account / positions / orders / risk / health into one dict.
    Fully synchronous; never raises - all errors go into error fields.
    """
    out: Dict[str, Any] = {}
    state = _read_state()

    # ---- account ----
    try:
        a = _get_broker().get_account()
        out["account"] = {
            "equity": a.equity,
            "cash": a.cash,
            "buying_power": a.buying_power,
            "portfolio_value": a.portfolio_value,
            "long_market_value": a.long_market_value,
            "short_market_value": a.short_market_value,
            "daytrade_count": a.daytrade_count,
            "pattern_day_trader": a.pattern_day_trader,
            "account_status": _enum_val(a.account_status),
            "paper": read_bool_env("ALPACA_PAPER", default=True),
        }
    except Exception as exc:
        out["account"] = None
        out["account_error"] = str(exc)

    # ---- positions ----
    try:
        position_highs: Dict[str, float] = state.get("position_highs", {})
        entry_timestamps: Dict[str, str] = state.get("entry_timestamps", {})
        raw = _get_broker().get_all_positions()
        positions = []
        for p in raw:
            ts_pct = _trailing_stop_pct(p.symbol)
            peak = position_highs.get(p.symbol)
            trail_level = (peak * (1 - ts_pct / 100)) if (ts_pct and peak) else None
            positions.append(
                {
                    "symbol": p.symbol,
                    "qty": p.qty,
                    "side": p.side,
                    "avg_entry_price": p.avg_entry_price,
                    "current_price": p.current_price,
                    "unrealized_pl": p.unrealized_pl,
                    "unrealized_plpc": p.unrealized_plpc,
                    "market_value": p.market_value,
                    "peak_price": peak,
                    "trailing_stop_pct": ts_pct,
                    "trailing_stop_level": trail_level,
                    "entry_timestamp": entry_timestamps.get(p.symbol),
                }
            )
        out["positions"] = positions
    except Exception as exc:
        out["positions"] = []
        out["positions_error"] = str(exc)

    # ---- orders ----
    try:
        out["orders"] = _fetch_dashboard_orders(_get_broker(), state)
    except Exception as exc:
        out["orders"] = []
        out["orders_error"] = str(exc)

    # ---- risk ----
    try:
        equity = (out.get("account") or {}).get("equity")
        out["risk"] = _risk_summary(state, equity)
    except Exception as exc:
        out["risk"] = None
        out["risk_error"] = str(exc)

    # ---- health ----
    broker_ok = False
    broker_err = _broker_error
    market = None
    try:
        raw = _get_broker().get_market_hours()
        broker_ok = True
        market = {
            "is_open": bool(raw["is_open"]),
            "next_open": _dt_str(raw.get("next_open")),
            "next_close": _dt_str(raw.get("next_close")),
            "timestamp": _dt_str(raw.get("timestamp")),
        }
    except Exception as exc:
        broker_err = str(exc)

    try:
        out["strategies"] = _strategy_summary(state)
    except Exception as exc:
        out["strategies"] = []
        out["strategies_error"] = str(exc)

    out["health"] = {
        "last_startup": state.get("last_startup"),
        **_bot_status(state, market),
        "last_eod_summary_date": state.get("last_eod_summary_date"),
        "last_saved": state.get("last_saved"),
        "market": market,
        "broker_connected": broker_ok,
        "broker_error": broker_err,
        "paper_trading": _paper_flag(),
        "server_time": _server_time(),
        "state_file": os.getenv("STATE_FILE", _DEFAULT_STATE_FILE),
        "state_error": state.get("state_error"),
        "railway_configured": bool(
            os.getenv("RAILWAY_API_TOKEN")
            and os.getenv("RAILWAY_SERVICE_ID")
            and os.getenv("RAILWAY_ENVIRONMENT_ID")
        ),
    }

    return out


# ---------------------------------------------------------------------------
# WebSocket endpoint - pushes full payload every 5 seconds
# ---------------------------------------------------------------------------


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    foreign = _from_another_site(websocket.headers)
    if foreign or not _basic_auth_ok(websocket.headers):
        # Reject before accept() - the connection is never upgraded, so no
        # data is ever streamed to an unauthenticated client. Code 1008
        # (Policy Violation) is the standard WebSocket close code for this.
        await websocket.close(code=1008)
        why = (
            f"page {websocket.headers.get('origin')!r} is not this host "
            f"{websocket.headers.get('host')!r} (a proxy must pass on Host or "
            f"X-Forwarded-Host)"
            if foreign
            else "auth failed"
        )
        logger.warning(f"WebSocket connection rejected ({why}): {websocket.client}")
        return

    await websocket.accept()
    logger.info(f"WebSocket client connected: {websocket.client}")
    loop = asyncio.get_event_loop()
    try:
        while True:
            payload = await loop.run_in_executor(None, _build_payload)
            await websocket.send_json(payload)
            await asyncio.sleep(5)
    except WebSocketDisconnect:
        logger.info(f"WebSocket client disconnected: {websocket.client}")
    except Exception as exc:
        logger.warning(f"WebSocket error: {exc}")
        try:
            await websocket.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# REST endpoints (kept for direct API use / backward compat)
# ---------------------------------------------------------------------------


@app.get("/api/account")
async def api_account():
    """Account equity, cash, buying_power, portfolio_value."""
    broker = _require_broker()
    try:
        a = broker.get_account()
        return {
            "equity": a.equity,
            "cash": a.cash,
            "buying_power": a.buying_power,
            "portfolio_value": a.portfolio_value,
            "long_market_value": a.long_market_value,
            "short_market_value": a.short_market_value,
            "daytrade_count": a.daytrade_count,
            "pattern_day_trader": a.pattern_day_trader,
            "account_status": _enum_val(a.account_status),
            "paper": read_bool_env("ALPACA_PAPER", default=True),
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/positions")
async def api_positions():
    """Open positions with unrealized P&L and trailing stop levels."""
    broker = _require_broker()
    state = _read_state()
    position_highs = state.get("position_highs", {})
    entry_timestamps = state.get("entry_timestamps", {})
    try:
        raw = broker.get_all_positions()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    result = []
    for p in raw:
        ts_pct = _trailing_stop_pct(p.symbol)
        peak = position_highs.get(p.symbol)
        trail_level = (peak * (1 - ts_pct / 100)) if (ts_pct and peak) else None
        result.append(
            {
                "symbol": p.symbol,
                "qty": p.qty,
                "side": p.side,
                "avg_entry_price": p.avg_entry_price,
                "current_price": p.current_price,
                "unrealized_pl": p.unrealized_pl,
                "unrealized_plpc": p.unrealized_plpc,
                "market_value": p.market_value,
                "peak_price": peak,
                "trailing_stop_pct": ts_pct,
                "trailing_stop_level": trail_level,
                "entry_timestamp": entry_timestamps.get(p.symbol),
            }
        )
    return {"positions": result, "count": len(result)}


def _apply_confirmed_fill(row, intent):
    """Use the booked cumulative fill as a floor for this broker order."""
    if intent.get("ticker") != row["symbol"]:
        return
    expected_side = {"BUY": "buy", "CLOSE": "sell", "SELL": "sell"}.get(
        intent.get("side")
    )
    if expected_side != row["side"]:
        return
    try:
        qty = float(intent.get("filled_qty_applied") or 0)
        value = float(intent.get("filled_value_applied") or 0)
    except (TypeError, ValueError):
        return
    if not (math.isfinite(qty) and math.isfinite(value) and qty > 0 and value > 0):
        return
    if qty < row["filled_qty"]:
        return

    advanced = qty > row["filled_qty"]
    if advanced or not row["filled_avg_price"]:
        row["filled_qty"] = qty
        row["filled_avg_price"] = value / qty
    terminal = {
        "filled": "filled",
        "cancelled": "canceled",
        "rejected": "rejected",
        "expired": "expired",
    }
    if intent.get("status") in terminal:
        row["status"] = terminal[intent["status"]]
    elif intent.get("status") == "reconciled" and abs(qty - row["qty"]) <= EPS:
        row["status"] = "filled"
    elif advanced or row["status"] in {"new", "accepted", "pending_new"}:
        row["status"] = "partially_filled"


def _fetch_dashboard_orders(broker, state) -> list[dict]:
    """Serialize today's Eastern order window and pair visible fills by quantity."""
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    today = datetime.now(ET).date()
    since = datetime.combine(today, time.min, tzinfo=ET).astimezone(timezone.utc)
    request = GetOrdersRequest(status=QueryOrderStatus.ALL, after=since, limit=50)
    raw = broker._retry_with_backoff(broker.trading_client.get_orders, request)
    intents = (state.get("submission_intents") or {}).values()
    by_broker_id = {
        i["broker_order_id"]: i for i in intents if i.get("broker_order_id")
    }
    by_client_id = {
        i["client_order_id"]: i
        for i in intents
        if not i.get("broker_order_id") and i.get("client_order_id")
    }
    orders, fills = [], []
    for order in raw:
        row = {
            "id": str(order.id),
            "symbol": order.symbol,
            "side": _enum_val(order.side),
            "qty": float(order.qty) if order.qty else 0.0,
            "filled_qty": float(order.filled_qty) if order.filled_qty else 0.0,
            "filled_avg_price": (
                float(order.filled_avg_price) if order.filled_avg_price else None
            ),
            "order_type": _enum_val(order.order_type),
            "status": _enum_val(order.status),
            "submitted_at": _dt_str(order.submitted_at),
            "filled_at": _dt_str(order.filled_at),
            "realized_pnl": None,
        }
        client_id = getattr(order, "client_order_id", None)
        intent = by_broker_id.get(row["id"]) or by_client_id.get(client_id)
        if intent and (
            not client_id
            or not intent.get("client_order_id")
            or intent["client_order_id"] == client_id
        ):
            _apply_confirmed_fill(row, intent)
        orders.append(row)
        # A canceled order can still have filled shares. Its update timestamp
        # bounds the partial fill when the broker has no full-fill timestamp.
        timestamp = order.filled_at or getattr(order, "updated_at", None)
        if (
            timestamp is not None
            and row["filled_qty"] > 0
            and (row["filled_avg_price"] or 0) > 0
        ):
            fills.append(
                {
                    "id": row["id"],
                    "symbol": row["symbol"],
                    "side": row["side"],
                    "qty": row["filled_qty"],
                    "fill_price": row["filled_avg_price"],
                    "filled_at": timestamp,
                }
            )

    by_id = {row["id"]: row for row in orders}
    for trade in match_fills_fifo(fills):
        row = by_id[trade["sell_order_id"]]
        if abs(row["filled_qty"] - trade["qty"]) <= EPS:
            row["realized_pnl"] = trade["pnl"]
    return orders


@app.get("/api/trades")
async def api_trades():
    """Today's Alpaca orders + state file trades_today."""
    broker = _require_broker()
    state = _read_state()
    orders = []
    try:
        orders = _fetch_dashboard_orders(broker, state)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(f"Order fetch failed: {exc}")

    return {
        "orders": orders,
        "total": len(orders),
        "state_trades_today": state.get("trades_today", []),
    }


def _todays_daily_pnl(state: dict) -> float:
    """The bot's persisted daily P&L, but only if it belongs to today's ET
    trading date - otherwise yesterday's total would show as today's until
    the bot's first fill or new-day roll."""
    stamped = state.get("daily_pnl_date")
    today = datetime.now(ET).date().isoformat()
    if stamped is not None and stamped != today:
        return 0.0
    return float(state.get("daily_pnl", 0.0))


@app.get("/api/risk")
async def api_risk():
    """Daily P&L, loss limit progress, paused/dry-run status."""
    equity = None
    try:
        equity = _require_broker().get_account().equity
    except Exception:
        pass
    return _risk_summary(_read_state(), equity)


@app.get("/api/health")
async def api_health():
    """Broker status, market hours, bot startup/check timestamps."""
    state = _read_state()
    broker_ok = False
    broker_err = _broker_error
    market = None
    try:
        raw = _require_broker().get_market_hours()
        broker_ok = True
        market = {
            "is_open": bool(raw["is_open"]),
            "next_open": _dt_str(raw.get("next_open")),
            "next_close": _dt_str(raw.get("next_close")),
            "timestamp": _dt_str(raw.get("timestamp")),
        }
    except Exception as exc:
        broker_err = str(exc)
    return {
        "last_startup": state.get("last_startup"),
        **_bot_status(state, market),
        "last_eod_summary_date": state.get("last_eod_summary_date"),
        "last_saved": state.get("last_saved"),
        "market": market,
        "broker_connected": broker_ok,
        "broker_error": broker_err,
        "paper_trading": _paper_flag(),
        "server_time": _server_time(),
        "state_file": os.getenv("STATE_FILE", _DEFAULT_STATE_FILE),
        "state_error": state.get("state_error"),
        "railway_configured": bool(
            os.getenv("RAILWAY_API_TOKEN")
            and os.getenv("RAILWAY_SERVICE_ID")
            and os.getenv("RAILWAY_ENVIRONMENT_ID")
        ),
    }


@app.get("/api/bars/{ticker}")
async def api_bars(ticker: str, n: int = 20):
    """Last n daily bars for ticker. Used by position mini sparklines."""
    broker = _require_broker()
    try:
        raw = broker.get_bars(symbol=ticker.upper(), timeframe="1Day", limit=n)
        bars = [
            {
                "t": _dt_str(b["timestamp"]),
                "o": b["open"],
                "h": b["high"],
                "l": b["low"],
                "c": b["close"],
                "v": b["volume"],
            }
            for b in raw
        ]
        return {"ticker": ticker.upper(), "bars": bars, "count": len(bars)}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Kill switch control endpoints
# ---------------------------------------------------------------------------


@app.post("/api/deploy")
async def api_deploy():
    """
    Trigger a Railway redeploy of the AlphaLive service.

    Required env vars:
        RAILWAY_API_TOKEN - Railway personal API token (Account → API Tokens)
        RAILWAY_SERVICE_ID - Service ID (Railway dashboard → service → Settings → General)
        RAILWAY_ENVIRONMENT_ID - Environment ID (Railway dashboard → environment → Settings)
    """
    token = os.getenv("RAILWAY_API_TOKEN", "")
    svc_id = os.getenv("RAILWAY_SERVICE_ID", "")
    env_id = os.getenv("RAILWAY_ENVIRONMENT_ID", "")

    if not token or not svc_id or not env_id:
        raise HTTPException(
            status_code=501,
            detail=(
                "Railway redeploy not configured. Set RAILWAY_API_TOKEN, "
                "RAILWAY_SERVICE_ID, and RAILWAY_ENVIRONMENT_ID."
            ),
        )

    import httpx

    mutation = """
    mutation serviceInstanceRedeploy($serviceId: String!, $environmentId: String!) {
      serviceInstanceRedeploy(serviceId: $serviceId, environmentId: $environmentId)
    }
    """
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://backboard.railway.app/graphql/v2",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json={
                    "query": mutation,
                    "variables": {"serviceId": svc_id, "environmentId": env_id},
                },
            )

        if resp.status_code != 200:
            raise HTTPException(
                status_code=502, detail=f"Railway API returned HTTP {resp.status_code}"
            )

        data = resp.json()
        if "errors" in data:
            msgs = "; ".join(e.get("message", str(e)) for e in data["errors"])
            raise HTTPException(status_code=502, detail=f"Railway error: {msgs}")

        logger.info("Railway redeploy triggered successfully")
        return {
            "ok": True,
            "message": "Redeploy triggered - Railway will restart in ~30s",
        }

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Railway API call failed: {exc}")


@app.get("/api/strategies")
async def api_strategies():
    """Loaded strategies: rules, parameters, risk limits, engine state and
    the bot's last recorded decision. Empty without STRATEGY_CONFIG(_DIR)."""
    strategies = _strategy_summary(_read_state())
    return {"strategies": strategies, "count": len(strategies)}


@app.get("/api/screener")
async def api_screener():
    """Return latest Greenblatt screener output. 404 if not yet generated."""
    path = os.getenv("SCREENER_OUTPUT_PATH", "screener_output.json")
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        raise HTTPException(
            status_code=404,
            detail="Screener output not found - runs on 1st of each month",
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/control/pause")
async def api_pause():
    """Activate dashboard kill switch - bot stops taking new signals within 30s."""
    loop = asyncio.get_event_loop()

    def _do():
        from alphalive.state import BotState

        BotState(os.getenv("STATE_FILE", _DEFAULT_STATE_FILE)).set_dashboard_pause(True)

    await loop.run_in_executor(None, _do)
    logger.info("Dashboard kill switch ACTIVATED via POST /api/control/pause")
    return {"ok": True, "dashboard_paused": True}


@app.post("/api/control/resume")
async def api_resume():
    """Deactivate dashboard kill switch - bot resumes normal operation."""
    loop = asyncio.get_event_loop()

    def _do():
        from alphalive.state import BotState

        BotState(os.getenv("STATE_FILE", _DEFAULT_STATE_FILE)).set_dashboard_pause(
            False
        )

    await loop.run_in_executor(None, _do)
    logger.info("Dashboard kill switch CLEARED via POST /api/control/resume")
    return {"ok": True, "dashboard_paused": False}


# ---------------------------------------------------------------------------
# Dev live-reload (opt-in, off by default)
#
# Vite-style "save the file, browser refreshes itself" for this plain
# static-HTML dashboard. Off unless DASHBOARD_DEV_RELOAD is set truthy, so it
# never runs in production (Railway) and adds zero overhead there. When on:
# a background task watches dashboard/*.html for changes via `watchfiles`
# (already an existing transitive dep of uvicorn[standard], no new package),
# and a tiny inline script - injected into served HTML only in this mode -
# opens a websocket to /dev/reload-ws and calls location.reload() on message.
# ---------------------------------------------------------------------------

DEV_RELOAD = os.getenv("DASHBOARD_DEV_RELOAD", "false").lower() in ("true", "1", "yes")
_reload_clients: set = set()

_RELOAD_SNIPPET = """
<script>
// Injected only when DASHBOARD_DEV_RELOAD=true - dev-only auto-refresh.
(function () {
  function connect() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(proto + "//" + location.host + "/dev/reload-ws");
    ws.onmessage = () => location.reload();
    ws.onclose = () => setTimeout(connect, 1000);
  }
  connect();
})();
</script>
"""


def _serve_html_with_optional_reload(html_path: Path) -> Response:
    if not DEV_RELOAD:
        return FileResponse(html_path)
    html = html_path.read_text()
    html = html.replace("</body>", _RELOAD_SNIPPET + "</body>")
    return HTMLResponse(html)


@app.on_event("startup")
async def _maybe_start_dev_reload_watcher():
    if not DEV_RELOAD:
        return
    logger.info(
        "DASHBOARD_DEV_RELOAD enabled - watching dashboard/*.html for browser auto-refresh"
    )

    async def _watch():
        from watchfiles import awatch

        async for _changes in awatch(
            DASHBOARD_DIR, watch_filter=lambda change, path: path.endswith(".html")
        ):
            logger.info(
                "Dashboard HTML changed - notifying %d connected browser(s)",
                len(_reload_clients),
            )
            for ws in list(_reload_clients):
                try:
                    await ws.send_text("reload")
                except Exception:
                    _reload_clients.discard(ws)

    asyncio.create_task(_watch())


@app.websocket("/dev/reload-ws")
async def dev_reload_ws(websocket: WebSocket):
    if not DEV_RELOAD:
        await websocket.close(code=1000)
        return
    await websocket.accept()
    _reload_clients.add(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        _reload_clients.discard(websocket)


# ---------------------------------------------------------------------------
# Static file
# ---------------------------------------------------------------------------


@app.get("/")
async def serve_index():
    html_path = DASHBOARD_DIR / "index.html"
    if not html_path.exists():
        raise HTTPException(status_code=404, detail="dashboard/index.html not found")
    return _serve_html_with_optional_reload(html_path)


@app.get("/logo.png")
async def serve_logo():
    logo_path = DASHBOARD_DIR / "logo.png"
    if not logo_path.exists():
        raise HTTPException(status_code=404, detail="logo.png not found")
    return FileResponse(logo_path)


@app.get("/vendor/{name}")
async def serve_library(name: str):
    if name not in ("chart-4.4.3.js", "alpine-3.14.1.js"):
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(DASHBOARD_DIR / "vendor" / name, media_type="text/javascript")
