"""Regular full-day closures and early closes of the New York Stock Exchange.

Rule-based, so it needs no network and no yearly update. One-off closures
(storms, days of mourning) are not known here: callers must stay safe when a
session that this module expects is missing from the data.
"""

from datetime import date
from functools import lru_cache

from dateutil.easter import easter
from dateutil.relativedelta import MO, TH
from pandas import DateOffset, Timestamp
from pandas.tseries.offsets import Day


def _observed(day: date) -> date:
    """Saturday holidays move to Friday, Sunday holidays to Monday."""
    ts = Timestamp(day)
    if ts.weekday() == 5:
        ts -= Day(1)
    elif ts.weekday() == 6:
        ts += Day(1)
    return ts.date()


def _nth(year: int, month: int, weekday, day: int = 1) -> date:
    return (Timestamp(year, month, day) + DateOffset(weekday=weekday)).date()


@lru_cache(maxsize=None)
def nyse_holidays(year: int) -> frozenset:
    """Weekdays in `year` on which the exchange is closed all day."""
    days = {
        _nth(year, 1, MO(3)),  # Martin Luther King Jr. Day
        _nth(year, 2, MO(3)),  # Washington's Birthday
        (Timestamp(easter(year)) - Day(2)).date(),  # Good Friday
        _nth(year, 5, MO(-1), 31),  # Memorial Day
        _observed(date(year, 7, 4)),
        _nth(year, 9, MO(1)),  # Labor Day
        _nth(year, 11, TH(4)),  # Thanksgiving
        _observed(date(year, 12, 25)),
    }
    # A Saturday New Year's Day is not moved to Friday, 31 December (Rule 7.2).
    if date(year, 1, 1).weekday() != 5:
        days.add(_observed(date(year, 1, 1)))
    if year >= 2022:
        days.add(_observed(date(year, 6, 19)))  # Juneteenth
    return frozenset(days)


def is_nyse_holiday(day: date) -> bool:
    return day in nyse_holidays(day.year)


def is_nyse_early_close(day: date) -> bool:
    """Trading ends at 13:00 on the day before Independence Day, the day after
    Thanksgiving and Christmas Eve, when these are trading days."""
    if day.weekday() >= 5 or is_nyse_holiday(day):
        return False
    after_thanksgiving = (Timestamp(_nth(day.year, 11, TH(4))) + Day(1)).date()
    return (day.month, day.day) in ((7, 3), (12, 24)) or day == after_thanksgiving
