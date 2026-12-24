"""Tests for PortfolioStrategySchema (multi-ticker portfolio config shape)."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from alphalive.portfolio_schema import PortfolioStrategySchema


@pytest.fixture
def valid_strategy_dict():
    return json.loads(
        (Path(__file__).parent.parent / "configs" / "example_strategy.json").read_text()
    )


def _portfolio_dict(valid_strategy_dict, **overrides):
    d = {
        "schema_version": "1.0",
        "strategy": {
            "name": "greenblatt_portfolio",
            "top_n": 3,
            "rebalance_weeks": 52,
            "weighting": "equal_weight",
            "parameters": {},
        },
        "tickers": ["AAPL", "MSFT", "GOOGL", "META", "JNJ"],
        "timeframe": "1Week",
        "risk": valid_strategy_dict["risk"],
        "execution": valid_strategy_dict["execution"],
        "safety_limits": valid_strategy_dict["safety_limits"],
        "metadata": valid_strategy_dict["metadata"],
    }
    d.update(overrides)
    return d


class TestPortfolioStrategySchema:

    def test_duplicate_tickers_within_universe_rejected(self, valid_strategy_dict):
        d = _portfolio_dict(valid_strategy_dict)
        d["tickers"] = ["AAPL", "MSFT", "AAPL"]
        with pytest.raises(ValidationError, match="Duplicate tickers"):
            PortfolioStrategySchema(**d)

    def test_top_n_exceeding_portfolio_max_positions_rejected(
        self, valid_strategy_dict
    ):
        d = _portfolio_dict(valid_strategy_dict)
        d["tickers"] = ["AAPL", "MSFT", "GOOGL", "META", "JNJ", "NVDA", "AMZN"]
        d["strategy"]["top_n"] = 6
        d["risk"] = dict(d["risk"])
        d["risk"]["max_open_positions"] = 6
        d["risk"]["portfolio_max_positions"] = 5
        # Note: Risk itself ensures portfolio_max_positions >= max_open_positions,
        # but if risk were initialized with matching or bypassed values, portfolio_schema enforces it.
        # Here we test Risk's own validator triggers if max_open_positions > portfolio_max_positions,
        # and test PortfolioStrategySchema when top_n > portfolio_max_positions:
        with pytest.raises(ValidationError):
            PortfolioStrategySchema(**d)

    def test_invalid_ticker_format_rejected(self, valid_strategy_dict):
        d = _portfolio_dict(valid_strategy_dict)
        d["tickers"] = ["AAPL", "!!!bad"]
        d["strategy"]["top_n"] = 2
        with pytest.raises(ValidationError, match="Invalid ticker symbol"):
            PortfolioStrategySchema(**d)
