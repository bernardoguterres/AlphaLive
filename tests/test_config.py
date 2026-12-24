"""
Test Configuration Loading and Validation
"""

import json
import os
import pytest
from pathlib import Path

from alphalive.config import load_strategy
from alphalive.migrations import migrate_schema
from alphalive.strategy_schema import StrategySchema


def test_load_greenblatt_requires_weekly_bars(sample_strategy_dict, tmp_path):
    config = sample_strategy_dict
    config["strategy"] = {"name": "greenblatt_weekly", "parameters": {}}
    path = tmp_path / "greenblatt.json"
    config["timeframe"] = "1Week"
    path.write_text(json.dumps(config))
    assert load_strategy(str(path)).timeframe == "1Week"

    config["timeframe"] = "1Day"
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="Greenblatt Weekly requires 1Week"):
        load_strategy(str(path))


def test_example_env_file_loads_as_intended():
    """A comment behind an empty value is read as the value, and /tmp is wiped
    at reboot, which would lose the record of open positions."""
    from dotenv import dotenv_values

    path = Path(__file__).resolve().parent.parent / ".env.example"
    values = dotenv_values(path)
    assert values["ALPACA_PAPER"] == "true"
    assert not {k: v for k, v in values.items() if "#" in v or v.startswith("/tmp")}
