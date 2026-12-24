"""
Tests for AlphaSignal's finalized degradation contract (objective 5 of the
2026-09-11 hardening pass): status/degraded/degradation_reason/
reliable_chunk_count/total_chunk_count on GET /sentiment/{ticker}, and the
defensive validation of impossible field combinations.

All HTTP calls are mocked (httpx.AsyncClient patched) - no network, no real
AlphaSignal service.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from alphalive.services.alphasignal_client import (
    GATE_STATUS_AVAILABLE_BLOCK,
    GATE_STATUS_ERROR_BYPASS,
    GATE_STATUS_FULL_DEGRADED_BYPASS,
    GATE_STATUS_INVALID_RESPONSE_BYPASS,
    GATE_STATUS_NO_DATA_BYPASS,
    GATE_STATUS_PARTIAL_DEGRADED_BLOCK,
    GATE_STATUS_PARTIAL_DEGRADED_BYPASS,
    GATE_STATUS_PARTIAL_DEGRADED_PASS,
    GATE_STATUS_STALE_BYPASS,
    AlphaSignalClient,
    run_pre_execution_checks,
)

TICKER = "AAPL"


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


def _mock_async_client(response=None, raise_exc=None):
    client = AsyncMock()
    if raise_exc is not None:
        client.get = AsyncMock(side_effect=raise_exc)
    else:
        client.get = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


async def _allowed(client, data, direction=2, status_code=200):
    response = _mock_response(data, status_code=status_code)
    mock_client = _mock_async_client(response)
    with patch(
        "alphalive.services.alphasignal_client.httpx.AsyncClient",
        return_value=mock_client,
    ):
        return await client.is_execution_allowed(TICKER, direction)


# ---------------------------------------------------------------------------
# Genuine positive / negative / neutral (status="ok", degraded=false)
# ---------------------------------------------------------------------------


async def test_genuine_negative_blocks_long():
    client = AlphaSignalClient(sentiment_threshold=-0.3)
    allowed, sentiment = await _allowed(
        client, {"status": "ok", "degraded": False, "latest_score": -0.9, "signals": []}
    )
    assert allowed is False
    assert sentiment["gate_status"] == GATE_STATUS_AVAILABLE_BLOCK


# ---------------------------------------------------------------------------
# No data
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("policy,expected", [("open", True), ("closed", False)])
async def test_null_score_without_status_is_not_scored_as_neutral(policy, expected):
    """A legacy response with no status and a null score carries no evidence.
    It used to be coerced to 0.0 and approved as available_pass regardless of
    the fail policy."""
    client = AlphaSignalClient(fail_policy=policy)
    allowed, sentiment = await _allowed(client, {"latest_score": None, "signals": []})
    assert sentiment["gate_status"] == GATE_STATUS_NO_DATA_BYPASS
    assert sentiment["sentiment_score"] is None
    assert allowed is expected


@pytest.fixture
def dated_partial_response(monkeypatch):
    received_at = datetime(2026, 1, 2, 0, 5, tzinfo=timezone.utc)
    utc_clock = MagicMock()
    utc_clock.now.side_effect = lambda tz: received_at.astimezone(tz)
    monkeypatch.setattr(
        "alphalive.services.alphasignal_client.datetime", utc_clock, raising=False
    )
    today = received_at.date()
    return {
        "status": "degraded",
        "degraded": True,
        "degradation_reason": "partial_extraction_failure",
        "latest_score": 0.8,
        "reliable_chunk_count": 1,
        "total_chunk_count": 2,
        "as_of": (today - timedelta(days=2)).isoformat(),
        "freshness_days": 30,
        # The newer document failed extraction and did not contribute.
        "last_document_date": (today - timedelta(days=2)).isoformat(),
        "signals": [
            {
                "date": (today - timedelta(days=32)).isoformat(),
                "source": "Synthetic filing",
                "score": 0.8,
                "confidence": 0.9,
                "reliable": True,
            }
        ],
    }


@pytest.mark.parametrize("policy,expected_allowed", [("open", True), ("closed", False)])
@pytest.mark.parametrize(
    "overrides,expected_status",
    [
        ({"status": "no_data", "degraded": False}, GATE_STATUS_NO_DATA_BYPASS),
        ({"status": None, "data_available": False}, GATE_STATUS_NO_DATA_BYPASS),
        ({"reliable_chunk_count": 0}, GATE_STATUS_PARTIAL_DEGRADED_BYPASS),
        ({"degradation_reason": "unknown"}, GATE_STATUS_PARTIAL_DEGRADED_BYPASS),
    ],
    ids=["no-data", "data-unavailable", "zero-reliable-chunks", "unknown-degradation"],
)
async def test_expiry_preserves_unusable_response_status(
    dated_partial_response, overrides, expected_status, policy, expected_allowed
):
    response = {**dated_partial_response, **overrides}
    allowed, sentiment = await _allowed(AlphaSignalClient(fail_policy=policy), response)

    assert allowed is expected_allowed
    assert sentiment["gate_status"] == expected_status
    assert sentiment["fail_policy"] == policy
    assert sentiment["status"] == response["status"]
    assert sentiment["sentiment_score"] is None
    assert sentiment["latest_score"] is None


@pytest.mark.parametrize("window", [32, None], ids=["inclusive-cutoff", "legacy"])
async def test_cutoff_and_legacy_partial_scores_remain_evaluable(
    dated_partial_response, window
):
    dated_partial_response["freshness_days"] = window
    if window is None:
        del dated_partial_response["freshness_days"]
        del dated_partial_response["as_of"]

    allowed, sentiment = await _allowed(
        AlphaSignalClient(fail_policy="closed"), dated_partial_response
    )

    assert sentiment["gate_status"] == GATE_STATUS_PARTIAL_DEGRADED_PASS
    assert sentiment["sentiment_score"] == 0.8
    assert allowed is True


async def test_expired_contributor_invalidates_aggregate_with_newer_scored_evidence(
    dated_partial_response,
):
    fresh = {
        **dated_partial_response["signals"][0],
        "date": dated_partial_response["as_of"],
    }
    dated_partial_response["signals"].insert(0, fresh)
    dated_partial_response.update(
        status="ok", degraded=False, degradation_reason=None, reliable_chunk_count=2
    )

    allowed, sentiment = await _allowed(
        AlphaSignalClient(fail_policy="closed"), dated_partial_response
    )

    assert sentiment["gate_status"] == GATE_STATUS_STALE_BYPASS
    assert sentiment["sentiment_score"] is None
    assert allowed is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("freshness_days", True),
        ("freshness_days", 30.0),
        ("freshness_days", -1),
        ("signals", []),
        ("signals", {"date": "2026-01-01"}),
        ("date", None),
        ("date", "2025-02-30"),
        ("date", "2026-01-03"),
    ],
)
async def test_invalid_freshness_metadata_is_unavailable(
    dated_partial_response, field, value
):
    if field == "date":
        dated_partial_response["signals"][0]["date"] = value
    else:
        dated_partial_response[field] = value

    allowed, sentiment = await _allowed(
        AlphaSignalClient(fail_policy="closed"), dated_partial_response
    )

    assert sentiment["gate_status"] == GATE_STATUS_INVALID_RESPONSE_BYPASS
    assert sentiment["fail_policy"] == "closed"
    assert sentiment["sentiment_score"] is None
    assert sentiment["latest_score"] is None
    assert allowed is False


# ---------------------------------------------------------------------------
# Partial / full degradation
# ---------------------------------------------------------------------------


async def test_full_degradation_fails_open_distinctly():
    client = AlphaSignalClient()
    allowed, sentiment = await _allowed(
        client,
        {
            "status": "degraded",
            "degraded": True,
            "degradation_reason": "full_extraction_failure",
            "latest_score": None,
            "reliable_chunk_count": 0,
            "total_chunk_count": 5,
        },
    )
    assert allowed is True
    assert sentiment["gate_status"] == GATE_STATUS_FULL_DEGRADED_BYPASS


async def test_valid_partial_degradation_with_blocking_score_is_evaluated_not_bypassed():
    """Established policy (2026-09-11): a structurally valid partial
    degradation (reliable_chunk_count > 0, non-null latest_score) is
    evaluated through the normal threshold policy, tagged distinctly as
    degraded - it must actually BLOCK here, not fail open."""
    client = AlphaSignalClient(sentiment_threshold=-0.3)
    allowed, sentiment = await _allowed(
        client,
        {
            "status": "degraded",
            "degraded": True,
            "degradation_reason": "partial_extraction_failure",
            "latest_score": -0.9,  # blocks under the normal threshold policy
            "reliable_chunk_count": 2,
            "total_chunk_count": 5,
        },
    )
    assert allowed is False
    assert sentiment["gate_status"] == GATE_STATUS_PARTIAL_DEGRADED_BLOCK


async def test_partial_degradation_null_score_fails_open():
    """A null latest_score means there is nothing to score regardless of
    degradation_reason - treated the same as full degradation (no usable
    evidence), not scored as a valid partial evaluation."""
    client = AlphaSignalClient(sentiment_threshold=-0.3)
    allowed, sentiment = await _allowed(
        client,
        {
            "status": "degraded",
            "degraded": True,
            "degradation_reason": "partial_extraction_failure",
            "latest_score": None,
            "reliable_chunk_count": 3,
            "total_chunk_count": 5,
        },
    )
    assert allowed is True
    assert sentiment["gate_status"] == GATE_STATUS_FULL_DEGRADED_BYPASS


# ---------------------------------------------------------------------------
# Timeout / 5xx / malformed JSON
# ---------------------------------------------------------------------------


async def test_timeout_fails_open():
    client = AlphaSignalClient()
    mock_client = _mock_async_client(raise_exc=httpx.TimeoutException("timed out"))
    with patch(
        "alphalive.services.alphasignal_client.httpx.AsyncClient",
        return_value=mock_client,
    ):
        allowed, sentiment = await client.is_execution_allowed(TICKER, 2)
    assert allowed is True
    assert sentiment["gate_status"] == GATE_STATUS_ERROR_BYPASS


# ---------------------------------------------------------------------------
# Impossible field combinations - defensive validation
# ---------------------------------------------------------------------------


async def test_status_ok_but_data_unavailable_is_invalid():
    client = AlphaSignalClient()
    allowed, sentiment = await _allowed(
        client,
        {
            "status": "ok",
            "degraded": False,
            "data_available": False,
            "latest_score": 0.2,
        },
    )
    assert allowed is True
    assert sentiment["gate_status"] == GATE_STATUS_INVALID_RESPONSE_BYPASS
    assert sentiment["contract_issue"] is not None
    assert sentiment["status"] == "ok"
    assert sentiment["sentiment_score"] is None
    assert sentiment["latest_score"] is None


async def test_full_degradation_with_non_null_score_is_invalid():
    client = AlphaSignalClient()
    allowed, sentiment = await _allowed(
        client,
        {
            "status": "degraded",
            "degraded": True,
            "degradation_reason": "full_extraction_failure",
            "latest_score": 0.5,  # should be null for a full failure
        },
    )
    assert allowed is True
    assert sentiment["gate_status"] == GATE_STATUS_INVALID_RESPONSE_BYPASS


async def test_reliable_chunk_count_exceeds_total_is_invalid():
    client = AlphaSignalClient()
    allowed, sentiment = await _allowed(
        client,
        {
            "status": "ok",
            "degraded": False,
            "latest_score": 0.1,
            "reliable_chunk_count": 9,
            "total_chunk_count": 3,
        },
    )
    assert allowed is True
    assert sentiment["gate_status"] == GATE_STATUS_INVALID_RESPONSE_BYPASS


# ---------------------------------------------------------------------------
# Sentiment block / allow / bypass, and that bypass never touches other
# risk gates (the gate only informs is_execution_allowed's own decision -
# it has no reference to RiskManager/OrderManager at all, so this proves
# it structurally rather than by mocking those out).
# ---------------------------------------------------------------------------


async def test_disabled_client_bypasses_via_run_pre_execution_checks():
    allowed, pred = await run_pre_execution_checks(None, TICKER, 2)
    assert allowed is True
    assert pred["gate_status"] == "disabled_bypass"
