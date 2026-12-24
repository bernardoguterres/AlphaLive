"""Regression tests for the 2026-07-13 audit's Group 1 cross-repo
export-contract bugs (see testing/reports/Alpha_Pipeline_Integrated_Audit_2026-07-13.md
§6, blockers 5/6). Covers the strict per-strategy parameter models
(bug 1.5) and the trailing_stop_pct/trailing_stop_fraction rename (bug 1.4).
"""

import copy

import pytest
from pydantic import ValidationError

from alphalive.strategy_schema import StrategySchema


def test_rsi_mean_reversion_matching_aliases_no_conflict(sample_strategy_dict):
    """Both fields set but agreeing: not a conflict, and behaves the same
    as either alone."""
    config = copy.deepcopy(sample_strategy_dict)
    config["strategy"]["name"] = "rsi_mean_reversion"
    config["strategy"]["parameters"] = {"period": 21, "rsi_period": 21}

    schema = StrategySchema(**config)
    assert schema.strategy.parameters["period"] == 21


def test_rsi_mean_reversion_conflicting_aliases_rejected(sample_strategy_dict):
    """Both fields explicitly set to different values must fail loudly at
    config-load time rather than silently picking one - an ambiguous
    export/config should never produce an unpredictable live parameter."""
    config = copy.deepcopy(sample_strategy_dict)
    config["strategy"]["name"] = "rsi_mean_reversion"
    config["strategy"]["parameters"] = {"period": 9, "rsi_period": 21}

    with pytest.raises(ValidationError):
        StrategySchema(**config)


def test_drawdown_halt_enabled_export_is_refused(sample_strategy_dict):
    """AlphaLab's portfolio drawdown halt has no AlphaLive equivalent."""
    d = copy.deepcopy(sample_strategy_dict)
    d["risk"]["drawdown_halt_enabled"] = True
    with pytest.raises(ValidationError, match="drawdown halt"):
        StrategySchema(**d)
