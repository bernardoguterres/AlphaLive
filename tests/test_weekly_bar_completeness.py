"""
Tests for weekly-bar completeness (2026-09-11 pass 3, objective 2):
market_data._resample_to_weekly() must never evaluate against the current,
still-incomplete trading week, and must not blindly discard a genuinely
complete final week either. The completeness cutoff is `min(last daily bar
in the data, explicit as_of)` - no wall-clock access inside the function
itself, so every test below passes as_of explicitly and needs no mocking of
datetime.now().
"""

from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from alphalive.data.market_data import MarketDataFetcher
from alphalive.utils.market_holidays import nyse_holidays

ET = ZoneInfo("America/New_York")


@pytest.fixture
def fetcher():
    return MarketDataFetcher.__new__(
        MarketDataFetcher
    )  # bypass __init__, no broker needed


def _daily_df(start, end):
    dates = pd.bdate_range(start, end, tz=ET)
    n = len(dates)
    return pd.DataFrame(
        {
            "open": [100.0 + i for i in range(n)],
            "high": [101.0 + i for i in range(n)],
            "low": [99.0 + i for i in range(n)],
            "close": [100.5 + i for i in range(n)],
            "volume": [1000] * n,
        },
        index=pd.DatetimeIndex(dates),
    )


def _ts(s):
    return pd.Timestamp(s, tz=ET)


# ---------------------------------------------------------------------------
# Monday / Tuesday-after-holiday / midweek
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "friday", ["2024-03-29", "2025-07-04", "2026-06-19", "2026-12-25", "2027-01-01"]
)
def test_monday_after_friday_holiday_uses_that_completed_week(fetcher, friday):
    """The exchange was closed on the Friday, so Thursday's bar completes the
    week. It used to be dropped, which made Monday's check fail as stale."""
    thursday = pd.Timestamp(friday) - pd.Timedelta(days=1)
    monday = pd.Timestamp(friday) + pd.Timedelta(days=3, hours=9, minutes=40)
    df = _daily_df("2024-01-08", f"{thursday:%Y-%m-%d}")
    weekly = fetcher._resample_to_weekly(df, as_of=monday)
    assert weekly.index[-1] == _ts(friday)
    assert weekly["close"].iloc[-1] == df["close"].iloc[-1]  # Thursday's close


def test_nyse_holidays_match_the_published_calendar():
    def published(year, *days):
        return {pd.Timestamp(f"{year}-{d}").date() for d in days}

    assert nyse_holidays(2021) == published(
        2021, "01-01", "01-18", "02-15", "04-02", "05-31", "07-05", "09-06", "11-25",
        "12-24",
    )  # fmt: skip
    # 1 January 2022 was a Saturday: the exchange stayed open on 31 December.
    assert nyse_holidays(2022) == published(
        2022, "01-17", "02-21", "04-15", "05-30", "06-20", "07-04", "09-05", "11-24",
        "12-26",
    )  # fmt: skip
    assert nyse_holidays(2026) == published(
        2026, "01-01", "01-19", "02-16", "04-03", "05-25", "06-19", "07-03", "09-07",
        "11-26", "12-25",
    )  # fmt: skip


# ---------------------------------------------------------------------------
# Historical / backtest-style datasets (as_of far in the "future" relative
# to the data, or omitted entirely) - never wall-clock-driven.
# ---------------------------------------------------------------------------


def test_as_of_omitted_falls_back_to_last_daily_bar_as_cutoff(fetcher):
    """No explicit as_of - purely data-driven using the last daily bar,
    matching the pre-pass-3 default behavior for any caller that doesn't
    pass one."""
    df = _daily_df("2024-01-08", "2024-01-17")  # ends midweek (Wed)
    weekly = fetcher._resample_to_weekly(df)  # no as_of

    assert _ts("2024-01-19") not in weekly.index
    assert _ts("2024-01-12") in weekly.index


def test_data_extends_past_as_of_does_not_leak_future_information(fetcher):
    """The data (unusually) contains bars past the explicit as_of - the
    cutoff must still be capped by as_of, never using bars beyond the
    evaluation time even if they're technically present in the frame."""
    df = _daily_df("2024-01-08", "2024-01-19")  # through the following Friday
    weekly = fetcher._resample_to_weekly(df, as_of=_ts("2024-01-17 12:00"))  # Wed

    assert _ts("2024-01-19") not in weekly.index  # not reached as of Wednesday
    assert _ts("2024-01-12") in weekly.index


# ---------------------------------------------------------------------------
# Empty and single-week inputs
# ---------------------------------------------------------------------------


def test_empty_input_returns_empty_output(fetcher):
    df = pd.DataFrame(
        {"open": [], "high": [], "low": [], "close": [], "volume": []},
        index=pd.DatetimeIndex([], tz=ET),
    )
    weekly = fetcher._resample_to_weekly(df, as_of=_ts("2024-01-15"))
    assert len(weekly) == 0


def test_single_incomplete_week_input_dropped_to_empty(fetcher):
    df = _daily_df("2024-01-08", "2024-01-09")  # Mon-Tue only
    weekly = fetcher._resample_to_weekly(df, as_of=_ts("2024-01-09 12:00"))
    assert len(weekly) == 0


# ---------------------------------------------------------------------------
# Friday session-completion boundary (2026-09-11 pass 4): a Friday-at-
# midnight weekly label must not be treated as "complete" merely because
# the calendar date arrived - the trading session on that Friday has to
# have actually closed. Reproduced directly against the OLD (date-only,
# midnight-normalized) comparison before this fix: as_of Friday 09:45 with
# a same-day partial Friday bar present in the data used to retain that
# week (a real defect - see market_data.py's _MARKET_CLOSE_TIME).
# ---------------------------------------------------------------------------


def test_timezone_aware_as_of_against_timezone_naive_daily_bars(fetcher):
    """df is tz-naive (no tz on the index) but as_of is tz-aware - must not
    raise, and must still apply the session-completion check correctly."""
    dates = pd.bdate_range("2024-01-08", "2024-01-12")  # no tz
    df = pd.DataFrame(
        {
            "open": [100.0 + i for i in range(len(dates))],
            "high": [101.0 + i for i in range(len(dates))],
            "low": [99.0 + i for i in range(len(dates))],
            "close": [100.5 + i for i in range(len(dates))],
            "volume": [1000] * len(dates),
        },
        index=pd.DatetimeIndex(dates),
    )
    weekly_morning = fetcher._resample_to_weekly(df, as_of=_ts("2024-01-12 09:45"))
    assert pd.Timestamp("2024-01-12") not in weekly_morning.index

    weekly_afternoon = fetcher._resample_to_weekly(df, as_of=_ts("2024-01-12 16:30"))
    assert pd.Timestamp("2024-01-12") in weekly_afternoon.index


# ---------------------------------------------------------------------------
# Daily bars remain unchanged (this function is only invoked for 1Week)
# ---------------------------------------------------------------------------
