from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from dashboard import server


def test_dashboard_trades_match_each_visible_buy_lot_once(monkeypatch):
    def order(number, side, price, quantity=10, status="filled", ticker="AAPL"):
        filled = datetime(2026, 11, 25, number + 10, tzinfo=timezone.utc)
        return SimpleNamespace(
            id=str(number),
            symbol=ticker,
            side=side,
            qty=quantity,
            filled_qty=quantity,
            filled_avg_price=price,
            order_type="market",
            status=status,
            submitted_at=filled,
            updated_at=filled,
            filled_at=filled if status == "filled" else None,
        )

    broker = Mock()
    broker._retry_with_backoff.return_value = [
        order(6, "sell", 125, ticker="MSFT"),
        order(4, "sell", 125),
        order(3, "buy", 120, status="canceled"),
        order(2, "sell", 110),
        order(1, "buy", 100),
    ]
    monkeypatch.setattr(server, "_require_broker", lambda: broker)
    monkeypatch.setattr(server, "_read_state", dict)
    monkeypatch.setattr(server, "_PASSWORD", "")
    response = TestClient(server.app).get("/api/trades")
    assert response.status_code == 200
    rows = {row["id"]: row for row in response.json()["orders"]}
    assert rows["2"]["realized_pnl"] == 100
    assert rows["4"]["realized_pnl"] == 50
    assert rows["6"]["realized_pnl"] is None


@pytest.mark.parametrize(
    "reported_qty,reported_price,broker_status,intent_status,expected",
    [
        (
            2,
            95,
            "partially_filled",
            "partially_filled",
            (4, 90, -40, "partially_filled"),
        ),
        (0, None, "canceled", "partially_filled", (4, 90, -40, "partially_filled")),
        (0, None, "new", "cancelled", (4, 90, -40, "canceled")),
        (4, None, "partially_filled", "cancelled", (4, 90, -40, "canceled")),
        (2, 90, "partially_filled", "reconciled", (10, 84, -160, "filled")),
        (10, 84, "filled", "partially_filled", (10, 84, -160, "filled")),
    ],
)
def test_order_display_after_restart(
    tmp_path,
    monkeypatch,
    reported_qty,
    reported_price,
    broker_status,
    intent_status,
    expected,
):
    import json

    now = datetime.now(timezone.utc)

    def order(key, side, qty, price, status, at):
        return SimpleNamespace(
            id=key,
            client_order_id=f"client-{key}",
            symbol="AAPL",
            side=side,
            qty=10,
            filled_qty=qty,
            filled_avg_price=price,
            order_type="market",
            status=status,
            submitted_at=at,
            updated_at=at,
            filled_at=at if status == "filled" else None,
        )

    broker = Mock()
    broker._retry_with_backoff.return_value = [
        order("exit", "sell", reported_qty, reported_price, broker_status, now),
        order("entry", "buy", 10, 100, "filled", now - timedelta(minutes=2)),
    ]
    broker.get_account.side_effect = RuntimeError("No account snapshot")
    broker.get_market_hours.return_value = {"is_open": True}
    broker.get_all_positions.return_value = []
    state = tmp_path / "state.json"
    intent = dict(
        ticker="AAPL",
        side="CLOSE",
        broker_order_id="exit",
        client_order_id="client-exit",
        status=intent_status,
        filled_qty_applied=4,
        filled_value_applied=360,
    )
    if intent_status == "reconciled":
        intent.update(filled_qty_applied=10, filled_value_applied=840)
    state.write_text(
        json.dumps(
            {
                "submission_intents": {
                    "first": intent,
                    "other": dict(
                        intent,
                        broker_order_id="unrelated",
                        client_order_id="other",
                        filled_qty_applied=9,
                    ),
                }
            }
        )
    )
    monkeypatch.setenv("STATE_FILE", str(state))
    monkeypatch.setattr(server, "_get_broker", lambda: broker)
    monkeypatch.setattr(server, "_PASSWORD", "")
    client = TestClient(server.app)
    rest = client.get("/api/trades")
    assert rest.status_code == 200
    with client.websocket_connect("/ws") as ws:
        pushed = ws.receive_json()["orders"]
    assert pushed == rest.json()["orders"]
    row = pushed[0]
    assert (
        row["filled_qty"],
        row["filled_avg_price"],
        row["realized_pnl"],
        row["status"],
    ) == expected
