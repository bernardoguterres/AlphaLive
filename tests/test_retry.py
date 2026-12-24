"""Tests for the shared retry-with-backoff helper."""

from unittest.mock import MagicMock, patch

import pytest

from alphalive.utils.retry import RetryDecision, RetryOutcome, retry_with_backoff


def test_retry_with_backoff_retries_then_succeeds():
    func = MagicMock(side_effect=[ValueError("transient"), "ok"])

    with patch("alphalive.utils.retry.time.sleep") as mock_sleep:
        result = retry_with_backoff(
            func, classify=lambda e: RetryOutcome(RetryDecision.RETRY), max_retries=3
        )

    assert result == "ok"
    assert func.call_count == 2
    mock_sleep.assert_called_once()
