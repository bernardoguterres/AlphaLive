"""Tests for alphalive/portfolio/target_weights.py (independent top-N
equal-weight target-position calculator - not shared with AlphaLab's
PortfolioConstructor, parity-tested against it separately in
tests/test_portfolio_parity.py)."""

import pytest

from alphalive.portfolio.target_weights import compute_target_positions


def _candidates():
    return [
        {"ticker": "A", "combined_rank": 5},
        {"ticker": "B", "combined_rank": 1},
        {"ticker": "C", "combined_rank": 10},
        {"ticker": "D", "combined_rank": 3},
    ]


class TestComputeTargetPositions:

    def test_no_available_prices_returns_empty(self):
        positions = compute_target_positions(
            _candidates(), {}, portfolio_value=100_000, top_n=4
        )
        assert positions == []
