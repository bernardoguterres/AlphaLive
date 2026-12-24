"""
Execution-lifecycle scenarios through the REAL adapter stack against the
local Alpaca REST simulator (tests/broker_sim/alpaca_sim.py):

    OrderManager -> AlpacaBroker -> alpaca-py -> HTTP -> simulator

Orders are NOT filled on submission: each test drives accept / partial /
fill / reject / cancel / timeout explicitly. Real RiskManager and a real
BotState on a tmp file are used throughout. No network beyond 127.0.0.1.
"""

import contextlib
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
import requests

from alphalive import main
from alphalive.broker.alpaca_broker import AlpacaBroker
from alphalive.broker.base_broker import OrderError
from alphalive.execution.order_manager import OrderManager
from alphalive.execution.risk_manager import GlobalRiskManager, RiskManager
from alphalive.notifications.telegram_commands import TelegramCommandListener
from alphalive.state import BotState, StateLockError
from alphalive.strategy_schema import StrategySchema
from alphalive.utils import retry
from tests.broker_sim.alpaca_sim import AlpacaSim

CONFIG = {
    "schema_version": "1.0",
    "strategy": {
        "name": "ma_crossover",
        "parameters": {"fast_period": 10, "slow_period": 20},
    },
    "ticker": "AAPL",
    "timeframe": "1Day",
    "risk": {
        "stop_loss_pct": 2.0,
        "take_profit_pct": 5.0,
        "max_position_size_pct": 10.0,
        "max_daily_loss_pct": 3.0,
        "max_open_positions": 5,
        "portfolio_max_positions": 10,
        "trailing_stop_enabled": False,
        "trailing_stop_pct": 3.0,
        "commission_per_trade": 0.0,
    },
    "execution": {"order_type": "market", "limit_offset_pct": 0.1, "cooldown_bars": 1},
    "safety_limits": {
        "max_trades_per_day": 20,
        "max_api_calls_per_hour": 500,
        "signal_generation_timeout_seconds": 5.0,
        "broker_degraded_mode_threshold_failures": 3,
    },
    "metadata": {
        "exported_from": "AlphaLab",
        "exported_at": "2026-10-18T00:00:00Z",
        "alphalab_version": "0.1.0",
        "backtest_id": "sim",
        "backtest_period": {"start": "2020-01-01", "end": "2024-12-31"},
        "performance": {
            "sharpe_ratio": 0.0,
            "sortino_ratio": 0.0,
            "total_return_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "total_trades": 0,
            "calmar_ratio": 0.0,
        },
    },
}
BUY = {"signal": "BUY", "reason": "sim"}
SELL = {"signal": "SELL", "reason": "sim"}


@pytest.fixture
def sim(monkeypatch):
    # These tests submit orders to the simulator on purpose. Without this,
    # DRY_RUN=true (as CI sets it) arms the read-only transport and every
    # submission is refused before it reaches the simulator.
    monkeypatch.setenv("ALPHALIVE_BROKER_READ_ONLY", "false")
    monkeypatch.setenv("ALPACA_HTTP_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("TRADING_PAUSED", "false")
    with AlpacaSim() as s:
        monkeypatch.setenv("ALPACA_DATA_URL", s.url)
        requests.post(s.url + "/sim/price", json={"symbol": "AAPL", "price": 100.0})
        yield s


def ctl(sim, _control, **body):
    r = requests.post(sim.url + "/sim/" + _control, json=body)
    assert r.status_code == 200, r.text


def build(sim, state_file, overrides=None, exclusive=False):
    cfg = json.loads(json.dumps(CONFIG))
    for k, v in (overrides or {}).items():
        cfg[k].update(v)
    sc = StrategySchema(**cfg)
    broker = AlpacaBroker("SIMKEY", "SIMSECRET", paper=True, base_url=sim.url)
    assert broker.connect()
    state = BotState(str(state_file), exclusive=exclusive)
    g = GlobalRiskManager(bot_state=state)
    rm = RiskManager(
        sc.risk, sc.execution, sc.strategy.name, sc.safety_limits, global_risk=g
    )
    rm.attach_state(state, "AAPL")
    g.register_strategy("AAPL", rm)
    om = OrderManager(broker, rm, sc, notifier=None, dry_run=False, state=state)
    return om, rm, state


def submit(om, signal, price=100.0, equity=100_000.0, bars=None):
    om._recent_order_index.clear()  # isolate from the 60s same-process burst guard
    return om.execute_signal("AAPL", signal, price, equity, 0, 0, current_bar=bars)


def last_coid(sim):
    return sim.client_ids()[-1]


def ledger_qty(state):
    return state.get_open_positions().get("AAPL", {}).get("qty", 0.0)


def test_accepted_partial_full_books_cumulative_fills_once(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    r = submit(om, BUY)
    assert r["status"] == "success" and r["order_status"] == "submitted"
    assert r["requested_qty"] == 100.0 and r["filled_qty"] == 0.0
    assert ledger_qty(state) == 0.0  # accepted is not filled
    coid = last_coid(sim)

    ctl(sim, "fill", client_order_id=coid, qty=40, price=100.0)
    om.sync_open_intents()
    om.sync_open_intents()  # duplicate observation of the same cumulative fill
    assert ledger_qty(state) == 40.0
    assert state.list_open_intents()[0]["status"] == "partially_filled"

    ctl(sim, "fill", client_order_id=coid, qty=60, price=101.0)
    om.sync_open_intents()
    pos = state.get_open_positions()["AAPL"]
    assert pos["qty"] == 100.0
    assert pos["entry_price"] == pytest.approx(100.6)  # (40*100 + 60*101)/100
    assert state.list_open_intents() == []
    assert rm.trades_today == 1


def test_submitted_intent_with_broker_order_id_is_persisted_to_disk(sim, tmp_path):
    """alpaca-py returns order ids as uuid.UUID; before the adapter coerced
    them to str, every save after submission failed ("Object of type UUID is
    not JSON serializable") and the on-disk intent never got its broker id.
    Found by running run.py against the simulator."""
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    on_disk = json.loads((tmp_path / "s.json").read_text())
    (intent,) = on_disk["submission_intents"].values()
    oid = sim.order(last_coid(sim))["id"]
    assert intent["broker_order_id"] == oid and intent["status"] == "submitted"


def test_rejected_and_cancelled_orders_leave_no_phantom_position(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "status", client_order_id=last_coid(sim), status="rejected")
    om.sync_open_intents()
    assert ledger_qty(state) == 0.0
    assert state.list_all_intents()[0]["status"] == "rejected"

    submit(om, BUY)
    coid = last_coid(sim)
    ctl(sim, "fill", client_order_id=coid, qty=30, price=100.0)
    ctl(sim, "status", client_order_id=coid, status="canceled")
    om.sync_open_intents()
    assert ledger_qty(state) == 30.0  # the confirmed partial survives the cancel
    assert om.broker.get_position("AAPL").qty == 30.0


def drop_next_order_response(sim):
    """The broker creates the order, then stalls past the 1s client timeout."""
    ctl(
        sim,
        "fault",
        path="/v2/orders",
        method="POST",
        mode="accept_then_drop",
        count=1,
        seconds=1.5,
    )


@pytest.mark.parametrize("duplicate_status", [409, 422])
def test_timeout_after_broker_accepts_yields_exactly_one_order(
    sim, tmp_path, duplicate_status
):
    sim.state.duplicate_status = duplicate_status
    om, rm, state = build(sim, tmp_path / "s.json")
    drop_next_order_response(sim)
    r = submit(om, BUY)
    # The retry under the SAME client_order_id is refused as a duplicate; that
    # proves the first attempt landed, so the order is recovered, not rejected.
    assert r["status"] == "success"
    assert len(sim.client_ids()) == 1
    # A later decision must not add a second order on top of the live one.
    assert submit(om, BUY)["status"] == "blocked"
    assert len(sim.client_ids()) == 1
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    assert ledger_qty(state) == 100.0


@pytest.mark.parametrize("duplicate_status", [409, 422])
def test_close_timeout_after_broker_accepts_sells_once(
    sim, tmp_path, duplicate_status
):
    sim.state.duplicate_status = duplicate_status
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    drop_next_order_response(sim)
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    sells = [o for o in sim.state.orders.values() if o["side"] == "sell"]
    assert len(sells) == 1


@pytest.mark.parametrize(
    "message", ["market is closed", "unknown symbol AAPL", "invalid qty"]
)
def test_rejected_retry_does_not_disown_an_accepted_first_attempt(
    sim, tmp_path, monkeypatch, message
):
    """The retry can be refused for a reason of its own (the market closed in
    between). The first attempt is still live and must stay tracked."""
    om, rm, state = build(sim, tmp_path / "s.json")
    create = sim.state.create_order

    def refuse_retry(body):
        if body["client_order_id"] in sim.state.by_client:
            return None, (422, {"code": 42210000, "message": message})
        return create(body)

    monkeypatch.setattr(sim.state, "create_order", refuse_retry)
    drop_next_order_response(sim)
    r = submit(om, BUY)
    assert r["status"] == "success" and r["order_status"] == "submitted"
    assert [i["status"] for i in state.list_open_intents()] == ["submitted"]
    assert os.environ["TRADING_PAUSED"] == "false"


def refuse_orders(sim, message, count=1, status=403):
    ctl(
        sim,
        "fault",
        path="/v2/orders",
        method="POST",
        mode="refuse",
        status=status,
        message=message,
        count=count,
    )


@pytest.fixture
def no_backoff(monkeypatch):
    """Skip the retry waits without touching the simulator's own delays."""
    waits = []
    monkeypatch.setattr(retry, "time", SimpleNamespace(sleep=waits.append))
    return waits


def test_refused_close_is_sent_again_on_the_next_exit_check(sim, tmp_path, no_backoff):
    """The adapter dropped the 403 status, so a refused stop-loss close was
    quarantined as "outcome unknown" and not sent again for 15 minutes."""
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()

    refuse_orders(sim, "insufficient qty available for order", count=3)
    first = om.close_position("AAPL", "stop loss")
    assert first["status"] == "error"
    assert "insufficient qty available" in first["reason"]
    assert state.list_open_intents() == []

    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    sells = [o for o in sim.state.orders.values() if o["side"] == "sell"]
    assert [float(o["qty"]) for o in sells] == [100.0]


@pytest.mark.parametrize("path", ["close", "signal"])
def test_sell_refused_for_a_moment_still_goes_out(sim, tmp_path, no_backoff, path):
    """A just-cancelled order can hold the shares for a moment."""
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()

    refuse_orders(sim, "insufficient qty available for order", count=2)
    if path == "close":
        assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    else:
        assert submit(om, SELL)["status"] == "success"
    assert no_backoff == [2, 4]
    sells = [o for o in sim.state.orders.values() if o["side"] == "sell"]
    assert len(sells) == 1


def test_refused_buy_is_rejected_without_retries(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    om.notifier = Mock()
    refuse_orders(sim, "insufficient buying power", count=5)
    r = submit(om, BUY)
    assert r["status"] == "error" and "insufficient buying power" in r["reason"]
    assert [i["status"] for i in state.list_all_intents()] == ["rejected"]
    posts = [q for q in sim.state.requests if q["method"] == "POST"]
    assert len([q for q in posts if q["path"] == "/v2/orders"]) == 1
    alert = om.notifier.send_alert.call_args.args[0]
    assert "insufficient buying power" in alert


@pytest.mark.parametrize("status,message", [(422, "invalid qty"), (403, "held")])
def test_first_attempt_refusal_needs_no_lookup(
    sim, tmp_path, no_backoff, status, message
):
    """Nothing was lost, so the refusal is certain. A failing lookup must not
    turn it into a 15-minute quarantine of the stop-loss close."""
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    lookup = "/v2/orders:by_client_order_id"
    ctl(sim, "fault", path=lookup, method="GET", mode="error500", count=99)
    refuse_orders(sim, message, status=status, count=1 if status == 422 else 3)
    assert om.close_position("AAPL", "stop loss")["status"] == "error"
    sim.state.faults.clear()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"


def test_refusal_after_a_lost_response_is_not_final_on_one_404(
    sim, tmp_path, no_backoff
):
    """The broker may not show a just-accepted order at once."""
    om, rm, state = build(sim, tmp_path / "s.json")
    real_lookup, misses = om.broker.get_order_by_client_id, []

    def lagging_lookup(client_order_id):
        misses.append(client_order_id)
        return None if len(misses) == 1 else real_lookup(client_order_id)

    om.broker.get_order_by_client_id = lagging_lookup
    drop_next_order_response(sim)
    refuse_orders(sim, "invalid qty", status=422)
    assert submit(om, BUY)["status"] == "success"
    assert len(misses) == 2
    assert submit(om, BUY)["status"] == "blocked"
    assert len(sim.client_ids()) == 1


def test_504_after_acceptance_is_not_hidden_by_the_sdk(sim, tmp_path, no_backoff):
    """alpaca-py retried a 504 by itself, so the refusal of that retry looked
    like the only answer and the accepted order was disowned."""
    om, rm, state = build(sim, tmp_path / "s.json")
    ctl(
        sim, "fault", path="/v2/orders", method="POST", mode="accept_then_error",
        status=504,
    )
    refuse_orders(sim, "invalid qty", status=422)
    assert submit(om, BUY)["status"] == "success"
    assert len(sim.client_ids()) == 1
    assert state.list_open_intents()[0]["status"] == "submitted"


@pytest.mark.parametrize("answer", [400, 401, 404, 408])
def test_lost_order_is_recovered_whatever_the_answers_in_between(
    sim, tmp_path, no_backoff, answer
):
    """The order went through but its answer was lost, the next attempt got an
    answer that says nothing about it, and the one after was refused. The order
    was then booked as rejected although it was live."""
    om, rm, state = build(sim, tmp_path / "s.json")
    drop_next_order_response(sim)
    refuse_orders(sim, "unhelpful answer", status=answer)
    refuse_orders(sim, "insufficient buying power", status=403)
    assert submit(om, BUY)["status"] == "success"
    assert len(sim.client_ids()) == 1
    assert state.list_open_intents()[0]["status"] == "submitted"


def test_408_after_acceptance_is_not_a_refusal(sim, tmp_path, no_backoff):
    om, rm, state = build(sim, tmp_path / "s.json")
    ctl(
        sim,
        "fault",
        path="/v2/orders",
        method="POST",
        mode="accept_then_error",
        status=408,
    )
    refuse_orders(sim, "insufficient buying power", status=403)
    assert submit(om, BUY)["status"] == "success"
    assert state.list_open_intents()[0]["status"] == "submitted"


def test_recovered_close_that_already_died_is_an_error(sim, tmp_path, no_backoff):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    om.notifier = Mock()
    real_order = om.broker.place_market_order

    def rejected_at_once(**kwargs):
        order = real_order(**kwargs)
        ctl(sim, "status", client_order_id=last_coid(sim), status="rejected")
        return om.broker.get_order_by_client_id(last_coid(sim)) or order

    om.broker.place_market_order = rejected_at_once
    r = om.close_position("AAPL", "stop loss")
    assert (r["status"], r["fill_status"]) == ("error", "rejected")
    om.notifier.send_error_alert.assert_called_once()
    om.broker.place_market_order = real_order
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"


@pytest.mark.parametrize("second", ["close", "signal"])
def test_two_threads_closing_one_position_sell_once(sim, tmp_path, second):
    """/close_all runs on the Telegram thread and can meet an exit check or a
    strategy SELL. Two sells for one position could open a short."""
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    ctl(sim, "fault", path="/v2/positions", method="GET", mode="delay", count=2, seconds=0.2)
    actions = [
        lambda: om.close_position("AAPL", "stop loss"),
        (lambda: om.close_position("AAPL", "manual"))
        if second == "close"
        else (lambda: submit(om, SELL)),
    ]
    with ThreadPoolExecutor(2) as pool:
        [f.result(timeout=20) for f in [pool.submit(a) for a in actions]]
    sells = [o for o in sim.state.orders.values() if o["side"] == "sell"]
    assert len(sells) == 1


def test_buy_is_not_sent_when_its_intent_cannot_be_saved(sim, tmp_path, monkeypatch):
    """Without the record on disk a crash would forget the live order and the
    next start could buy again."""
    om, rm, state = build(sim, tmp_path / "s.json")
    om.notifier = Mock()
    monkeypatch.setattr(state, "save", lambda: False)  # disk full
    r = submit(om, BUY)
    assert r["status"] == "error" and r["retryable_before_submission"] is True
    assert sim.client_ids() == [] and state.list_open_intents() == []
    om.notifier.send_error_alert.assert_called_once()
    monkeypatch.undo()


def test_exit_is_sent_even_when_its_intent_cannot_be_saved(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    state.save = lambda: False
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"


def test_duplicate_refusal_with_failed_lookup_is_quarantined(
    sim, tmp_path, monkeypatch
):
    """A duplicate refusal proves an order exists. If it cannot be fetched the
    outcome is unknown, never rejected."""
    om, rm, state = build(sim, tmp_path / "s.json")
    monkeypatch.setattr(retry, "time", Mock())
    drop_next_order_response(sim)
    ctl(
        sim,
        "fault",
        path="/v2/orders:by_client_order_id",
        method="GET",
        mode="error404",
        count=1,
    )
    assert submit(om, BUY)["status"] == "error"
    assert [i["status"] for i in state.list_open_intents()] == ["uncertain"]
    # The next sync finds the order and the position is tracked again.
    om.sync_open_intents()
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    assert ledger_qty(state) == 100.0


def test_unrecoverable_ambiguity_quarantines_then_abandons_after_grace(
    sim, tmp_path, monkeypatch
):
    om, rm, state = build(sim, tmp_path / "s.json")
    # Every submit attempt fails with 5xx: the broker never creates the order.
    ctl(sim, "fault", path="/v2/orders", method="POST", mode="error500", count=10)
    monkeypatch.setattr("time.sleep", lambda s: None)
    r = submit(om, BUY)
    assert r["status"] == "error"
    assert state.list_all_intents()[0]["status"] == "uncertain"
    blocked = submit(om, BUY)
    assert blocked["status"] == "blocked"  # quarantined: no blind resubmit
    monkeypatch.setenv("ALPHALIVE_UNKNOWN_ORDER_GRACE_SECONDS", "0")
    om.notifier = Mock()
    om.sync_open_intents()
    om.notifier.send_alert.assert_called_once()
    assert state.list_all_intents()[0]["status"] == "abandoned"
    assert ledger_qty(state) == 0.0


def test_time_an_order_has_been_missing_survives_a_restart(sim, tmp_path, monkeypatch):
    """Started anew each time, the grace period would never end and the ticker
    would stay locked."""
    monkeypatch.setenv("ALPHALIVE_UNKNOWN_ORDER_GRACE_SECONDS", "900")
    om, rm, state = build(sim, tmp_path / "s.json")
    lost = state.create_submission_intent("AAPL", "BUY", 5, "market")
    state.update_submission_intent(lost["intent_id"], status="submitting")
    om.sync_open_intents()
    since = state.get_submission_intent(lost["intent_id"])["not_found_since"]
    om, rm, state = build(sim, tmp_path / "s.json")
    om.sync_open_intents()
    kept = state.get_submission_intent(lost["intent_id"])
    assert (kept["status"], kept["not_found_since"]) == ("uncertain", since)


@pytest.mark.parametrize("filled,keep_broker_id", [(0, True), (40, True), (40, False)])
def test_missing_confirmed_close_cannot_be_replaced_after_grace(
    sim, tmp_path, monkeypatch, filled, keep_broker_id
):
    from datetime import datetime, timedelta
    from unittest.mock import Mock
    from zoneinfo import ZoneInfo

    from alphalive.execution import order_manager

    path = tmp_path / "s.json"
    om, _, state = build(sim, path, exclusive=True)
    assert submit(om, BUY)["status"] == "success"
    entry_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=entry_id, qty=100, price=100)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    close_id = last_coid(sim)
    if filled:
        ctl(sim, "fill", client_order_id=close_id, qty=filled, price=101)
        om.sync_open_intents()
    intent = state.get_open_intent("AAPL", "CLOSE")
    assert intent["broker_order_id"]
    assert intent["filled_qty_applied"] == filled
    if not keep_broker_id:
        state.update_submission_intent(intent["intent_id"], broker_order_id=None)
    state.close()

    om, risk, restored = build(sim, path, exclusive=True)
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(
        2026, 11, 27, 9, 45, tzinfo=ZoneInfo("America/New_York")
    )
    monkeypatch.setattr(order_manager, "datetime", clock)
    monkeypatch.setenv("ALPHALIVE_UNKNOWN_ORDER_GRACE_SECONDS", "60")
    ctl(
        sim,
        "fault",
        path="/v2/orders:by_client_order_id",
        method="GET",
        mode="error404",
        count=2,
    )
    assert om.close_position("AAPL", "within grace")["status"] == "blocked"
    clock.now.return_value += timedelta(seconds=61)
    retry_close = om.close_position("AAPL", "after grace")
    assert sim.order(close_id)["status"] == (
        "partially_filled" if filled else "accepted"
    )
    assert ledger_qty(restored) == 100 - filled
    assert sim.client_ids() == [entry_id, close_id]
    assert retry_close["status"] == "blocked"
    pending = restored.get_open_intent("AAPL", "CLOSE")
    assert pending["intent_id"] == intent["intent_id"]
    assert pending["status"] == "uncertain"
    assert pending["filled_qty_applied"] == filled

    ctl(sim, "fill", client_order_id=close_id, qty=100 - filled, price=102)
    om.sync_open_intents()
    assert om.sync_open_intents() == []
    assert ledger_qty(restored) == 0
    assert risk.daily_pnl == pytest.approx(200 - filled)
    assert sim.client_ids() == [entry_id, close_id]
    restored.close()


@pytest.mark.parametrize("signal", [BUY, SELL], ids=["BUY", "SELL"])
def test_protective_close_defers_while_confirmed_strategy_order_is_missing(
    sim, tmp_path, signal
):
    om, _, state = build(sim, tmp_path / "s.json")
    if signal == SELL:
        assert submit(om, BUY)["status"] == "success"
        ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100)
        om.sync_open_intents()
    assert submit(om, signal)["status"] == "success"
    strategy_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=strategy_id, qty=40, price=101)
    om.sync_open_intents()
    strategy_orders = sim.client_ids()
    remaining_qty = 60 if signal == SELL else 40
    ctl(
        sim,
        "fault",
        path="/v2/orders:by_client_order_id",
        method="GET",
        mode="error404",
        count=2,
    )

    for _ in range(2):
        close = om.close_position("AAPL", "stop loss")
        assert sim.client_ids() == strategy_orders
        assert sim.order(strategy_id)["status"] == "partially_filled"
        assert ledger_qty(state) == remaining_qty
        assert state.get_open_intent("AAPL", signal["signal"])["status"] == "uncertain"
        assert (close["status"], close["fill_status"]) == ("blocked", "uncertain")

    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    if signal == BUY:
        assert sim.order(strategy_id)["status"] == "canceled"
        assert sim.client_ids() == [*strategy_orders, last_coid(sim)]
    else:
        assert sim.client_ids() == strategy_orders
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=remaining_qty, price=102)
    order_ids = sim.client_ids()
    assert om.close_position("AAPL", "stop loss")["status"] == "success"
    assert ledger_qty(state) == 0
    assert sim.client_ids() == order_ids


def test_restart_while_order_pending_books_fill_once_on_recovery(sim, tmp_path):
    from alphalive import main as main_module

    om, rm, state = build(sim, tmp_path / "s.json", exclusive=True)
    submit(om, BUY)
    coid = last_coid(sim)
    state.close()  # process "dies" with the order still accepted
    del om, rm, state

    ctl(sim, "fill", client_order_id=coid, qty=100, price=99.5)  # fills while down

    om2, rm2, state2 = build(sim, tmp_path / "s.json", exclusive=True)
    main_module._reconcile_open_submission_intents({"AAPL": om2}, state2, _Notifier())
    main_module._sync_position_ledger(
        om2.broker, state2, _Notifier()
    )  # nothing to adopt
    assert ledger_qty(state2) == 100.0
    assert state2.get_open_positions()["AAPL"]["entry_price"] == pytest.approx(99.5)
    assert rm2.trades_today == 1  # restored from persisted counters, not reset
    om2.sync_open_intents()
    assert ledger_qty(state2) == 100.0


@pytest.mark.parametrize(
    "terminal_status, total_qty", [("filled", 100), ("canceled", 70)]
)
def test_restart_retains_unpriced_terminal_fill(
    sim, tmp_path, terminal_status, total_qty
):
    path = tmp_path / "s.json"
    om, _, state = build(sim, path, exclusive=True)
    ctl(
        sim,
        "fault",
        path="/v2/orders",
        method="POST",
        mode="accept_then_drop",
        count=1,
        seconds=3,
    )
    submitted = submit(om, BUY)
    assert submitted["status"] == "success"
    coid = last_coid(sim)
    mutations = _mutations_seen(sim)
    ctl(sim, "fill", client_order_id=coid, qty=40, price=100)
    om.sync_open_intents()
    assert ledger_qty(state) == 40
    state.close()

    restored, _, persisted = build(sim, path, exclusive=True)
    ctl(sim, "fill", client_order_id=coid, qty=total_qty - 40, price=102)
    ctl(sim, "status", client_order_id=coid, status=terminal_status)
    ctl(sim, "report", client_order_id=coid, filled_avg_price=None)
    [unpriced] = restored.sync_open_intents()
    assert unpriced["action"] == "quarantine"
    intent = persisted.get_open_intent("AAPL", "BUY")
    assert intent["status"] == "uncertain"
    assert intent["broker_order_id"] == submitted["order_id"]
    assert intent["client_order_id"] == coid
    assert intent["filled_qty_applied"] == ledger_qty(persisted) == 40
    assert intent["filled_value_applied"] == 4000
    persisted.close()

    # The stale cancellation agrees with the ledger cursor, but predates
    # the newer terminal quantity. A restart must preserve that evidence.
    restored, _, persisted = build(sim, path, exclusive=True)
    ctl(
        sim,
        "report",
        client_order_id=coid,
        status="canceled",
        filled_qty=40,
        filled_avg_price=100,
    )
    blocked = submit(restored, SELL)
    assert blocked["status"] == "blocked"
    assert "in flight/unresolved" in blocked["reason"]
    assert persisted.get_open_intent("AAPL", "BUY")["status"] == "uncertain"
    assert ledger_qty(persisted) == 40

    [complete] = restored.sync_open_intents()
    expected_status = "filled" if terminal_status == "filled" else "cancelled"
    assert complete["detail"] == expected_status
    assert restored.sync_open_intents() == []
    assert ledger_qty(persisted) == total_qty
    expected_value = 4000 + (total_qty - 40) * 102
    assert persisted.get_open_positions()["AAPL"]["entry_price"] == pytest.approx(
        expected_value / total_qty
    )
    assert [fill["delta_qty"] for fill in restored.fill_events] == [total_qty - 40]
    assert sim.client_ids() == [coid]
    assert _mutations_seen(sim) == mutations
    persisted.close()


@pytest.mark.parametrize("side", ["BUY", "CLOSE"])
def test_submit_retains_unpriced_terminal_fill(sim, tmp_path, monkeypatch, side):
    om, risk, state = build(sim, tmp_path / "s.json")
    if side == "CLOSE":
        assert submit(om, BUY)["status"] == "success"
        ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100)
        om.sync_open_intents()
    original = sim.state.create_order

    def fill_before_reply(body):
        order, error = original(body)
        if error is None:
            coid = order["client_order_id"]
            sim.state.fill(coid, order["qty"], 97)
            sim.state.report_overrides[coid] = {"filled_avg_price": None}
        return order, error

    monkeypatch.setattr(sim.state, "create_order", fill_before_reply)
    close = side == "CLOSE"
    result = om.close_position("AAPL", "stop loss") if close else submit(om, BUY)
    assert result["status"] == ("blocked" if close else "success")
    assert result["fill_status" if close else "order_status"] == "uncertain"
    assert result["filled_qty"] == 0
    assert result["filled_price"] is None
    pending = state.get_open_intent("AAPL", side)
    assert pending["broker_order_id"] == result["order_id"]
    assert pending["client_order_id"] == last_coid(sim)
    assert pending["filled_qty_applied"] == 0
    assert ledger_qty(state) == (100 if close else 0)

    [complete] = om.sync_open_intents()
    assert complete["outcome" if close else "action"] == (
        "success" if close else "filled"
    )
    assert om.sync_open_intents() == []
    assert len(sim.client_ids()) == (2 if close else 1)
    assert ledger_qty(state) == (0 if close else 100)
    if close:
        assert risk.daily_pnl == pytest.approx(-300)
    else:
        assert state.get_open_positions()["AAPL"]["entry_price"] == pytest.approx(97)


def test_duplicate_and_out_of_order_fill_reports_never_double_count(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    coid = last_coid(sim)
    ctl(sim, "fill", client_order_id=coid, qty=70, price=100.0)
    om.sync_open_intents()
    # stale report (older, smaller cumulative fill) arrives after the newer one
    ctl(
        sim,
        "report",
        client_order_id=coid,
        filled_qty=20,
        filled_avg_price=100.0,
        status="partially_filled",
    )
    om.sync_open_intents()
    assert ledger_qty(state) == 70.0
    ctl(sim, "fill", client_order_id=coid, qty=30, price=100.0)
    for _ in range(3):
        om.sync_open_intents()
    assert ledger_qty(state) == 100.0


def test_buy_sell_then_genuinely_new_buy_is_executed(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    submit(om, SELL, price=105.0)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=105.0)
    om.sync_open_intents()
    assert ledger_qty(state) == 0.0
    assert rm.daily_pnl == pytest.approx(500.0)

    r = submit(om, BUY, price=90.0)
    assert r["status"] == "success" and not r.get("recovered")
    assert len(sim.client_ids()) == 3  # the third decision reached the broker
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=r["requested_qty"], price=90.0)
    om.sync_open_intents()
    assert ledger_qty(state) == r["requested_qty"]


def test_add_on_buy_respects_cumulative_cap(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)  # 10% of 100k at $100 = 100 shares
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    r = submit(om, BUY)
    assert r["status"] == "blocked"  # existing 10k position already uses the cap
    assert len(sim.client_ids()) == 1
    ctl(sim, "price", symbol="AAPL", price=80.0)  # position now worth 8k
    r2 = submit(om, BUY, price=80.0)
    assert r2["status"] == "success"
    assert r2["requested_qty"] == pytest.approx(25.0)  # 2k headroom / $80


def test_repeated_losing_round_trips_trip_breaker_and_loss_limit(sim, tmp_path):
    om, rm, state = build(
        sim, tmp_path / "s.json", {"risk": {"max_daily_loss_pct": 1.0}}
    )
    for i in range(3):
        r = submit(om, BUY, price=100.0)
        assert r["status"] == "success", r
        ctl(
            sim,
            "fill",
            client_order_id=last_coid(sim),
            qty=r["requested_qty"],
            price=100.0,
        )
        om.sync_open_intents()
        ctl(sim, "price", symbol="AAPL", price=96.0)
        submit(om, SELL, price=96.0)
        ctl(
            sim,
            "fill",
            client_order_id=last_coid(sim),
            qty=r["requested_qty"],
            price=96.0,
        )
        om.sync_open_intents()
        ctl(sim, "price", symbol="AAPL", price=100.0)
    assert rm.consecutive_losses == 3
    assert rm.trading_paused_by_circuit_breaker is True
    assert rm.daily_pnl == pytest.approx(-1200.0)  # 3 x 100 sh x -$4
    assert rm.trades_today == 6
    blocked = submit(om, BUY)
    assert blocked["status"] == "blocked"
    assert "loss" in blocked["reason"].lower() or "circuit" in blocked["reason"].lower()
    # persisted: a "restart" restores the same limits
    rm_restarted = RiskManager(
        om.config.risk, om.config.execution, "x", om.config.safety_limits
    )
    rm_restarted.attach_state(state, "AAPL")
    assert rm_restarted.trading_paused_by_circuit_breaker is True
    assert rm_restarted.daily_pnl == pytest.approx(-1200.0)


def test_max_trades_per_day_counts_strategy_orders_but_never_blocks_exits(
    sim, tmp_path
):
    om, rm, state = build(
        sim, tmp_path / "s.json", {"safety_limits": {"max_trades_per_day": 3}}
    )

    def round_leg(signal, price=100.0):
        r = submit(om, signal, price=price)
        assert r["status"] == "success", r
        ctl(
            sim,
            "fill",
            client_order_id=last_coid(sim),
            qty=r["requested_qty"],
            price=price,
        )
        om.sync_open_intents()

    round_leg(BUY)
    round_leg(SELL)
    round_leg(BUY)
    assert rm.trades_today == 3
    # limit reached: the exit is still allowed (exposure-reducing) ...
    round_leg(SELL)
    assert ledger_qty(state) == 0.0
    # ... a new entry is not
    assert submit(om, BUY)["status"] == "blocked"


def test_cooldown_counts_completed_bars_not_window_length(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json", {"execution": {"cooldown_bars": 2}})
    idx = pd.bdate_range("2026-10-01", periods=200, tz="America/New_York")
    submit(om, BUY, bars=idx)
    ctl(sim, "status", client_order_id=last_coid(sim), status="rejected")
    om.sync_open_intents()
    assert submit(om, BUY, bars=idx)["status"] == "blocked"  # same bar
    assert (
        submit(
            om,
            BUY,
            bars=idx[1:].append(pd.DatetimeIndex([idx[-1] + pd.offsets.BDay(1)])),
        )["status"]
        == "blocked"
    )  # 1 new bar
    two_later = idx[2:].append(
        pd.DatetimeIndex([idx[-1] + pd.offsets.BDay(1), idx[-1] + pd.offsets.BDay(2)])
    )
    assert submit(om, BUY, bars=two_later)["status"] == "success"


def test_close_position_partial_then_full_books_realised_pnl_once(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    res = om.close_position("AAPL", "stop loss")
    assert res["status"] == "pending"
    coid = last_coid(sim)
    ctl(sim, "fill", client_order_id=coid, qty=50, price=97.0)
    om.sync_open_intents()
    assert ledger_qty(state) == 50.0
    ctl(sim, "fill", client_order_id=coid, qty=50, price=96.0)
    ctl(sim, "report", client_order_id=coid, filled_avg_price=None)
    assert om.close_position("AAPL", "stop loss")["status"] == "blocked"
    pending = state.get_open_intent("AAPL", "CLOSE")
    assert pending["client_order_id"] == coid
    assert pending["filled_qty_applied"] == ledger_qty(state) == 50
    assert rm.daily_pnl == pytest.approx(-150)

    om.sync_open_intents()
    assert om.sync_open_intents() == []
    assert len(sim.client_ids()) == 2
    assert ledger_qty(state) == 0.0
    assert rm.daily_pnl == pytest.approx(-350.0)  # 50*-3 + 50*-4, once
    assert rm.consecutive_losses == 1


def test_second_process_cannot_take_the_same_execution_state(tmp_path):
    state_file = tmp_path / "shared.json"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {os.getcwd()!r})
            from alphalive.state import BotState
            s = BotState({str(state_file)!r}, exclusive=True)
            s.create_submission_intent("AAPL", "BUY", 1, "market")
            print("held", flush=True)
            time.sleep(30)
        """),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(StateLockError):
            BotState(str(state_file), exclusive=True)
        # the holder's durable intent is intact on disk
        assert len(BotState(str(state_file)).list_all_intents()) == 1
    finally:
        holder.kill()
        holder.wait()
    # once the owner is gone (even killed), the lock is free again
    s = BotState(str(state_file), exclusive=True)
    s.close()


class _Notifier:
    def send_alert(self, *a, **k):
        pass

    send_error_alert = send_alert
    send_position_closed_notification = send_alert


# ---------------------------------------------------------------------------
# Batch 2: pause policy, completed bars / adjustment, corporate actions
# ---------------------------------------------------------------------------


def test_pause_cancels_open_entry_order_and_keeps_partial(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    coid = last_coid(sim)
    ctl(sim, "fill", client_order_id=coid, qty=30, price=100.0)
    om.sync_open_intents()
    assert om.cancel_open_entry_orders("dashboard kill switch") == 1
    assert sim.order(coid)["status"] == "canceled"
    assert state.list_open_intents() == []
    assert ledger_qty(state) == 30.0  # the executed part is kept and booked


def test_pause_leaves_sells_and_other_tickers_alone(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    submit(om, SELL)
    sell = last_coid(sim)
    other = state.create_submission_intent("MSFT", "BUY", 1, "market")
    state.update_submission_intent(
        other["intent_id"], status="submitted", broker_order_id="msft-order"
    )
    assert not om.has_open_entry_order()
    assert om.cancel_open_entry_orders("dashboard kill switch") == 0
    assert sim.order(sell)["status"] not in ("canceled", "pending_cancel")


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_order_the_broker_never_got_does_not_hold_a_close_back(sim, tmp_path, side):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    lost = state.create_submission_intent("AAPL", side, 5, "market")
    state.update_submission_intent(lost["intent_id"], status="uncertain")
    sent = len(sim.state.orders)
    result = om.close_position("AAPL", reason="Stop loss")
    assert result["status"] == "pending"  # sent, waiting for its fill
    assert len(sim.state.orders) == sent + 1
    assert sim.order(last_coid(sim))["side"] == "sell"


def _daily_bars(n, end_date, start_price=100.0):
    days = pd.bdate_range(end=end_date, periods=n)
    bars = []
    for i, d in enumerate(days):
        px = start_price + i * 0.1
        bars.append(
            {
                "t": f"{d.date()}T04:00:00Z",
                "o": px,
                "h": px + 1,
                "l": px - 1,
                "c": px,
                "v": 1_000_000,
            }
        )
    return bars


class _FrozenDT(__import__("datetime").datetime):
    frozen = None

    @classmethod
    def now(cls, tz=None):
        return cls.frozen.astimezone(tz) if tz else cls.frozen


def test_market_data_uses_completed_split_adjusted_bars_via_adapter(sim, monkeypatch):
    from zoneinfo import ZoneInfo
    import alphalive.data.market_data as md

    et = ZoneInfo("America/New_York")
    # 260 sessions ending TODAY (2026-10-15, a Thursday); today's bar is partial
    ctl(sim, "bars", symbol="AAPL", bars=_daily_bars(260, "2026-10-15"))
    ctl(sim, "split", symbol="AAPL", ratio=4, date="2026-09-01T00:00:00Z")
    _FrozenDT.frozen = _FrozenDT(2026, 10, 15, 9, 35, tzinfo=et)
    monkeypatch.setattr(md, "datetime", _FrozenDT)

    f = md.MarketDataFetcher("SIMKEY", "SIMSECRET")
    df = f.get_latest_bars("AAPL", "1Day", lookback_bars=200)
    assert str(df.index[-1].date()) == "2026-10-14"  # partial 10-15 bar dropped
    jumps = df["close"].pct_change().abs().max()
    assert jumps < 0.01  # adjusted history: no -75% "crash" at the split
    # the executable price is the RAW post-split trade, not an adjusted bar
    ctl(sim, "price", symbol="AAPL", price=31.0)
    assert f.get_current_price("AAPL") == 31.0

    # after the close, today's bar is complete and used
    f.clear_cache()
    _FrozenDT.frozen = _FrozenDT(2026, 10, 15, 16, 5, tzinfo=et)
    df2 = f.get_latest_bars("AAPL", "1Day", lookback_bars=200)
    assert str(df2.index[-1].date()) == "2026-10-15"


def test_broker_split_rescales_raw_bookkeeping_without_false_exit(sim, tmp_path):
    from alphalive import main as main_module

    om, rm, state = build(
        sim,
        tmp_path / "s.json",
        {
            "risk": {
                "trailing_stop_enabled": True,
                "trailing_stop_pct": 5.0,
                "stop_loss_pct": 10.0,
                "take_profit_pct": 50.0,
            }
        },
    )
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    state.set_position_high("AAPL", 110.0)
    ctl(sim, "price", symbol="AAPL", price=105.0)
    ctl(
        sim, "split", symbol="AAPL", ratio=4, date="2026-10-15T00:00:00Z"
    )  # price -> 26.25

    md = type(
        "MD",
        (),
        {"get_current_price": lambda self, t: om.broker.get_position(t).current_price},
    )()
    n_orders = len(sim.client_ids())
    main_module._run_exit_checks(
        om.broker,
        md,
        {"AAPL": om},
        state,
        type("C", (), {"dry_run": False})(),
        _Notifier(),
        om.risk.global_risk,
        None,
    )
    assert len(sim.client_ids()) == n_orders  # no false trailing-stop/stop-loss exit
    pos = state.get_open_positions()["AAPL"]
    assert pos["qty"] == 400.0 and pos["entry_price"] == pytest.approx(25.0)
    assert state.get_position_high("AAPL") == pytest.approx(27.5)


def test_protective_close_cancels_working_entry_then_closes_confirmed_qty(
    sim, tmp_path
):
    """Regression (2026-10 review): a stop-loss while the entry BUY was still
    partially filled and working sold the partial position while the BUY kept
    filling, leaving the CLOSE "filled but not flat" and quarantined. The
    entry is now cancelled first and only the confirmed quantity is sold."""
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    buy_coid = last_coid(sim)
    ctl(sim, "fill", client_order_id=buy_coid, qty=30, price=100.0)
    om.sync_open_intents()

    res = om.close_position("AAPL", "stop loss")
    assert sim.order(buy_coid)["status"] == "canceled"
    close_coid = last_coid(sim)
    assert close_coid != buy_coid and res["status"] == "pending"
    assert float(sim.order(close_coid)["qty"]) == 30.0
    ctl(sim, "fill", client_order_id=close_coid, qty=30, price=97.0)
    om.sync_open_intents()
    assert ledger_qty(state) == 0.0
    assert state.list_open_intents() == []
    assert rm.daily_pnl == pytest.approx(-90.0)


def test_protective_close_does_not_double_sell_while_strategy_sell_works(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    submit(om, SELL)
    sell_coid = last_coid(sim)
    n = len(sim.client_ids())

    res = om.close_position("AAPL", "stop loss")
    assert res["status"] == "pending" and "already working" in res["reason"]
    assert len(sim.client_ids()) == n  # no second sell order

    ctl(sim, "fill", client_order_id=sell_coid, qty=100, price=98.0)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["fill_status"] == "already_flat"
    assert len(sim.client_ids()) == n


def test_error_after_broker_accepts_never_marks_the_live_order_rejected(
    sim, tmp_path, monkeypatch
):
    """Regression (2026-10 review): a ValueError raised by local bookkeeping
    after the broker accepted the order was classified as a definite
    rejection - the intent went terminal, later fills were never booked and
    a re-signal could place a second order."""
    om, rm, state = build(sim, tmp_path / "s.json")
    real = om._apply_order_progress
    calls = {"n": 0}

    def flaky(intent, order):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("local bookkeeping failure")
        return real(intent, order)

    monkeypatch.setattr(om, "_apply_order_progress", flaky)
    submit(om, BUY)
    coid = last_coid(sim)
    (intent,) = state.list_open_intents()
    assert intent["status"] == "submitted"
    assert intent["broker_order_id"] == sim.order(coid)["id"]

    submit(om, BUY)  # re-signal while the order is still live
    assert len(sim.client_ids()) == 1
    ctl(sim, "fill", client_order_id=coid, qty=100, price=100.0)
    om.sync_open_intents()
    assert ledger_qty(state) == 100.0


# --- read-only transport guard (2026-10-19) ---------------------------------


def _mutations_seen(sim):
    reqs = requests.get(sim.url + "/sim/state").json()["requests"]
    return [
        (r["method"], r["path"])
        for r in reqs
        if r["path"].startswith("/v2/") and r["method"] not in ("GET", "HEAD")
    ]


@pytest.mark.parametrize(
    "final_price,settled_pnl,expected_posts",
    [(95.0, -465.0, 2), (100.0, -140.0, 3)],
    ids=["loss-limit-crossed", "entry-still-eligible"],
)
def test_buy_checks_risk_after_reconciling_pending_close(
    sim, tmp_path, final_price, settled_pnl, expected_posts
):
    path = tmp_path / "s.json"
    overrides = {"risk": {"max_daily_loss_pct": 0.3}}
    om, _, state = build(sim, path, overrides, exclusive=True)
    assert submit(om, BUY)["status"] == "success"
    entry_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=entry_id, qty=100, price=100.0)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    close_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=close_id, qty=35, price=96.0)
    om.sync_open_intents()
    state.close()

    om, risk, state = build(sim, path, overrides, exclusive=True)
    assert risk.daily_pnl == pytest.approx(-140.0)
    assert ledger_qty(state) == 65.0
    assert sim.client_ids() == [entry_id, close_id]
    assert _mutations_seen(sim) == [("POST", "/v2/orders")] * 2

    # The final fill is visible at the broker, but the BUY's own sync must book it.
    ctl(sim, "fill", client_order_id=close_id, qty=65, price=final_price)
    equity = om.broker.get_account().equity
    assert om.broker.get_position("AAPL") is None
    result = om.execute_signal("AAPL", BUY, 80.0, equity, 0, 0)
    assert risk.daily_pnl == pytest.approx(settled_pnl)
    assert ledger_qty(state) == 0.0
    assert _mutations_seen(sim) == [("POST", "/v2/orders")] * expected_posts
    assert len(sim.client_ids()) == len(state.list_all_intents()) == expected_posts

    if expected_posts == 3:
        assert result["status"] == "success" and result["order_status"] == "submitted"
        (intent,) = state.list_open_intents()
        assert intent["side"] == "BUY"
        assert intent["client_order_id"] == last_coid(sim)
        state.close()
        return

    assert result["status"] == "blocked" and "Daily loss limit hit" in result["reason"]
    assert state.list_open_intents() == []
    state.close()

    om, risk, state = build(sim, path, overrides, exclusive=True)
    assert risk.daily_pnl == pytest.approx(-465.0)
    assert om.execute_signal("AAPL", BUY, 80.0, equity, 0, 0) == result
    assert sim.client_ids() == [entry_id, close_id]
    assert _mutations_seen(sim) == [("POST", "/v2/orders")] * 2
    state.close()


@pytest.fixture
def partially_closed_trade(sim, tmp_path):
    path = tmp_path / "s.json"
    overrides = {"risk": {"max_daily_loss_pct": 0.3}}
    om, _, state = build(sim, path, overrides, exclusive=True)
    start = len(sim.state.requests)
    assert submit(om, BUY)["status"] == "success"
    assert not any(r["path"] == "/v2/account" for r in sim.state.requests[start:])
    entry_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=entry_id, qty=100, price=100.0)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    close_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=close_id, qty=40, price=98.0)
    om.sync_open_intents()
    state.close()
    om, risk, state = build(sim, path, overrides, exclusive=True)
    try:
        assert risk.daily_pnl == pytest.approx(-80.0)
        yield om, risk, state, [entry_id, close_id]
    finally:
        state.close()


def test_buy_refreshes_equity_when_reconciliation_books_a_fill(
    sim, partially_closed_trade
):
    om, risk, state, order_ids = partially_closed_trade
    stale_equity = om.broker.get_account().equity
    assert stale_equity == pytest.approx(99_920.0)
    assert risk.global_risk.check_global_daily_loss(stale_equity, 0.3)[0]
    ctl(sim, "fill", client_order_id=order_ids[-1], qty=60, price=96.34)
    assert sim.state.cash == pytest.approx(99_700.40)
    assert sim.state.cash * 0.003 < 299.60 < stale_equity * 0.003
    start = len(sim.state.requests)

    result = submit(om, BUY, equity=stale_equity)

    assert risk.daily_pnl == pytest.approx(-299.60)
    assert state.state["daily_pnl"] == pytest.approx(-299.60)
    assert not risk.global_risk.is_trading_halted()
    assert result["status"] == "blocked" and "Daily loss limit hit" in result["reason"]
    assert state.list_open_intents() == []
    assert sim.client_ids() == order_ids
    assert _mutations_seen(sim) == [("POST", "/v2/orders")] * 2
    assert len(state.list_all_intents()) == 2
    assert sum(r["path"] == "/v2/account" for r in sim.state.requests[start:]) == 1


@pytest.mark.parametrize("timeframe", ["1Day", "1Week"])
def test_main_retries_after_restart_when_post_reconcile_equity_refresh_fails(
    sim, partially_closed_trade, monkeypatch, caplog, timeframe
):
    om, risk, state, order_ids = partially_closed_trade
    now = datetime(2024, 1, 2, 9, 40, tzinfo=main.ET)
    week_key = main._iso_week_key(now)
    morning_checks_done = set()
    market_data = Mock()
    market_data.get_latest_bars.return_value = pd.DataFrame(
        {"open": [80.0, 80.0], "close": [80.0, 80.0]},
        index=pd.date_range(end=now, periods=2),
    )
    market_data.get_current_price.return_value = 80.0
    engine = Mock()
    engine.generate_signal.return_value = {**BUY, "confidence": 1.0}
    engine.get_state.return_value = {}

    def check(manager, bot_state, guard):
        main._check_signal_for_strategy(
            manager.config.model_copy(update={"timeframe": timeframe}),
            now,
            guard,
            {},
            market_data,
            {"AAPL": engine},
            {"AAPL": manager},
            None,
            manager.broker,
            Mock(),
            manager.risk.global_risk,
            bot_state,
        )

    get_all_positions = om.broker.get_all_positions

    def positions_after_close_fill():
        ctl(sim, "fill", client_order_id=order_ids[-1], qty=60, price=99.0)
        ctl(sim, "fault", path="/v2/account", method="GET", mode="error404", count=1)
        return get_all_positions()

    # Finish the pending close just after main reads equity. Only the refresh
    # inside execute_signal sees the one-shot HTTP 404.
    with monkeypatch.context() as patch:
        patch.setattr(om.broker, "get_all_positions", positions_after_close_fill)
        check(om, state, morning_checks_done)

    assert "Equity refresh failed" in caplog.text and "40410000" in caplog.text
    assert risk.daily_pnl == pytest.approx(-140.0)
    assert _mutations_seen(sim) == [("POST", "/v2/orders")] * 2
    assert len(state.list_all_intents()) == 2
    assert state.get_daily_eval_date("AAPL") is None
    assert state.get_weekly_eval_key("AAPL") is None
    engine.sync_position.assert_called_once_with(False, entry_price=0.0, peak_price=0.0)
    assert morning_checks_done == {"AAPL"}
    check(om, state, morning_checks_done)
    engine.generate_signal.assert_called_once()
    if timeframe == "1Week":
        assert state.try_begin_weekly_eval("AAPL", week_key)
        state.end_weekly_eval("AAPL", week_key)

    state.close()
    restarted, _, restored = build(
        sim, state.state_file, {"risk": {"max_daily_loss_pct": 0.3}}, exclusive=True
    )
    try:
        check(restarted, restored, set())
        assert _mutations_seen(sim) == [("POST", "/v2/orders")] * 3
        assert engine.generate_signal.call_count == 2
        if timeframe == "1Day":
            assert restored.get_daily_eval_date("AAPL") == now.date().isoformat()
        else:
            assert restored.get_weekly_eval_key("AAPL") == week_key
    finally:
        restored.close()


def test_main_rechecks_portfolio_loss_after_same_call_close_fill(
    sim, partially_closed_trade, caplog
):
    om, risk, state, order_ids = partially_closed_trade
    global_risk = risk.global_risk
    other_risk = RiskManager(
        om.config.risk, om.config.execution, "other", om.config.safety_limits
    )
    other_risk.record_trade("MSFT", -200.0)
    global_risk.register_strategy("MSFT", other_risk)
    assert risk.daily_pnl + other_risk.daily_pnl == pytest.approx(-280.0)
    ctl(sim, "fill", client_order_id=order_ids[-1], qty=60, price=99.0)
    assert sim.state.cash * 0.003 == pytest.approx(299.58)

    market_data = Mock()
    market_data.get_latest_bars.return_value = pd.DataFrame(
        {"open": [80.0, 80.0], "close": [80.0, 80.0]},
        index=pd.date_range("2024-01-01", periods=2),
    )
    market_data.get_current_price.return_value = 80.0
    engine = Mock()
    engine.generate_signal.return_value = {**BUY, "confidence": 1.0}
    engine.get_state.return_value = {}
    start = len(sim.state.requests)

    main._check_signal_for_strategy(
        om.config,
        datetime(2024, 1, 2, 9, 40, tzinfo=main.ET),
        set(),
        {},
        market_data,
        {"AAPL": engine},
        {"AAPL": om},
        None,
        om.broker,
        Mock(),
        global_risk,
        state,
    )

    assert risk.daily_pnl == pytest.approx(-140.0)
    assert state.state["daily_pnl"] == pytest.approx(-140.0)
    assert global_risk.is_trading_halted()
    assert global_risk.get_global_stats()["start_equity"] == pytest.approx(99_860.0)
    assert global_risk.get_global_stats()["total_pnl"] == pytest.approx(-340.0)
    assert "Trade blocked (global): GLOBAL daily loss limit exceeded" in caplog.text
    assert state.get_daily_eval_date("AAPL") == "2024-01-02"
    assert state.list_open_intents() == []
    assert sim.client_ids() == order_ids
    assert _mutations_seen(sim) == [("POST", "/v2/orders")] * 2
    assert len(state.list_all_intents()) == 2
    assert sum(r["path"] == "/v2/account" for r in sim.state.requests[start:]) == 2


def test_read_only_transport_blocks_every_broker_mutation(sim, tmp_path, monkeypatch):
    """Even when application logic reaches the broker (dry_run=False here),
    the read-only transport refuses submit/cancel/close before any request
    leaves the process; reads keep working."""
    from alphalive.broker import transport

    monkeypatch.setenv(transport.READ_ONLY_ENV, "true")
    transport.blocked_counts.clear()
    om, rm, state = build(sim, tmp_path / "s.json")
    broker = om.broker

    result = submit(om, BUY)
    assert result["status"] == "error"
    assert "read-only" in result["reason"]
    with pytest.raises(Exception):
        broker.trading_client.cancel_order_by_id("00000000-0000-0000-0000-000000000000")
    with pytest.raises(Exception):
        broker.trading_client.close_position("AAPL")
    assert broker.get_account().equity > 0  # GET still allowed

    assert _mutations_seen(sim) == []
    assert sim.client_ids() == []
    methods = {k[0] for k in transport.blocked_counts}
    assert methods == {"POST", "DELETE"}
    # Definitely never sent: rejected, not quarantined as uncertain, and
    # refused once (no retries of a deterministic block).
    intents = list(state.state["submission_intents"].values())
    assert [i["status"] for i in intents] == ["rejected"]
    assert transport.blocked_counts[("POST", "127.0.0.1", "/v2/orders")] == 1


def test_dry_run_arms_read_only_transport_by_default(monkeypatch):
    from alphalive.broker import transport

    monkeypatch.delenv(transport.READ_ONLY_ENV, raising=False)
    monkeypatch.setenv("DRY_RUN", "true")
    assert transport.broker_read_only()
    monkeypatch.setenv("DRY_RUN", "false")
    assert not transport.broker_read_only()
    monkeypatch.setenv(transport.READ_ONLY_ENV, "true")
    assert transport.broker_read_only()


def test_without_read_only_mutations_still_reach_the_broker(sim, tmp_path, monkeypatch):
    """Guard is opt-in outside dry run: normal paper/live order flow is
    unchanged."""
    from alphalive.broker import transport

    monkeypatch.delenv(transport.READ_ONLY_ENV, raising=False)
    monkeypatch.delenv("DRY_RUN", raising=False)
    om, rm, state = build(sim, tmp_path / "s.json")
    assert submit(om, BUY)["status"] == "success"
    assert ("POST", "/v2/orders") in _mutations_seen(sim)


@pytest.mark.parametrize("write_fails", [False, True])
def test_restart_during_partial_close_booking_preserves_loss(
    sim, tmp_path, monkeypatch, write_fails
):
    from alphalive import main as main_module

    class SimulatedCrash(BaseException):
        pass

    def crash_after_fill_cursor(_):
        raise SimulatedCrash

    state_path = tmp_path / "s.json"
    om, rm, state = build(sim, state_path, exclusive=True)
    assert submit(om, BUY)["status"] == "success"
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    close_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=close_id, qty=50, price=97.0)

    if write_fails:
        original_save = state.save

        def fail_partial_fill_write():
            # Fail exactly when the in-memory ledger advances, leaving
            # the previously published state file intact.
            if ledger_qty(state) == 50.0:
                return False
            return original_save()

        monkeypatch.setattr(state, "save", fail_partial_fill_write)
    monkeypatch.setattr(rm, "record_fill_result", crash_after_fill_cursor)
    with pytest.raises(SimulatedCrash):
        om.sync_open_intents()
    assert ledger_qty(state) == 50.0
    assert state.list_open_intents()[0]["filled_qty_applied"] == 50.0
    persisted = json.loads(state_path.read_text())
    position = persisted["open_positions"]["AAPL"]
    assert position["qty"] == (100.0 if write_fails else 50.0)
    assert persisted["daily_pnl"] == (0.0 if write_fails else -150.0)
    state.close()

    om2, rm2, state2 = build(sim, state_path, exclusive=True)
    main_module._reconcile_open_submission_intents({"AAPL": om2}, state2, _Notifier())
    main_module._sync_position_ledger(om2.broker, state2, _Notifier())
    assert ledger_qty(state2) == 50.0
    assert rm2.daily_pnl == pytest.approx(-150.0)
    ctl(sim, "fill", client_order_id=close_id, qty=50, price=96.0)
    om2.sync_open_intents()
    om2.sync_open_intents()
    assert len(sim.client_ids()) == 2
    assert ledger_qty(state2) == 0.0
    assert rm2.consecutive_losses == 1
    assert rm2.daily_pnl == pytest.approx(-350.0)
    assert state2.state["daily_pnl"] == pytest.approx(-350.0)
    assert submit(om2, BUY, equity=10_000.0)["status"] == "blocked"
    assert len(sim.client_ids()) == 2


@pytest.mark.parametrize("has_previous_counters", [False, True])
def test_partial_close_booked_after_trading_day_rollover(
    sim, tmp_path, monkeypatch, has_previous_counters
):
    from datetime import datetime, timedelta

    from alphalive import state as state_module
    from alphalive.execution import risk_manager as risk_module

    om, rm, state = build(sim, tmp_path / "s.json")
    assert submit(om, BUY)["status"] == "success"
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    close_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=close_id, qty=50, price=97.0)
    om.sync_open_intents()
    assert rm.daily_pnl == pytest.approx(-150.0)

    tomorrow = datetime.now(state_module.ET) + timedelta(days=1)

    class NextDay(datetime):
        @classmethod
        def now(cls, tz=None):
            return tomorrow.astimezone(tz) if tz else tomorrow.replace(tzinfo=None)

    monkeypatch.setattr(state_module, "datetime", NextDay)
    monkeypatch.setattr(risk_module, "datetime", NextDay)
    if not has_previous_counters:
        state.state["risk_counters"].pop("AAPL")
    ctl(sim, "fill", client_order_id=close_id, qty=50, price=96.0)
    om.sync_open_intents()
    om.sync_open_intents()

    assert state.state["daily_pnl"] == pytest.approx(-200.0)
    restored = state.get_risk_counters("AAPL", tomorrow.date().isoformat())
    assert restored["daily_pnl"] == rm.daily_pnl == pytest.approx(-200.0)
    assert restored["trades_today"] == rm.trades_today == 0
    assert restored["consecutive_losses"] == rm.consecutive_losses == 1


def test_order_counter_write_preserves_concurrent_fill_loss(sim, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, get_ident

    state_path = tmp_path / "s.json"
    om, rm, state = build(sim, state_path, exclusive=True)
    assert submit(om, BUY)["status"] == "success"
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=50, price=97.0)

    submission_started = Event()
    submission_finished = Event()
    record_fill = rm.record_fill_result

    def count_submission():
        submission_started.set()
        rm.record_order_submitted("AAPL")
        submission_finished.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = []

        def interleave_submission(fill):
            # The ledger write is complete but the risk manager hasn't
            # adopted it yet. Try persisting another order at this boundary.
            pending.append(pool.submit(count_submission))
            assert submission_started.wait(timeout=2)
            submission_finished.wait(timeout=0.2)
            record_fill(fill)

        monkeypatch.setattr(rm, "record_fill_result", interleave_submission)
        om.sync_open_intents()
        pending[0].result(timeout=2)

    assert rm.daily_pnl == pytest.approx(-150.0)
    assert rm.trades_today == 3
    state.close()

    _, restored, state2 = build(sim, state_path, exclusive=True)
    assert ledger_qty(state2) == 50.0
    assert restored.daily_pnl == pytest.approx(-150.0)
    assert restored.trades_today == 3


@pytest.mark.parametrize(
    "terminal_status", ["canceled", "expired", "filled", "rejected"]
)
def test_stale_terminal_report_does_not_drop_partial_intent(
    sim, tmp_path, terminal_status
):
    path = tmp_path / "s.json"
    om, _, state = build(sim, path, exclusive=True)
    assert submit(om, BUY)["status"] == "success"
    coid = last_coid(sim)
    ctl(sim, "fill", client_order_id=coid, qty=70, price=100)
    om.sync_open_intents()
    assert ledger_qty(state) == 70

    # Two broker lookups briefly return a contradictory terminal snapshot.
    # The simulated order and its actual position are unchanged underneath.
    stale = {
        "client_order_id": coid,
        "filled_qty": 20,
        "filled_avg_price": 100,
        "status": terminal_status,
    }
    ctl(sim, "report", **stale)
    om.sync_open_intents()
    assert ledger_qty(state) == 70
    assert state.get_open_intent("AAPL", "BUY")["client_order_id"] == coid
    ctl(sim, "report", **stale)
    result = submit(om, SELL)
    assert result["status"] == "blocked" and "in flight/unresolved" in result["reason"]
    assert sim.client_ids() == [coid]
    state.close()

    ctl(sim, "fill", client_order_id=coid, qty=30, price=101)
    restored, _, persisted = build(sim, path, exclusive=True)
    from alphalive.main import _reconcile_open_submission_intents

    _reconcile_open_submission_intents({"AAPL": restored}, persisted, _Notifier())
    restored.sync_open_intents()
    assert sim.client_ids() == [coid]
    assert ledger_qty(persisted) == 100.0
    assert persisted.get_open_positions()["AAPL"]["entry_price"] == pytest.approx(
        100.30
    )
    persisted.close()


@pytest.mark.parametrize(
    "status,qty", [("accepted", 0), ("partially_filled", 20), ("partially_filled", 40)]
)
def test_repeat_close_preserves_booked_fill_after_stale_working_lookup(
    sim, tmp_path, status, qty
):
    path = tmp_path / "s.json"
    om, _, state = build(sim, path, exclusive=True)
    assert submit(om, BUY)["status"] == "success"
    entry_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=entry_id, qty=100, price=100)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    close_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=close_id, qty=40, price=101)
    om.sync_open_intents()
    state.close()

    restored, risk, persisted = build(sim, path, exclusive=True)
    ctl(
        sim,
        "report",
        client_order_id=close_id,
        filled_qty=qty,
        filled_avg_price=99 if qty else None,
        status=status,
    )
    repeated = restored.close_position("AAPL", "stop loss")
    intent = persisted.get_open_intent("AAPL", "CLOSE")
    assert ledger_qty(persisted) == 60
    assert intent["filled_qty_applied"] == 40
    assert sim.client_ids() == [entry_id, close_id]
    assert (
        intent["status"],
        repeated["status"],
        repeated["filled_qty"],
        repeated["filled_price"],
    ) == ("partially_filled", "partial", 40, 101)

    ctl(sim, "fill", client_order_id=close_id, qty=60, price=102)
    restored.sync_open_intents()
    restored.sync_open_intents()
    assert ledger_qty(persisted) == 0
    assert risk.daily_pnl == pytest.approx(160)
    assert persisted.list_open_intents() == []
    assert sim.client_ids() == [entry_id, close_id]
    persisted.close()


def test_close_rejects_stale_cancellation_then_recovers_same_order(sim, tmp_path):
    path = tmp_path / "s.json"
    om, _, state = build(sim, path, exclusive=True)
    assert submit(om, BUY)["status"] == "success"
    entry_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=entry_id, qty=100, price=100)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    close_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=close_id, qty=70, price=97)
    om.sync_open_intents()

    ctl(
        sim,
        "report",
        client_order_id=close_id,
        filled_qty=20,
        filled_avg_price=97,
        status="canceled",
    )
    assert om.close_position("AAPL", "stop loss")["status"] == "blocked"
    assert state.get_open_intent("AAPL", "CLOSE")["client_order_id"] == close_id
    assert sim.client_ids() == [entry_id, close_id]
    state.close()

    ctl(sim, "fill", client_order_id=close_id, qty=30, price=96)
    restored, risk, persisted = build(sim, path, exclusive=True)
    restored.sync_open_intents()
    assert ledger_qty(persisted) == 0
    assert risk.daily_pnl == pytest.approx(-330)
    assert persisted.list_open_intents() == []
    assert sim.client_ids() == [entry_id, close_id]
    persisted.close()


@pytest.mark.parametrize("status,qty", [("accepted", 0), ("partially_filled", 40)])
def test_stale_working_lookup_preserves_full_close_quarantine(
    sim, tmp_path, status, qty
):
    path = tmp_path / "s.json"
    om, _, state = build(sim, path, exclusive=True)
    assert submit(om, BUY)["status"] == "success"
    entry_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=entry_id, qty=100, price=100)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    close_id = last_coid(sim)
    om.broker.place_market_order(
        symbol="AAPL", qty=30, side="buy", client_order_id="external"
    )
    ctl(sim, "fill", client_order_id="external", qty=30, price=100)
    ctl(sim, "fill", client_order_id=close_id, qty=100, price=101)
    om.sync_open_intents()
    assert state.get_open_intent("AAPL", "CLOSE")["status"] == "uncertain"
    state.close()

    restored, _, persisted = build(sim, path, exclusive=True)
    ctl(
        sim,
        "report",
        client_order_id=close_id,
        filled_qty=qty,
        filled_avg_price=99 if qty else None,
        status=status,
    )
    repeated = restored.close_position("AAPL", "stop loss")
    intent = persisted.get_open_intent("AAPL", "CLOSE")
    assert intent["filled_qty_applied"] == 100
    assert float(restored.broker.get_position("AAPL").qty) == 30
    assert ledger_qty(persisted) == 0
    assert sim.client_ids() == [entry_id, close_id, "external"]
    assert (intent["status"], repeated["status"], repeated["fill_status"]) == (
        "uncertain",
        "blocked",
        "uncertain",
    )
    persisted.close()


def test_partial_cancellation_with_current_quantity_is_terminal(sim, tmp_path):
    om, _, state = build(sim, tmp_path / "s.json")
    assert submit(om, BUY)["status"] == "success"
    coid = last_coid(sim)
    ctl(sim, "fill", client_order_id=coid, qty=70, price=100)
    om.sync_open_intents()

    ctl(sim, "status", client_order_id=coid, status="canceled")
    ctl(sim, "report", client_order_id=coid, filled_avg_price=None)
    om.sync_open_intents()
    assert state.get_open_intent("AAPL", "BUY") is None
    assert state.list_all_intents()[-1]["status"] == "cancelled"
    assert ledger_qty(state) == 70


def test_reconciliation_does_not_reopen_terminal_intent(sim, tmp_path):
    om, _, state = build(sim, tmp_path / "s.json")
    assert submit(om, BUY)["status"] == "success"
    coid = last_coid(sim)
    earlier_intent = state.get_open_intent("AAPL", "BUY")
    ctl(sim, "fill", client_order_id=coid, qty=100, price=100)
    om.sync_open_intents()
    assert state.get_open_intent("AAPL", "BUY") is None

    # Another reconciliation took its open-intent snapshot before the fill
    # committed but processes its older response afterward.
    ctl(
        sim,
        "report",
        client_order_id=coid,
        filled_qty=20,
        filled_avg_price=100,
        status="partially_filled",
    )
    assert om._reconcile_intent(earlier_intent)["action"] == "superseded"
    # Even a matching terminal response cannot resume an in-flight caller.
    assert om._reconcile_intent(earlier_intent)["action"] == "superseded"
    assert state.get_open_intent("AAPL", "BUY") is None
    assert ledger_qty(state) == 100


def test_startup_stale_close_does_not_throw_away_cost_basis(sim, tmp_path):
    from alphalive.main import _reconcile_open_submission_intents, _sync_position_ledger

    path = tmp_path / "s.json"
    om, _, state = build(sim, path, exclusive=True)
    assert submit(om, BUY)["status"] == "success"
    entry_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=entry_id, qty=100, price=100)
    om.sync_open_intents()
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    close_id = last_coid(sim)
    ctl(sim, "fill", client_order_id=close_id, qty=70, price=97)
    om.sync_open_intents()
    assert ledger_qty(state) == 30
    state.close()

    ctl(sim, "fill", client_order_id=close_id, qty=30, price=96)
    ctl(
        sim,
        "report",
        client_order_id=close_id,
        filled_qty=20,
        filled_avg_price=97,
        status="canceled",
    )
    restored, risk, persisted = build(sim, path, exclusive=True)
    _reconcile_open_submission_intents({"AAPL": restored}, persisted, _Notifier())
    _sync_position_ledger(restored.broker, persisted, _Notifier())
    restored.sync_open_intents()
    assert ledger_qty(persisted) == 0
    assert sim.client_ids() == [entry_id, close_id]
    assert risk.daily_pnl == pytest.approx(-330)
    persisted.close()


def test_startup_does_not_adopt_shares_a_pending_buy_will_book(sim, tmp_path):
    from alphalive.main import _reconcile_open_submission_intents, _sync_position_ledger

    path = tmp_path / "s.json"
    om, _, state = build(sim, path, exclusive=True)
    assert submit(om, BUY)["status"] == "success"
    coid = last_coid(sim)
    state.close()

    ctl(sim, "fill", client_order_id=coid, qty=100, price=99)
    ctl(
        sim,
        "report",
        client_order_id=coid,
        filled_qty=0,
        filled_avg_price=0,
        status="accepted",
    )
    restored, _, persisted = build(sim, path, exclusive=True)
    _reconcile_open_submission_intents({"AAPL": restored}, persisted, _Notifier())
    _sync_position_ledger(restored.broker, persisted, _Notifier())
    restored.sync_open_intents()
    assert ledger_qty(persisted) == 100
    assert persisted.get_open_positions()["AAPL"]["entry_price"] == pytest.approx(99)
    assert not persisted.list_open_intents()
    assert sim.client_ids() == [coid]
    persisted.close()


@pytest.mark.parametrize(
    "lookup_raises", [True, False], ids=["late-error", "late-not-found"]
)
def test_delayed_lookup_failure_does_not_reopen_terminal(
    sim, tmp_path, monkeypatch, lookup_raises
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, get_ident

    path = tmp_path / "s.json"
    om, _, state = build(sim, path)
    assert submit(om, BUY)["status"] == "success"
    intent_id = state.get_open_intent("AAPL", "BUY")["intent_id"]
    coid = last_coid(sim)
    original = om.broker.get_order_by_client_id
    started = Event()
    finished = Event()

    def lookup(order_id):
        if not started.is_set():
            started.set()
            assert finished.wait(5)
            if lookup_raises:
                raise RuntimeError("simulated late transport failure")
            return None
        return original(order_id)

    monkeypatch.setattr(om.broker, "get_order_by_client_id", lookup)
    with ThreadPoolExecutor(max_workers=1) as pool:
        earlier = pool.submit(om.sync_open_intents)
        try:
            assert started.wait(5)
            ctl(sim, "fill", client_order_id=coid, qty=100, price=100)
            om.sync_open_intents()
            assert state.get_open_intent("AAPL", "BUY") is None
        finally:
            finished.set()
        assert earlier.result(timeout=5)[0]["action"] == "superseded"
    restored = BotState(str(path))
    assert ledger_qty(restored) == 100
    assert restored.get_open_intent("AAPL", "BUY") is None
    assert restored.get_submission_intent(intent_id)["status"] == "filled"
    assert sim.client_ids() == [coid]


def test_recovered_order_starts_a_fresh_missing_grace_period(
    sim, tmp_path, monkeypatch
):
    from datetime import datetime, timedelta
    from unittest.mock import Mock
    from zoneinfo import ZoneInfo

    from alphalive.execution import order_manager

    om, _, state = build(sim, tmp_path / "s.json")
    assert submit(om, BUY)["status"] == "success"
    coid = last_coid(sim)
    lookup = om.broker.get_order_by_client_id
    monkeypatch.setattr(om.broker, "get_order_by_client_id", lambda _: None)
    now = datetime(2026, 11, 27, 9, 45, tzinfo=ZoneInfo("America/New_York"))
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr(order_manager, "datetime", clock)
    monkeypatch.setenv("ALPHALIVE_UNKNOWN_ORDER_GRACE_SECONDS", "60")

    [first] = om.sync_open_intents()
    assert first["action"] == "quarantine"
    monkeypatch.setattr(om.broker, "get_order_by_client_id", lookup)
    [recovered] = om.sync_open_intents()
    assert recovered["action"] == "in_flight"
    # The broker recognized the order between outages; a new 404 has age 0.
    clock.now.return_value = now + timedelta(seconds=61)
    monkeypatch.setattr(om.broker, "get_order_by_client_id", lambda _: None)
    [second] = om.sync_open_intents()
    assert second["action"] == "quarantine"
    assert state.get_open_intent("AAPL", "BUY") is not None
    assert sim.client_ids() == [coid]


@pytest.mark.parametrize("side", ["BUY", "CLOSE"])
@pytest.mark.parametrize("filled", [40, 100])
@pytest.mark.parametrize("late_timeout", [False, True])
def test_late_post_cannot_regress_reconciliation(
    sim, tmp_path, monkeypatch, side, filled, late_timeout
):
    path = tmp_path / "s.json"
    om, _, state = build(sim, path)
    if side == "CLOSE":
        assert submit(om, BUY)["status"] == "success"
        ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100)
        om.sync_open_intents()
        assert ledger_qty(state) == 100
    original = om.broker.place_market_order
    post_accepted = Event()
    release_response = Event()

    def delayed_post(**kwargs):
        if not post_accepted.is_set():
            snapshot = original(**kwargs)
            post_accepted.set()
            assert release_response.wait(5)
            if not late_timeout:
                return snapshot
        raise TimeoutError("simulated response loss after broker acceptance")

    if late_timeout:
        monkeypatch.setattr(retry.time, "sleep", lambda _: None)

    monkeypatch.setattr(om.broker, "place_market_order", delayed_post)
    expected_status = "filled" if filled == 100 else "partially_filled"
    expected_durable_status = (
        "reconciled" if side == "CLOSE" and filled == 100 else expected_status
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        if side == "BUY":
            initial = pool.submit(submit, om, BUY)
        else:
            initial = pool.submit(om.close_position, "AAPL", "regression")
        try:
            assert post_accepted.wait(5), initial.result() if initial.done() else None
            coid = last_coid(sim)
            (intent,) = state.list_open_intents()
            ctl(sim, "fill", client_order_id=coid, qty=filled, price=101)
            om.sync_open_intents()
            om.sync_open_intents()  # duplicate observation
            assert (
                state.get_submission_intent(intent["intent_id"])["status"]
                == expected_durable_status
            )
        finally:
            release_response.set()
        result = initial.result(timeout=5)
    restored = BotState(str(path))
    assert ledger_qty(restored) == (filled if side == "BUY" else 100 - filled)
    recovered_status, recovered_qty = (
        restored.get_submission_intent(intent["intent_id"])[key]
        for key in ("status", "filled_qty_applied")
    )
    assert float(recovered_qty) == filled
    assert len(sim.client_ids()) == (1 if side == "BUY" else 2)
    assert recovered_status == expected_durable_status, result
    assert bool(restored.list_open_intents()) == (filled != 100)
    assert result["order_status" if side == "BUY" else "fill_status"] == expected_status
    assert result["filled_qty"] == filled


def test_protective_close_cancellation_cannot_be_undone_by_late_buy_response(
    sim, tmp_path, monkeypatch
):
    path = tmp_path / "s.json"
    om, _, state = build(sim, path)
    original = om.broker.place_market_order
    post_accepted = Event()
    release_response = Event()

    def delayed_buy(**kwargs):
        snapshot = original(**kwargs)
        if kwargs["side"] == "buy":
            post_accepted.set()
            assert release_response.wait(5)
        return snapshot

    monkeypatch.setattr(om.broker, "place_market_order", delayed_buy)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending_buy = pool.submit(submit, om, BUY)
        try:
            assert post_accepted.wait(5)
            coid = last_coid(sim)
            (entry,) = state.list_open_intents()
            ctl(sim, "fill", client_order_id=coid, qty=40, price=101)
            close = om.close_position("AAPL", reason="protective close")
            assert close["status"] == "pending", close
            assert (
                state.get_submission_intent(entry["intent_id"])["status"] == "cancelled"
            )
            assert len(sim.client_ids()) == 2
        finally:
            release_response.set()
        result = pending_buy.result(timeout=5)

    restored = BotState(str(path))
    assert ledger_qty(restored) == 40
    assert (
        restored.get_submission_intent(entry["intent_id"])["status"] == "cancelled"
    ), result
    assert restored.get_open_intent("AAPL", "BUY") is None
    assert result["order_status"] == "cancelled"
    assert result["filled_qty"] == 40


def test_failed_bookkeeping_cannot_overwrite_newer_fill(sim, tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    manager, risk, state = build(sim, state_path)
    read_ack = Event()
    release = Event()
    submit_thread = None
    original_get = state.get_submission_intent
    original_api_call = risk.record_api_call

    def place_then_fail_bookkeeping(operation, *args, **kwargs):
        if operation == "place_market_order":
            raise RuntimeError("simulated post-acceptance bookkeeping failure")
        return original_api_call(operation, *args, **kwargs)

    def delay_status_read(intent_id):
        current = original_get(intent_id)
        if get_ident() == submit_thread and current["status"] == "submitting":
            read_ack.set()
            assert release.wait(5)
        return current

    monkeypatch.setattr(risk, "record_api_call", place_then_fail_bookkeeping)
    monkeypatch.setattr(state, "get_submission_intent", delay_status_read)

    def worker():
        nonlocal submit_thread
        submit_thread = get_ident()
        return submit(manager, BUY)

    with ThreadPoolExecutor(max_workers=1) as pool:
        outcome = pool.submit(worker)
        try:
            assert read_ack.wait(5)
            (intent,) = state.list_open_intents()
            ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=101)
            # A guarded writer must finish before reconciliation can proceed.
            # When running against the old code, force reconciliation into
            # the gap between the status read and the unguarded write.
            unguarded = manager._fill_lock.acquire(blocking=False)
            if unguarded:
                manager._fill_lock.release()
                manager.sync_open_intents()
                assert (
                    state.get_submission_intent(intent["intent_id"])["status"]
                    == "filled"
                )
        finally:
            release.set()
        result = outcome.result(timeout=5)
    if not unguarded:
        manager.sync_open_intents()
    restored = BotState(str(state_path))
    assert len(sim.client_ids()) == 1
    assert ledger_qty(restored) == 100
    assert (
        restored.get_submission_intent(intent["intent_id"])["status"] == "filled"
    ), result


def _held(sim, tmp_path):
    """100 AAPL bought at 100 and booked, ready for an exit check at 50."""
    om, rm, state = build(sim, tmp_path / "s.json")
    om.notifier = Mock()
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    om.notifier.reset_mock()
    market_data = Mock()
    market_data.get_current_price.return_value = 50.0
    return om, rm, state, market_data


def _exit_check(om, rm, state, market_data, others=None):
    notifier = Mock()
    main._run_exit_checks(
        om.broker,
        market_data,
        {"AAPL": om, **(others or {})},
        state,
        Mock(dry_run=False),
        notifier,
        rm.global_risk,
    )
    return notifier


def _sells(sim):
    return [o for o in sim.state.orders.values() if o["side"] == "sell"]


def test_holding_without_a_price_does_not_disable_other_stops(sim, tmp_path):
    """Alpaca sends null prices for a holding it cannot price. The bot does not
    even manage ZZZZ here, yet it used to make every position unreadable."""
    om, rm, state, market_data = _held(sim, tmp_path)
    sim.state.positions["ZZZZ"] = {"qty": 5.0, "avg": 10.0}
    sim.state.prices["ZZZZ"] = None
    unpriced = {p.symbol: p for p in om.broker.get_all_positions()}["ZZZZ"]
    assert unpriced.qty == 5.0 and unpriced.current_price is None

    _exit_check(om, rm, state, market_data)
    assert len(_sells(sim)) == 1


def test_error_on_one_position_does_not_disable_other_stops(sim, tmp_path):
    om, rm, state, market_data = _held(sim, tmp_path)
    sim.state.positions = {
        "BAD": {"qty": 5.0, "avg": 10.0},
        **sim.state.positions,
    }
    broken = Mock()
    broken.check_exits.side_effect = ValueError("bad state")
    notifier = _exit_check(om, rm, state, market_data, {"BAD": broken})
    assert len(_sells(sim)) == 1
    assert "BAD" in notifier.send_error_alert.call_args[0][0]


def test_managed_position_without_any_price_is_reported(sim, tmp_path):
    om, rm, state, market_data = _held(sim, tmp_path)
    sim.state.prices["AAPL"] = None
    market_data.get_current_price.side_effect = RuntimeError("no trade")
    notifier = _exit_check(om, rm, state, market_data)
    assert _sells(sim) == []
    assert "not checked" in notifier.send_error_alert.call_args[0][0]


def test_fill_message_of_a_late_protective_close_says_why(sim, tmp_path):
    om, rm, state, market_data = _held(sim, tmp_path)
    notifier = _exit_check(om, rm, state, market_data)
    notifier.send_alert.assert_not_called()  # not closed yet
    om.notifier.send_trade_notification.assert_not_called()

    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=50.0)
    om.sync_open_intents()
    sent = om.notifier.send_trade_notification.call_args.kwargs
    assert sent["side"] == "SELL" and sent["qty"] == 100.0
    assert "Stop loss hit" in sent["reason"]


def test_daily_loss_limits_alert_once(sim, tmp_path):
    om, rm, state = build(sim, tmp_path / "s.json")
    rm.notifier = strategy_notifier = Mock()
    rm.global_risk.notifier = global_notifier = Mock()
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    om.close_position("AAPL", "stop loss")
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=40.0)
    om.sync_open_intents()  # realised loss: 6% of the account
    strategy_notifier.reset_mock()

    for _ in range(3):
        assert submit(om, BUY)["status"] == "blocked"
        assert rm.global_risk.check_global_daily_loss(100_000.0, 5.0)[0] is False

    strategy_notifier.send_alert.assert_called_once()
    assert "Daily loss limit" in strategy_notifier.send_alert.call_args[0][0]
    global_notifier.send_alert.assert_called_once()
    assert "GLOBAL daily loss" in global_notifier.send_alert.call_args[0][0]


@pytest.mark.parametrize("already_sold", [0, 30, 100])
def test_stop_loss_replaces_a_resting_limit_sell(sim, tmp_path, already_sold):
    """The limit SELL counted as "already selling", so neither the stop-loss
    nor /close_all sold anything while the price fell away from it."""
    om, rm, state, market_data = _held(sim, tmp_path)
    om.config.execution.order_type = "limit"
    assert submit(om, SELL)["status"] == "success"
    limit = last_coid(sim)
    if already_sold:  # not seen by the bot yet
        ctl(sim, "fill", client_order_id=limit, qty=already_sold, price=99.9)

    _exit_check(om, rm, state, market_data)

    left = 100 - already_sold
    closes = [o for o in _sells(sim) if o["type"] == "market"]
    assert [o["qty"] for o in closes] == ([left] if left else [])
    assert sim.order(limit)["status"] == ("canceled" if left else "filled")
    if left:
        ctl(sim, "fill", client_order_id=last_coid(sim), qty=left, price=50.0)
    om.sync_open_intents()
    assert ledger_qty(state) == 0 and om.broker.get_position("AAPL") is None


def _cancelled_close(sim, tmp_path):
    """A close of 100 that was cancelled after 40."""
    om, rm, state, _ = _held(sim, tmp_path)
    om.close_position("AAPL", "stop loss")
    coid = last_coid(sim)
    ctl(sim, "fill", client_order_id=coid, qty=40, price=50.0)
    ctl(sim, "status", client_order_id=coid, status="canceled")
    return om, state


def _position_reads(om, monkeypatch, *stale):
    real, stale = om.broker.get_position, list(stale)

    def read(symbol):
        position = real(symbol)
        if stale:
            position.qty = stale.pop(0)
        return position

    monkeypatch.setattr(om.broker, "get_position", read)


def test_position_that_lags_behind_a_cancelled_close_does_not_lock_the_ticker(
    sim, tmp_path, monkeypatch
):
    """One old position read switched off every later exit for the ticker,
    without a message, until an operator ran release_quarantine.py."""
    om, state = _cancelled_close(sim, tmp_path)
    _position_reads(om, monkeypatch, 100.0)
    assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    assert [o["qty"] for o in _sells(sim)] == [100.0, 60.0]


def test_locked_ticker_is_reported_once(sim, tmp_path, monkeypatch):
    om, state = _cancelled_close(sim, tmp_path)
    _position_reads(om, monkeypatch, *[100.0] * 50)
    for _ in range(4):
        assert om.close_position("AAPL", "stop loss")["status"] == "blocked"
    assert len(_sells(sim)) == 1
    (alert,) = om.notifier.send_error_alert.call_args_list
    assert "AAPL is locked" in alert[0][0]


@pytest.mark.parametrize("field,value", [("exchange", "NEWEX"), ("avg_entry_price", None)])
def test_holding_the_sdk_cannot_parse_does_not_disable_other_stops(
    sim, tmp_path, monkeypatch, field, value
):
    om, rm, state, market_data = _held(sim, tmp_path)
    sim.state.positions["ZZZZ"] = {"qty": 5.0, "avg": 10.0}
    real = sim.state.position_json
    monkeypatch.setattr(
        sim.state,
        "position_json",
        lambda s: {**real(s), **({field: value} if s == "ZZZZ" else {})},
    )
    held = {p.symbol: p for p in om.broker.get_all_positions()}
    assert held["ZZZZ"].qty == 5.0 and held["ZZZZ"].avg_entry_price == 10.0
    assert om.broker.get_position("ZZZZ") == held["ZZZZ"]
    _exit_check(om, rm, state, market_data)
    assert [o["symbol"] for o in _sells(sim)] == ["AAPL"]


def test_exit_that_keeps_failing_is_reported_hourly(sim, tmp_path, monkeypatch):
    om, rm, state, market_data = _held(sim, tmp_path)
    monkeypatch.setattr(
        om, "_place_with_retry", Mock(side_effect=RuntimeError("no connection"))
    )
    clock = Mock(wraps=datetime)
    clock.now.side_effect = lambda tz=None: now
    monkeypatch.setattr("alphalive.execution.order_manager.datetime", clock)
    for minute in range(0, 125, 5):
        now = datetime(2024, 1, 9, 10, tzinfo=main.ET) + pd.Timedelta(minutes=minute)
        state.state["submission_intents"].clear()  # each attempt is refused
        om.close_position("AAPL", "stop loss")
    assert om._place_with_retry.call_count == 25
    assert om.notifier.send_error_alert.call_count == 3


@pytest.mark.parametrize(
    "price,side,expected", [(187.23, "BUY", 187.42), (0.5123, "SELL", 0.5118)]
)
def test_limit_price_has_no_more_decimals_than_alpaca_accepts(
    sim, tmp_path, price, side, expected
):
    om, _, _ = build(sim, tmp_path / "s.json", {"execution": {"order_type": "limit"}})
    assert om._calculate_limit_price(price, side, 0.1) == expected


@pytest.mark.parametrize("filled", [0, 40])
def test_stop_loss_finds_a_sell_whose_answer_was_lost(
    sim, tmp_path, monkeypatch, filled
):
    """A second SELL for the same shares was sent next to the working one."""
    om, rm, state, market_data = _held(sim, tmp_path)
    monkeypatch.setattr(retry, "time", SimpleNamespace(sleep=lambda _: None))
    drop_next_order_response(sim)
    ctl(sim, "fault", path="/v2/orders", mode="error500", count=99)
    ctl(sim, "fault", path="/v2/orders", method="GET", mode="error500", count=99)
    assert submit(om, SELL)["status"] == "error"
    sim.state.faults.clear()
    lost = last_coid(sim)
    assert state.get_open_intent("AAPL", "SELL")["status"] == "uncertain"
    if filled:
        ctl(sim, "fill", client_order_id=lost, qty=filled, price=99.0)

    _exit_check(om, rm, state, market_data)
    assert [o["client_order_id"] for o in _sells(sim)] == [lost]

    ctl(sim, "status", client_order_id=lost, status="canceled")
    om.sync_open_intents()
    _exit_check(om, rm, state, market_data)
    assert [o["qty"] for o in _sells(sim)] == [100.0, 100.0 - filled]


@contextlib.contextmanager
def _minutes_later(monkeypatch, minutes):
    """Order-manager and state clocks moved forward."""
    clock = Mock(wraps=datetime)
    clock.now.side_effect = lambda tz=None: (
        datetime.now(tz) + pd.Timedelta(minutes=minutes)
    )
    with monkeypatch.context() as m:
        m.setattr("alphalive.execution.order_manager.datetime", clock)
        yield


@pytest.mark.parametrize("problem", ["404", "suspended", "stopped", "done_for_day"])
@pytest.mark.parametrize("side", ["CLOSE", "SELL"])
def test_position_that_cannot_be_sold_is_reported(
    sim, tmp_path, monkeypatch, problem, side
):
    """The price was below the stop for hours, nothing was sold, and nobody was
    told: these answers only led to a log line."""
    om, rm, state, market_data = _held(sim, tmp_path)
    if side == "CLOSE":
        om.close_position("AAPL", "stop loss")
    else:
        submit(om, SELL)
    if problem == "404":
        ctl(sim, "fault", path="/v2/orders", method="GET", mode="error404", count=999)
    else:
        ctl(sim, "status", client_order_id=last_coid(sim), status=problem)
    om.sync_open_intents()
    _exit_check(om, rm, state, market_data)
    om.notifier.send_error_alert.assert_not_called()  # may still fill

    for minute in (5, 10, 15, 70):
        with _minutes_later(monkeypatch, minute):
            om.sync_open_intents()
            _exit_check(om, rm, state, market_data)
    assert len(_sells(sim)) == 1  # never a second sell for the same shares
    alerts = [c[0][0] for c in om.notifier.send_error_alert.call_args_list]
    assert len(alerts) == 2  # at 5 minutes, and an hour later
    assert "AAPL" in alerts[0] and "not sold" in alerts[0]


def test_filled_close_with_a_lagging_position_is_not_reported_at_once(
    sim, tmp_path, monkeypatch
):
    """The answer to the close got lost, so the order was already "uncertain"
    when the bot first looked."""
    om, rm, state, _ = _held(sim, tmp_path)
    om.close_position("AAPL", "stop loss")
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=50.0)
    intent = state.get_open_intent("AAPL", "CLOSE")
    state.update_submission_intent(intent["intent_id"], status="uncertain")
    held = SimpleNamespace(qty=100.0, side="long")
    monkeypatch.setattr(om.broker, "get_position", lambda _: held)
    om.sync_open_intents()
    om.notifier.send_error_alert.assert_not_called()

    with _minutes_later(monkeypatch, 3):
        om.sync_open_intents()
        om.sync_open_intents()
    (alert,) = om.notifier.send_error_alert.call_args_list
    assert "still reports 100" in alert[0][0]
    # The script lists only quarantine records, not this one.
    assert "release_quarantine" not in alert[0][0]
    monkeypatch.setattr(om.broker, "get_position", lambda _: None)
    om.sync_open_intents()
    assert state.get_open_intent("AAPL", "CLOSE") is None


def test_failed_close_is_reported_again_for_a_new_position_or_error(
    sim, tmp_path, monkeypatch
):
    om, rm, state, _ = _held(sim, tmp_path)
    place, errors = om._place_with_retry, []
    monkeypatch.setattr(
        om,
        "_place_with_retry",
        lambda *a, **k: (_ for _ in ()).throw(errors[0]) if errors else place(*a, **k),
    )
    alerts = om.notifier.send_error_alert
    errors[:] = [OrderError("market is closed", status_code=422)]
    for _ in range(3):
        om.close_position("AAPL", "stop loss")
    assert alerts.call_count == 1
    errors[:] = [ValueError("insufficient shares")]
    om.close_position("AAPL", "stop loss")
    assert alerts.call_count == 2

    errors.clear()
    om.close_position("AAPL", "stop loss")
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=90.0)
    om.sync_open_intents()
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    assert ledger_qty(state) == 100
    errors[:] = [OrderError("market is closed", status_code=422)]
    om.close_position("AAPL", "stop loss")
    assert alerts.call_count == 3


def test_close_during_a_limit_sell_submission_does_not_sell_twice(
    sim, tmp_path, monkeypatch
):
    """/close_all arrives while the main thread is still retrying the order. The
    first one marked it "uncertain", the second one sold next to it."""
    om, rm, state, _ = _held(sim, tmp_path)
    om.config.execution.order_type = "limit"
    place, answers = om._place_with_retry, []

    def slow_place(*args, **kwargs):
        if not answers:
            answers.append(None)
            for _ in range(2):  # /close_all, from the Telegram thread
                answers.append(om.close_position("AAPL", "/close_all")["status"])
        return place(*args, **kwargs)

    monkeypatch.setattr(om, "_place_with_retry", slow_place)
    assert submit(om, SELL)["status"] == "success"
    assert answers[1:] == ["pending", "pending"]
    assert [(o["type"], o["qty"]) for o in _sells(sim)] == [("limit", 100.0)]


def test_close_all_waits_while_a_cancelled_close_is_being_settled(
    sim, tmp_path, monkeypatch
):
    """Between "that order is done" and the confirmed remainder there was a
    moment without an open order, in which another thread sold the old size."""
    om, state = _cancelled_close(sim, tmp_path)
    real, first = om.broker.get_position, threading.Event()
    others, asked, place = [], [], om.broker.place_market_order

    def record(symbol, qty, *args, **kwargs):
        asked.append(qty)
        return place(symbol, qty, *args, **kwargs)

    monkeypatch.setattr(om.broker, "place_market_order", record)

    def lagging(symbol):
        position = real(symbol)
        if threading.current_thread().name == "main-loop" and not first.is_set():
            first.set()
            time.sleep(0.4)
        if not others or others[0] != "current":
            position.qty = 100.0
        return position

    monkeypatch.setattr(om.broker, "get_position", lagging)
    loop = threading.Thread(target=om.sync_open_intents, name="main-loop")
    loop.start()
    assert first.wait(5)
    telegram = threading.Thread(target=om.close_position, args=("AAPL", "/close_all"))
    telegram.start()
    time.sleep(0.2)
    others.append("current")
    loop.join(20)
    telegram.join(20)
    assert asked and set(asked) == {60.0}


def test_close_after_a_cancelled_limit_sell_says_that_nothing_is_working(
    sim, tmp_path, monkeypatch
):
    om, rm, state, _ = _held(sim, tmp_path)
    om.config.execution.order_type = "limit"
    submit(om, SELL)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=40, price=99.9)
    _position_reads(om, monkeypatch, *[100.0] * 9)
    result = om.close_position("AAPL", "/close_all")
    assert result["status"] == "blocked"
    assert [o["status"] for o in _sells(sim)] == ["canceled"]


@pytest.mark.parametrize("offset", [0.01, 0.1])
def test_limit_price_is_never_on_the_wrong_side_of_the_price(sim, tmp_path, offset):
    om, _, _ = build(sim, tmp_path / "s.json", {"execution": {"order_type": "limit"}})
    for price in (1.0008, 1.0045, 5.012, 0.05123, 20.032, 187.23, 0.5123):
        assert om._calculate_limit_price(price, "BUY", offset) >= price
        assert om._calculate_limit_price(price, "SELL", offset) <= price


@pytest.mark.parametrize("missing", ["current_price", "unrealized_plpc", "cost_basis"])
def test_holding_with_absent_fields_does_not_disable_other_stops(
    sim, tmp_path, monkeypatch, missing
):
    om, rm, state, market_data = _held(sim, tmp_path)
    sim.state.positions["ZZZZ"] = {"qty": 5.0, "avg": 10.0}
    real = sim.state.position_json

    def answer(symbol):
        fields = dict(real(symbol))
        if symbol == "ZZZZ":
            fields["exchange"] = "NEWEX"
            fields.pop(missing, None)
            if missing == "cost_basis":
                fields["avg_entry_price"] = None
        return fields

    monkeypatch.setattr(sim.state, "position_json", answer)
    _exit_check(om, rm, state, market_data)
    assert [o["symbol"] for o in _sells(sim)] == ["AAPL"]


def _record_sizes(om, monkeypatch):
    asked, place = [], om.broker.place_market_order

    def record(symbol, qty, *args, **kwargs):
        asked.append(qty)
        return place(symbol, qty, *args, **kwargs)

    monkeypatch.setattr(om.broker, "place_market_order", record)
    return asked


@pytest.mark.parametrize("sold", [100, 40])
@pytest.mark.parametrize("lag", [1, 99])
def test_stop_loss_right_after_a_strategy_sell_does_not_sell_the_shares_again(
    sim, tmp_path, monkeypatch, sold, lag
):
    """The strategy's sell filled a moment ago, and Alpaca's position still
    showed the old quantity. The stop-loss in the same pass sold all of it once
    more, which opens a short position if the account allows that."""
    om, rm, state, _ = _held(sim, tmp_path)
    submit(om, SELL)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=sold, price=90.0)
    if sold < 100:
        ctl(sim, "status", client_order_id=last_coid(sim), status="canceled")
    asked = _record_sizes(om, monkeypatch)
    old = SimpleNamespace(qty=100.0, side="long")
    real, reads = om.broker.get_position, []

    def lagging(symbol):
        reads.append(symbol)
        return old if len(reads) <= lag else real(symbol)

    monkeypatch.setattr(om.broker, "get_position", lagging)
    result = om.close_position("AAPL", "stop loss")
    left = 100.0 - sold
    if lag == 1:
        assert asked == ([left] if left else [])
    else:
        assert asked == [] and result["status"] == "blocked"
        # Long after the fill the broker's number is no longer a late one.
        with _minutes_later(monkeypatch, 5):
            om.close_position("AAPL", "stop loss")
        assert asked[0] == 100.0


def test_position_that_is_not_visible_yet_does_not_count_as_closed(
    sim, tmp_path, monkeypatch
):
    om, rm, state = build(sim, tmp_path / "s.json")
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    om.sync_open_intents()
    monkeypatch.setattr(om.broker, "get_position", lambda _: None)
    assert om.close_position("AAPL", "stop loss")["status"] == "blocked"
    assert submit(om, SELL).get("nothing_held") is None


def _refuse_cancels(om, monkeypatch):
    def refuse(order_id):
        raise RuntimeError("order is not cancelable")

    monkeypatch.setattr(om.broker, "cancel_order", refuse)


def test_stop_loss_held_up_by_a_stuck_entry_order_is_reported(
    sim, tmp_path, monkeypatch
):
    """40 of 100 shares bought, the rest of the order can't be cancelled, and
    the price is below the stop: nothing was sold and nobody was told."""
    om, rm, state = build(sim, tmp_path / "s.json")
    om.notifier = Mock()
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=40, price=100.0)
    om.sync_open_intents()
    om.notifier.reset_mock()
    _refuse_cancels(om, monkeypatch)
    for minutes in (120, 121):  # the entry is old, the wait for it is not
        with _minutes_later(monkeypatch, minutes):
            assert om.close_position("AAPL", "stop loss")["status"] == "pending"
    om.notifier.send_error_alert.assert_not_called()
    for minutes in (125, 130):
        with _minutes_later(monkeypatch, minutes):
            om.close_position("AAPL", "stop loss")
    (alert,) = om.notifier.send_error_alert.call_args_list
    assert "not sold" in alert[0][0] and "5 minutes" in alert[0][0]


def test_wait_for_an_entry_order_counts_from_this_sale(sim, tmp_path, monkeypatch):
    """The stop was hit for a moment, the price recovered, and three hours later
    it was hit again: "For 180 minutes" was not true."""
    om, rm, state = build(sim, tmp_path / "s.json")
    om.notifier = Mock()
    submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=40, price=100.0)
    om.sync_open_intents()
    om.notifier.reset_mock()
    _refuse_cancels(om, monkeypatch)
    om.close_position("AAPL", "stop loss")
    for minutes, alerts in ((180, 0), (185, 1)):
        with _minutes_later(monkeypatch, minutes):
            om.close_position("AAPL", "stop loss")
        assert om.notifier.send_error_alert.call_count == alerts
    assert "For 5 minutes" in om.notifier.send_error_alert.call_args[0][0]


def _without_prices(om, monkeypatch, *fields):
    real_all, real_one = om.broker.get_all_positions, om.broker.get_position

    def cut(position):
        for field in fields:
            setattr(position, field, None)
        return position

    monkeypatch.setattr(
        om.broker, "get_all_positions", lambda: [cut(p) for p in real_all()]
    )
    monkeypatch.setattr(om.broker, "get_position", lambda t: cut(real_one(t)))


def test_stop_loss_uses_the_recorded_entry_when_the_broker_sends_none(
    sim, tmp_path, monkeypatch
):
    om, rm, state, market_data = _held(sim, tmp_path)
    _without_prices(om, monkeypatch, "avg_entry_price")
    _exit_check(om, rm, state, market_data)
    assert len(_sells(sim)) == 1


@pytest.mark.parametrize("field", ["avg_entry_price", "current_price"])
@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_unusable_price_from_the_broker_sells_nothing(
    sim, tmp_path, monkeypatch, field, value
):
    """With an entry price of 0 any price is above the target, and a current
    price of 0 is below every stop: a healthy position was sold."""
    om, rm, state, market_data = _held(sim, tmp_path)
    client = om.broker.trading_client
    read = client.get_all_positions

    def answer():
        positions = read()
        for position in positions:
            position.current_price = "101"
            setattr(position, field, value)
        return positions

    monkeypatch.setattr(client, "get_all_positions", answer)
    if field == "avg_entry_price":
        market_data.get_current_price.return_value = 101.0
    else:
        market_data.get_current_price.side_effect = RuntimeError("no trade")
    notifier = _exit_check(om, rm, state, market_data)
    assert _sells(sim) == []
    if field == "current_price":
        assert "No price for AAPL" in str(notifier.send_error_alert.call_args)
    else:
        notifier.send_error_alert.assert_not_called()


@pytest.mark.parametrize("qty, price", [(400.0, 25.0), (10.0, 1000.0)])
def test_recorded_entry_is_not_used_for_a_split_position(
    sim, tmp_path, monkeypatch, qty, price
):
    """The record still held the entry from before the split, so a healthy
    position was sold as "Stop loss hit (entry $100.00, now $25.00)"."""
    om, rm, state, market_data = _held(sim, tmp_path)
    sim.state.positions["AAPL"] = {"qty": qty, "avg": 10_000 / qty}
    ctl(sim, "price", symbol="AAPL", price=price)
    market_data.get_current_price.return_value = price
    _without_prices(om, monkeypatch, "avg_entry_price")
    notifier = _exit_check(om, rm, state, market_data)
    assert _sells(sim) == []
    assert "no entry price" in str(notifier.send_error_alert.call_args)


@pytest.mark.parametrize("current", [80.0, None])
def test_startup_with_an_unknown_position_without_an_entry_price(
    sim, tmp_path, monkeypatch, current
):
    """Formatting the missing price ended the process, on every restart."""
    om, rm, state, market_data = _held(sim, tmp_path)
    state.record_position_close("AAPL")
    ctl(sim, "price", symbol="AAPL", price=80.0)
    _without_prices(
        om, monkeypatch, "avg_entry_price", *([] if current else ["current_price"])
    )
    notifier = Mock()
    main._sync_position_ledger(om.broker, state, notifier)
    alert = notifier.send_alert.call_args[0][0]
    assert "AAPL" in alert and "entry price" in alert
    held = state.get_open_positions().get("AAPL")
    if current:
        assert (held["qty"], held["entry_price"]) == (100.0, 80.0)
    else:
        assert held is None


def test_drift_halts_when_the_position_has_no_entry_price(sim, tmp_path, monkeypatch):
    om, rm, state, market_data = _held(sim, tmp_path)
    state.record_position_close("AAPL")
    _without_prices(om, monkeypatch, "avg_entry_price")
    monkeypatch.setenv("TRADING_PAUSED", "false")
    app_config = Mock(trading_paused=False)
    main._run_position_reconciliation(
        om.broker, {"AAPL": om}, app_config, Mock(), state
    )
    assert app_config.trading_paused is True
    assert os.environ["TRADING_PAUSED"] == "true"


@pytest.mark.parametrize(
    "age_minutes, order_filled, halted",
    [(0, True, False), (45, True, True), (0, None, True)],
)
def test_failed_order_lookup_is_no_position_drift(
    sim, tmp_path, monkeypatch, age_minutes, order_filled, halted
):
    """The last failed request of an outage was the lookup of a sell, the next
    one read the positions. The sale just made looked like drift and paused all
    entries until somebody changed a setting by hand."""
    om, rm, state, market_data = _held(sim, tmp_path)
    monkeypatch.setenv("TRADING_PAUSED", "false")
    if order_filled:
        om.close_position("AAPL", reason="test")
        (intent,) = state.list_open_intents()
        ctl(sim, "fill", client_order_id=intent["client_order_id"], qty=100, price=100.0)
        created = datetime.now(main.ET) - timedelta(minutes=age_minutes)
        state.update_submission_intent(
            intent["intent_id"], created_at=created.isoformat()
        )
    else:  # nothing explains why the position is gone
        sim.state.positions.clear()
    lookup = om.broker.get_order_by_client_id
    monkeypatch.setattr(
        om.broker, "get_order_by_client_id", Mock(side_effect=RuntimeError("503"))
    )
    app_config = Mock(trading_paused=False)
    args = (om.broker, {"AAPL": om}, app_config, Mock(), state)
    main._run_position_reconciliation(*args)
    assert app_config.trading_paused is halted
    if halted:
        return
    monkeypatch.setattr(om.broker, "get_order_by_client_id", lookup)
    main._run_position_reconciliation(*args)
    assert app_config.trading_paused is False
    assert state.get_open_positions() == {} and state.list_open_intents() == []


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_failed_lookup_of_a_strategy_order_is_no_drift_either(
    sim, tmp_path, monkeypatch, side
):
    monkeypatch.setenv("TRADING_PAUSED", "false")
    if side == "SELL":
        om, rm, state, _ = _held(sim, tmp_path)
        submit(om, SELL)
    else:
        om, rm, state = build(sim, tmp_path / "s.json")
        submit(om, BUY)
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    lookup = om.broker.get_order_by_client_id
    monkeypatch.setattr(
        om.broker, "get_order_by_client_id", Mock(side_effect=RuntimeError("503"))
    )
    app_config = Mock(trading_paused=False)
    args = (om.broker, {"AAPL": om}, app_config, Mock(), state)
    main._run_position_reconciliation(*args)
    assert app_config.trading_paused is False
    monkeypatch.setattr(om.broker, "get_order_by_client_id", lookup)
    main._run_position_reconciliation(*args)
    assert app_config.trading_paused is False
    assert ledger_qty(state) == (0 if side == "SELL" else 100)


def test_drift_beside_an_order_that_could_be_looked_up_still_halts(
    sim, tmp_path, monkeypatch
):
    """The broker answers that it does not know the order, so the order does not
    explain why the position is gone."""
    om, rm, state, _ = _held(sim, tmp_path)
    monkeypatch.setenv("TRADING_PAUSED", "false")
    lost = state.create_submission_intent("AAPL", "SELL", 100, "market")
    state.update_submission_intent(lost["intent_id"], status="uncertain")
    sim.state.positions.clear()
    app_config = Mock(trading_paused=False)
    main._run_position_reconciliation(
        om.broker, {"AAPL": om}, app_config, Mock(), state
    )
    assert app_config.trading_paused is True


def _telegram(om, rm):
    return TelegramCommandListener(
        "t",
        "1",
        om,
        rm,
        om.broker,
        om.notifier,
        om.config,
        global_risk=rm.global_risk,
        order_manager_map={"AAPL": om},
        strategy_configs={"AAPL": om.config},
    )


@pytest.mark.parametrize("already_booked", [False, True])
def test_close_all_covers_shares_the_broker_does_not_list_yet(
    sim, tmp_path, monkeypatch, already_booked
):
    """The entry filled a moment ago and Alpaca's position list did not show it.
    The answer was "Positions Closed", or "No open positions to close"."""
    om, rm, state = build(sim, tmp_path / "s.json")
    om.notifier = Mock()
    listener = _telegram(om, rm)
    submit(om, BUY)
    if not already_booked:
        listener._handle_command("/close_all")
    ctl(sim, "fill", client_order_id=last_coid(sim), qty=100, price=100.0)
    if already_booked:
        om.sync_open_intents()
    real_all, real_one = om.broker.get_all_positions, om.broker.get_position
    monkeypatch.setattr(om.broker, "get_all_positions", lambda: [])
    monkeypatch.setattr(om.broker, "get_position", lambda ticker: None)
    if already_booked:
        listener._handle_command("/close_all")
        assert "AAPL: 100 shares" in om.notifier.send_message.call_args[0][0]
    listener._handle_command("/confirm_close")
    answer = om.notifier.send_message.call_args[0][0]
    assert "Incomplete" in answer and "Positions Closed" not in answer
    monkeypatch.setattr(om.broker, "get_all_positions", real_all)
    monkeypatch.setattr(om.broker, "get_position", real_one)
    listener._handle_command("/close_all")
    listener._handle_command("/confirm_close")
    assert [o["qty"] for o in _sells(sim)] == [100.0]
