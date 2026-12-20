"""Cross-repo schema contract test: AlphaLab's StrategyExportSchema vs
AlphaLive's StrategySchema.

Audit finding (E2E_Simulation_CodeQuality_Audit_2026-07-13, Part 14 #4): the
two schemas are hand-maintained Pydantic model trees with no shared source
or codegen - a field renamed/added on one side and not the other silently
drifts (this is exactly how the ma_crossover fast_period/slow_period vs.
short_window/long_window bug and the greenblatt_weekly trailing_stop_pct
unit-collision bug happened). This test is the "minimum bar" fix the audit
recommended: not a shared package, just a field-name-parity check between
the two live schema definitions that fails loudly on new drift.

Mirrored in AlphaLab/backend/tests/test_schema_contract.py so it fires in
either repo's test run.

Both repos are expected to live as sibling directories (their actual
deployment/checkout layout on this machine); if AlphaLab isn't present at
the expected relative path (e.g. an isolated single-repo checkout), the
whole module is skipped rather than failed.
"""

import copy
import sys
from pathlib import Path

import pytest

_PARENT = Path(__file__).resolve().parents[2]
_ALPHALAB_BACKEND = _PARENT / "AlphaLab" / "backend"
if not _ALPHALAB_BACKEND.is_dir() and (_PARENT / "alphalab" / "backend").is_dir():
    _ALPHALAB_BACKEND = _PARENT / "alphalab" / "backend"

if not _ALPHALAB_BACKEND.is_dir():
    pytest.skip(
        f"AlphaLab not found at {_ALPHALAB_BACKEND} - schema contract test "
        f"requires both repos checked out as sibling directories",
        allow_module_level=True,
    )

sys.path.insert(0, str(_ALPHALAB_BACKEND))

from strategy_schema import (  # noqa: E402
    BacktestPeriod as LabBacktestPeriod,
    ExecutionConfig,
    MetadataConfig,
    PerformanceMetrics,
    RiskConfig,
    SafetyLimitsConfig,
)
from strategy_schema import (  # noqa: E402
    MACrossoverParams,
    RSIMeanReversionParams,
    MomentumBreakoutParams,
    BollingerBreakoutParams,
    VWAPReversionParams,
    GreenblattWeeklyParams,
    BollingerRSIComboParams,
    TrendAdaptiveRSIParams,
)

from alphalive.strategy_schema import (  # noqa: E402
    BacktestPeriod as LiveBacktestPeriod,
    Execution,
    Metadata,
    Performance,
    Risk,
    SafetyLimits,
)
from alphalive.strategy_schema import (  # noqa: E402
    MACrossoverStrategyParams,
    RSIMeanReversionStrategyParams,
    MomentumBreakoutStrategyParams,
    BollingerBreakoutStrategyParams,
    VWAPReversionStrategyParams,
    GreenblattWeeklyStrategyParams,
    BollingerRSIComboStrategyParams,
    TrendAdaptiveRSIStrategyParams,
)


def _assert_field_parity(
    lab_cls, live_cls, *, lab_only=frozenset(), live_only=frozenset()
):
    """Assert lab_cls and live_cls declare the same Pydantic field names,
    modulo the explicitly documented exceptions in lab_only/live_only."""
    lab_fields = set(lab_cls.model_fields.keys())
    live_fields = set(live_cls.model_fields.keys())

    unexpected_lab_only = (lab_fields - live_fields) - lab_only
    unexpected_live_only = (live_fields - lab_fields) - live_only

    assert not unexpected_lab_only, (
        f"{lab_cls.__name__} has fields {lab_cls.__name__} exports that "
        f"{live_cls.__name__} does not read: {unexpected_lab_only}. "
        f"AlphaLive would silently ignore these values from a real export."
    )
    assert not unexpected_live_only, (
        f"{live_cls.__name__} expects fields not present in {lab_cls.__name__}: "
        f"{unexpected_live_only}. If AlphaLab never exports these, AlphaLive "
        f"silently falls back to its own defaults instead of the backtested value."
    )


# ---------------------------------------------------------------------------
# Envelope blocks (Risk, Execution, SafetyLimits, Metadata, BacktestPeriod,
# Performance) - all field sets match exactly today, no known exceptions.
# ---------------------------------------------------------------------------


def test_backtest_period_field_parity():
    _assert_field_parity(LabBacktestPeriod, LiveBacktestPeriod)


def test_performance_field_parity():
    _assert_field_parity(PerformanceMetrics, Performance)


def test_metadata_field_parity():
    _assert_field_parity(MetadataConfig, Metadata)


def test_risk_field_parity():
    _assert_field_parity(RiskConfig, Risk)


def test_execution_field_parity():
    # bear_market_filter is rolling out in both repos; allow it as lab_only or live_only during cross-repo rollout
    _assert_field_parity(
        ExecutionConfig,
        Execution,
        lab_only={"bear_market_filter"},
        live_only={"bear_market_filter"},
    )


def test_safety_limits_field_parity():
    _assert_field_parity(SafetyLimitsConfig, SafetyLimits)


# ---------------------------------------------------------------------------
# Per-strategy parameter blocks. rsi_simple is excluded - AlphaLab supports
# it as a backtestable strategy but it isn't in AlphaLive's StrategyName
# literal (not currently live-deployable), so there is no AlphaLive side to
# compare against.
# ---------------------------------------------------------------------------


def test_ma_crossover_param_field_parity():
    _assert_field_parity(MACrossoverParams, MACrossoverStrategyParams)


def test_rsi_mean_reversion_param_field_parity():
    # AlphaLab exports rsi_period; AlphaLive's signal_engine.py reads
    # "period". Fixed 2026-08-15: RSIMeanReversionStrategyParams.
    # reconcile_period_aliases() now adopts rsi_period's value as the
    # effective period when rsi_period is supplied and period is not (see
    # test_rsi_mean_reversion_alphalab_export_value_reaches_signal_param
    # below for the actual export-to-signal-value proof). "period" remains
    # a live-only field for field-set-parity purposes - it's still the name
    # signal_engine.py reads internally and old AlphaLive-only configs still
    # set it directly - but it is no longer a dropped-value gap.
    _assert_field_parity(
        RSIMeanReversionParams,
        RSIMeanReversionStrategyParams,
        live_only={"period"},
    )


def test_rsi_mean_reversion_alphalab_export_value_reaches_signal_param(
    sample_strategy_dict,
):
    """True cross-repo regression test for the RSI period parity bug fixed
    2026-08-15 (FINAL_ENGINEERING_AUDIT.md item 1).

    Proves the full chain, not just field-name equality:
    AlphaLab's real RSIMeanReversionParams model
      -> .model_dump() (what /api/strategies/export actually produces)
      -> AlphaLive's real StrategySchema/RSIMeanReversionStrategyParams
      -> the normalized parameters dict signal_engine.py's
         _rsi_mean_reversion_signal() reads via self.params.get("period", 14)

    for both a default and a non-default RSI period.
    """
    from alphalive.strategy_schema import StrategySchema

    def _export_and_reimport(rsi_period: int) -> int:
        lab_params = RSIMeanReversionParams(
            rsi_period=rsi_period,
            oversold=30,
            overbought=70,
            use_bb_confirmation=False,
            stop_loss_atr_mult=2.0,
            max_holding_days=40,
        )
        exported = lab_params.model_dump()
        assert "period" not in exported, (
            "AlphaLab's export no longer matches the documented shape this "
            "test proves against - it now exports 'period' directly, so "
            "this test (and the reconcile_period_aliases() fix it's "
            "regressing) may need updating."
        )

        config = copy.deepcopy(sample_strategy_dict)
        config["strategy"]["name"] = "rsi_mean_reversion"
        config["strategy"]["parameters"] = exported

        live_schema = StrategySchema(**config)
        return live_schema.strategy.parameters["period"]

    # Non-default: AlphaLab backtested rsi_period=9; AlphaLive must actually
    # use 9, not silently fall back to its own default of 14 (the bug).
    assert _export_and_reimport(9) == 9

    # Default: unaffected by the fix, still 14.
    assert _export_and_reimport(14) == 14


def test_momentum_breakout_param_field_parity():
    # atr_period is an AlphaLive-only tunable (indicators.py/signal_engine.py
    # both default it to 14) - AlphaLab has no equivalent internal concept to
    # export, this isn't a dropped backtested value.
    _assert_field_parity(
        MomentumBreakoutParams,
        MomentumBreakoutStrategyParams,
        live_only={"atr_period"},
    )


def test_bollinger_breakout_param_field_parity():
    # volume_ma_period is an AlphaLive-only tunable (indicators.py defaults
    # it to 20), not a value AlphaLab's BollingerBreakout backtest computes
    # or exports.
    _assert_field_parity(
        BollingerBreakoutParams,
        BollingerBreakoutStrategyParams,
        live_only={"volume_ma_period"},
    )


def test_vwap_reversion_param_field_parity():
    # vwap_std_period is an AlphaLive-only override (indicators.py defaults
    # it to vwap_period itself if unset) - not part of AlphaLab's export.
    _assert_field_parity(
        VWAPReversionParams,
        VWAPReversionStrategyParams,
        live_only={"vwap_std_period"},
    )


def test_bollinger_rsi_combo_param_field_parity():
    _assert_field_parity(BollingerRSIComboParams, BollingerRSIComboStrategyParams)


def test_trend_adaptive_rsi_param_field_parity():
    _assert_field_parity(TrendAdaptiveRSIParams, TrendAdaptiveRSIStrategyParams)


def test_greenblatt_weekly_param_field_parity():
    _assert_field_parity(GreenblattWeeklyParams, GreenblattWeeklyStrategyParams)


def test_no_new_strategy_types_silently_added_without_a_parity_test():
    """Guard against a 9th shared strategy being added to both schemas
    without a corresponding parity test above (the whole point of this
    file - a strategy present in both StrategyName literals but never
    diffed here would defeat the contract test silently)."""
    from alphalive.strategy_schema import _STRATEGY_PARAM_MODELS as live_models
    from strategy_schema import StrategyName as LabStrategyName

    lab_strategy_names = set(LabStrategyName.__args__)
    live_strategy_names = set(live_models.keys())
    shared = lab_strategy_names & live_strategy_names

    covered_by_this_file = {
        "ma_crossover",
        "rsi_mean_reversion",
        "momentum_breakout",
        "bollinger_breakout",
        "vwap_reversion",
        "bollinger_rsi_combo",
        "trend_adaptive_rsi",
        "greenblatt_weekly",
    }

    assert shared == covered_by_this_file, (
        f"Strategies shared by both schemas changed: {shared}. "
        f"Add/remove a corresponding _assert_field_parity test above and "
        f"update covered_by_this_file to match."
    )


def test_risk_trailing_stop_zero_allowed_when_disabled():
    """Verify that exports with trailing_stop_enabled=False and trailing_stop_pct=0.0
    (the AlphaLab default) load cleanly into AlphaLive without ge=0.5 errors."""
    risk = Risk(
        stop_loss_pct=2.0,
        take_profit_pct=5.0,
        max_position_size_pct=10.0,
        max_daily_loss_pct=3.0,
        max_open_positions=5,
        portfolio_max_positions=10,
        trailing_stop_enabled=False,
        trailing_stop_pct=0.0,
        commission_per_trade=0.0,
        drawdown_halt_enabled=False,
    )
    assert risk.trailing_stop_pct == 0.0
    assert risk.trailing_stop_enabled is False

    # If enabled, trailing_stop_pct < 0.1 must be refused
    with pytest.raises(ValueError, match="trailing_stop_pct must be >= 0.1"):
        Risk(
            stop_loss_pct=2.0,
            take_profit_pct=5.0,
            max_position_size_pct=10.0,
            max_daily_loss_pct=3.0,
            max_open_positions=5,
            portfolio_max_positions=10,
            trailing_stop_enabled=True,
            trailing_stop_pct=0.0,
            commission_per_trade=0.0,
            drawdown_halt_enabled=False,
        )


def test_harmonized_risk_and_safety_ranges():
    """Verify wide ranges permitted by AlphaLab backtest exports validate in AlphaLive."""
    risk = Risk(
        stop_loss_pct=0.1,
        take_profit_pct=180.0,
        max_position_size_pct=100.0,
        max_daily_loss_pct=45.0,
        max_open_positions=50,
        portfolio_max_positions=100,
        trailing_stop_enabled=False,
        trailing_stop_pct=0.0,
        commission_per_trade=85.0,
        drawdown_halt_enabled=False,
    )
    assert risk.take_profit_pct == 180.0
    assert risk.max_daily_loss_pct == 45.0
    assert risk.commission_per_trade == 85.0

    safety = SafetyLimits(
        max_trades_per_day=800,
        max_api_calls_per_hour=5000,
        signal_generation_timeout_seconds=45.0,
        broker_degraded_mode_threshold_failures=5,
    )
    assert safety.max_trades_per_day == 800
    assert safety.max_api_calls_per_hour == 5000
    assert safety.signal_generation_timeout_seconds == 45.0
