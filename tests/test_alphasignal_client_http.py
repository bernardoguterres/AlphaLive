"""
Additional AlphaSignalClient coverage: the real get_sentiment() HTTP call
(httpx mocked, no network), and run_pre_execution_checks()'s None-client
passthrough and exception-handling branches. tests/test_alphasignal_client.py
already covers the threshold/direction logic and the concurrent-gather
wiring - this file fills in what wasn't reachable from those tests.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from alphalive.services.alphasignal_client import (
    GATE_STATUS_ERROR_BYPASS,
    AlphaSignalClient,
    run_pre_execution_checks,
)


def _mock_response(json_data, status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "error", request=MagicMock(), response=resp
        )
    else:
        resp.raise_for_status.return_value = None
    return resp


def _mock_async_client(response):
    client = AsyncMock()
    client.get = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


# ---------------------------------------------------------------------------
# run_pre_execution_checks() - None-client passthrough and error handling
# ---------------------------------------------------------------------------


async def test_run_pre_execution_checks_exception_fails_open():
    mock_client = MagicMock()

    async def _raise(*args, **kwargs):
        raise RuntimeError("alphasignal down")

    mock_client.is_execution_allowed = MagicMock(side_effect=lambda *a, **k: _raise())

    allowed, pred = await run_pre_execution_checks(
        alphasignal_client=mock_client,
        ticker="AAPL",
        signal_direction=2,
    )

    assert allowed is True
    assert pred == {"gate_status": GATE_STATUS_ERROR_BYPASS, "fail_policy": "open"}
