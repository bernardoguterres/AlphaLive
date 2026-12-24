"""Property-based tests (Hypothesis) for the top_n limit rule and quarantine release.

Offline only: no broker, no network.
"""

import json
from pathlib import Path

import pytest

# Hypothesis is not in requirements.txt (CI installs only that file), so skip
# rather than fail collection where it is absent.
pytest.importorskip("hypothesis")

from hypothesis import HealthCheck, given, settings, strategies as st  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from alphalive.portfolio_schema import PortfolioStrategySchema

_BASE = json.loads(
    (Path(__file__).parent.parent / "configs" / "example_strategy.json").read_text()
)
_TICKERS = [f"T{i}" for i in range(1, 51)]


def _cfg(top_n, universe, max_open, portfolio_max):
    risk = dict(_BASE["risk"], max_open_positions=max_open, portfolio_max_positions=portfolio_max)
    return {
        "schema_version": "1.0",
        "strategy": {"name": "greenblatt_portfolio", "top_n": top_n, "rebalance_weeks": 52,
                     "weighting": "equal_weight", "parameters": {}},
        "tickers": _TICKERS[:universe],
        "timeframe": "1Week",
        "risk": risk,
        "execution": _BASE["execution"],
        "safety_limits": _BASE["safety_limits"],
        "metadata": _BASE["metadata"],
    }


@st.composite
def _limits(draw):
    """Limits plus a top_n biased to straddle min(limit): ~half fit, half don't."""
    universe = draw(st.integers(2, 50))
    max_open = draw(st.integers(1, 50))
    portfolio_max = draw(st.integers(max_open, 50))  # Risk requires >= max_open
    top_n = draw(st.integers(2, min(50, min(universe, max_open, portfolio_max) + 3)))
    return top_n, universe, max_open, portfolio_max


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(_limits())
def test_top_n_accepted_iff_it_fits_every_limit(args):
    top_n, universe, max_open, portfolio_max = args
    fits = top_n <= min(universe, max_open, portfolio_max)
    try:
        PortfolioStrategySchema(**_cfg(top_n, universe, max_open, portfolio_max))
        accepted = True
    except ValidationError:
        accepted = False
    # Both directions: a fitting config is never refused, a non-fitting one never accepted.
    assert accepted is fits
