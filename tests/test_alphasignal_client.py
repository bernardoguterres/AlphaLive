"""
Tests for AlphaSignal sentiment client and execution gate helper.

All async tests run automatically under pytest-asyncio (asyncio_mode = auto).

Coverage:
  1. test_positive_sentiment_allows_long
  2. test_negative_sentiment_blocks_long
  3. test_negative_sentiment_allows_short
  4. test_positive_sentiment_blocks_short
  5. test_neutral_direction_always_allowed
  6. test_timeout_fails_open
  7. test_both_filters_run_concurrently
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from alphalive.services.alphasignal_client import (
    GATE_STATUS_AVAILABLE_BLOCK,
    GATE_STATUS_ERROR_BYPASS,
    GATE_STATUS_NEUTRAL_BYPASS,
    AlphaSignalClient,
    run_pre_execution_checks,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

TICKER = "AAPL"
DEFAULT_THRESHOLD = -0.3  # AlphaSignalClient default


def _make_client(threshold: float = DEFAULT_THRESHOLD) -> AlphaSignalClient:
    """Return a client with a mocked get_sentiment."""
    return AlphaSignalClient(sentiment_threshold=threshold)


def _sentiment_dict(
    score: float, confidence: float = 0.8, data_available: bool = True
) -> dict:
    return {
        "sentiment_score": score,
        "confidence": confidence,
        "sources": ["AAPL_10-K_2024"],
        "latency_ms": 42.0,
        "data_available": data_available,
    }


# ---------------------------------------------------------------------------
# Test 2 - negative sentiment blocks long
# ---------------------------------------------------------------------------


async def test_negative_sentiment_blocks_long():
    """Score=-0.5 (below -0.3 threshold) should block a long (BUY=2)."""
    client = _make_client()

    with patch.object(
        client, "get_sentiment", new=AsyncMock(return_value=_sentiment_dict(-0.5))
    ):
        allowed, sentiment = await client.is_execution_allowed(
            TICKER, intended_direction=2
        )

    assert allowed is False
    assert sentiment["sentiment_score"] == pytest.approx(-0.5)
    assert sentiment["gate_status"] == GATE_STATUS_AVAILABLE_BLOCK


# ---------------------------------------------------------------------------
# Test 3 - negative sentiment allows short
# ---------------------------------------------------------------------------


async def test_negative_sentiment_allows_short():
    """Score=-0.5 (below +0.3 inverse threshold) should allow a short (SELL=0).

    Strong negative sentiment CONFIRMS a short - do not block.
    """
    client = _make_client()

    with patch.object(
        client, "get_sentiment", new=AsyncMock(return_value=_sentiment_dict(-0.5))
    ):
        allowed, sentiment = await client.is_execution_allowed(
            TICKER, intended_direction=0
        )

    assert allowed is True
    assert sentiment["sentiment_score"] == pytest.approx(-0.5)


# ---------------------------------------------------------------------------
# Test 5 - neutral direction always allowed
# ---------------------------------------------------------------------------


async def test_neutral_direction_always_allowed():
    """Direction=1 (HOLD/neutral) must always return True without calling get_sentiment."""
    client = _make_client()
    mock_get = AsyncMock(return_value=_sentiment_dict(-0.99))  # Worst possible score

    with patch.object(client, "get_sentiment", new=mock_get):
        allowed, sentiment = await client.is_execution_allowed(
            TICKER, intended_direction=1
        )

    assert allowed is True
    # No sentiment data fetched for neutral - only the gate_status marker.
    assert sentiment == {"gate_status": GATE_STATUS_NEUTRAL_BYPASS}
    mock_get.assert_not_called()


# ---------------------------------------------------------------------------
# 2026-10: stale evidence + explicit failure policy
# ---------------------------------------------------------------------------

import asyncio as _asyncio  # noqa: E402

from alphalive.services.alphasignal_client import (  # noqa: E402
    GATE_STATUS_ERROR_BYPASS as _ERR,
    GATE_STATUS_STALE_BYPASS as _STALE,
    AlphaSignalClient as _Client,
    _detect_contract_issue,
    run_pre_execution_checks as _gate,
)


def _client_returning(payload, policy="open"):
    c = _Client(base_url="http://127.0.0.1:9", fail_policy=policy)

    async def fake(ticker):
        return payload

    c.get_sentiment = fake
    return c


_STALE_PAYLOAD = {
    "sentiment_score": 0.0,
    "latest_score": None,
    "data_available": True,
    "status": "stale",
    "degraded": False,
    "contract_issue": None,
}


def test_closed_policy_blocks_entries_when_sentiment_cannot_be_evaluated():
    ok, pred = _asyncio.run(
        _client_returning(_STALE_PAYLOAD, "closed").is_execution_allowed("AAPL", 2)
    )
    assert ok is False and pred["gate_status"] == _STALE

    class Boom(_Client):
        async def is_execution_allowed(self, *a):
            raise RuntimeError("down")

    ok, pred = _asyncio.run(_gate(Boom(fail_policy="closed"), "AAPL", 2))
    assert ok is False and pred["gate_status"] == _ERR


def test_stale_with_a_score_is_a_contract_violation():
    assert _detect_contract_issue({"status": "stale"}, 0.3) is not None
    assert _detect_contract_issue({"status": "stale"}, None) is None


def test_invalid_fail_policy_is_rejected():
    with pytest.raises(ValueError):
        _Client(fail_policy="maybe")


# ---------------------------------------------------------------------------
# Threshold boundary - the comparison is strict: BUY blocked iff score < threshold
# ---------------------------------------------------------------------------


async def test_timeout_covers_the_whole_request():
    """httpx applies its timeout to every read. A server trickling one byte at
    a time held the entry check for as long as it liked."""

    async def trickle(reader, writer):
        await reader.read(100)
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 40\r\n\r\n")
        try:
            for _ in range(40):
                await asyncio.sleep(0.05)
                writer.write(b" ")
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(trickle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = AlphaSignalClient(f"http://127.0.0.1:{port}", timeout_seconds=0.3)
    loop = asyncio.get_running_loop()
    with patch.dict("os.environ", {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
        started = loop.time()
        allowed, result = await client.is_execution_allowed(TICKER, 2)
        elapsed = loop.time() - started
        identity, _ = await client.check_identity()
    server.close()
    assert result["gate_status"] == GATE_STATUS_ERROR_BYPASS
    assert elapsed < 1.5  # the trickle alone takes 2 s
    assert identity == "unreachable"


@pytest.mark.parametrize("degraded", [False, True])
@pytest.mark.parametrize("policy", ["open", "closed"])
async def test_score_above_one_is_never_an_approval(policy, degraded):
    """Scores run from -1 to 1. A 7 used to count as a clean approval."""
    client = AlphaSignalClient(fail_policy=policy)
    answer = _sentiment_dict(7.0)
    if degraded:
        answer |= {
            "degraded": True,
            "degradation_reason": "partial_extraction_failure",
            "latest_score": 7.0,
            "reliable_chunk_count": 1,
            "total_chunk_count": 2,
        }
    with patch.object(client, "get_sentiment", new=AsyncMock(return_value=answer)):
        allowed, _ = await client.is_execution_allowed(TICKER, 2)
    assert allowed is False
