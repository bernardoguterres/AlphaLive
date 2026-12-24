"""Regression tests for audit bug 2.2 (2026-07-13): the dashboard's /ws
WebSocket endpoint bypassed HTTP Basic Auth entirely, because
@app.middleware("http") only wraps Starlette's "http" ASGI scope, never the
"websocket" scope - despite a code comment claiming coverage of "HTTP and
WebSocket upgrade". An unauthenticated client could stream full account
equity, cash, daily P&L, positions, and orders every 5 seconds.

ws_endpoint() now calls the shared _basic_auth_ok() check explicitly and
closes the connection (code 1008) before accept() if it fails.
"""

import base64
from unittest.mock import patch

import pytest
from starlette.websockets import WebSocketDisconnect

import dashboard.server as dashboard_server


def _basic_auth_header(password: str) -> str:
    token = base64.b64encode(f"anyuser:{password}".encode()).decode()
    return f"Basic {token}"


@pytest.fixture
def client_with_password(monkeypatch):
    monkeypatch.setattr(dashboard_server, "_PASSWORD", "correct-horse-battery-staple")
    from fastapi.testclient import TestClient

    return TestClient(dashboard_server.app)


@pytest.fixture
def client_no_password(monkeypatch):
    monkeypatch.setattr(dashboard_server, "_PASSWORD", "")
    from fastapi.testclient import TestClient

    return TestClient(dashboard_server.app)


class TestWebSocketAuthEnforced:
    def test_ws_rejects_connection_with_no_credentials(self, client_with_password):
        with pytest.raises(WebSocketDisconnect):
            with client_with_password.websocket_connect("/ws"):
                pass

    def test_ws_rejects_connection_with_wrong_password(self, client_with_password):
        headers = {"authorization": _basic_auth_header("wrong-password")}
        with pytest.raises(WebSocketDisconnect):
            with client_with_password.websocket_connect("/ws", headers=headers):
                pass

    def test_ws_rejects_malformed_authorization_header(self, client_with_password):
        headers = {"authorization": "Bearer some-token"}
        with pytest.raises(WebSocketDisconnect):
            with client_with_password.websocket_connect("/ws", headers=headers):
                pass

    def test_ws_accepts_connection_with_correct_credentials(self, client_with_password):
        headers = {"authorization": _basic_auth_header("correct-horse-battery-staple")}
        fake_payload = {"account": None, "positions": [], "orders": [], "risk": {}}
        with patch.object(
            dashboard_server, "_build_payload", return_value=fake_payload
        ):
            with client_with_password.websocket_connect("/ws", headers=headers) as ws:
                data = ws.receive_json()
                assert data == fake_payload

    def test_ws_allows_connection_when_no_password_configured(self, client_no_password):
        """DASHBOARD_PASSWORD unset = auth disabled entirely (documented
        no-op behavior) - must still work, this isn't a regression target."""
        fake_payload = {"account": None, "positions": [], "orders": [], "risk": {}}
        with patch.object(
            dashboard_server, "_build_payload", return_value=fake_payload
        ):
            with client_no_password.websocket_connect("/ws") as ws:
                data = ws.receive_json()
                assert data == fake_payload


class TestHttpAuthStillEnforced:
    """Sanity check that the refactor (extracting _basic_auth_ok) didn't
    regress the existing plain-HTTP auth path."""

    def test_http_route_rejects_missing_credentials(self, client_with_password):
        response = client_with_password.get("/api/health")
        assert response.status_code == 401

    def test_http_route_accepts_correct_credentials(self, client_with_password):
        headers = {"authorization": _basic_auth_header("correct-horse-battery-staple")}
        response = client_with_password.get("/api/health", headers=headers)
        assert response.status_code != 401


# ---------------------------------------------------------------------------
# Requests started by another website in the operator's browser. The browser
# sends them with the saved password, or needs none on localhost.
# ---------------------------------------------------------------------------

FOREIGN = ["https://evil.example", "http://localhost:3000", "null"]


@pytest.fixture
def paused(tmp_path, monkeypatch):
    from alphalive.state import BotState

    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state.json"))
    state = BotState(str(tmp_path / "state.json"))
    state.set_dashboard_pause(True)
    return state


@pytest.mark.parametrize("origin", FOREIGN)
def test_other_websites_cannot_clear_the_kill_switch(
    client_with_password, paused, origin
):
    headers = {
        "Authorization": _basic_auth_header("correct-horse-battery-staple"),
        "Origin": origin,
    }
    for path in ("/api/control/resume", "/api/control/pause", "/api/deploy"):
        assert client_with_password.post(path, headers=headers).status_code == 403
    assert paused.check_dashboard_paused() is True


@pytest.mark.parametrize("origin", ["http://testserver", "https://TESTSERVER", None])
def test_the_page_itself_and_scripts_can(client_no_password, paused, origin):
    headers = {"Origin": origin} if origin else {}
    answer = client_no_password.post("/api/control/resume", headers=headers)
    assert answer.status_code == 200
    assert paused.check_dashboard_paused() is False


@pytest.mark.parametrize("origin", FOREIGN)
def test_other_websites_cannot_read_the_account_feed(client_no_password, origin):
    with patch.object(dashboard_server, "_build_payload", return_value={"account": {}}):
        with client_no_password.websocket_connect(
            "/ws", headers={"Origin": "http://testserver"}
        ) as ws:
            assert ws.receive_json() == {"account": {}}
        with pytest.raises(WebSocketDisconnect) as refused:
            with client_no_password.websocket_connect(
                "/ws", headers={"Origin": origin}
            ) as ws:
                ws.receive_json()
    assert refused.value.code == 1008


@pytest.mark.parametrize(
    "headers, status",
    [
        ({"Origin": "https://testserver:443", "Host": "testserver"}, 200),
        ({"Origin": "https://dash.example", "X-Forwarded-Host": "dash.example"}, 200),
        ({"Origin": "https://dash.example", "Sec-Fetch-Site": "same-origin"}, 200),
        ({"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}, 403),
        ({"Origin": "https://evil.dash.example", "Sec-Fetch-Site": "same-site"}, 403),
        ({"Origin": "http://testserver:99999"}, 403),
        ({"Origin": "http://[broken"}, 403),
        # Same name, but http page and https dashboard: another site after all.
        ({"Origin": "http://testserver", "Sec-Fetch-Site": "cross-site"}, 403),
        ({"Origin": "http://testserver", "Sec-Fetch-Site": "none"}, 403),
        # Two proxies in a row: the browser asked for the first name.
        (
            {"Origin": "https://dash.example", "X-Forwarded-Host": "dash.example, b"},
            200,
        ),
        (
            {"Origin": "https://evil.example", "X-Forwarded-Host": "dash.example, b"},
            403,
        ),
    ],
)
def test_page_behind_a_proxy_that_changes_the_host(
    client_no_password, paused, headers, status
):
    answer = client_no_password.post("/api/control/resume", headers=headers)
    assert answer.status_code == status
