"""
Market Data Fetcher

Fetches historical and real-time market data from Alpaca using alpaca-py.
Includes caching, data validation, and rate limit handling.

Signal-data policy (2026-10 repair):
- COMPLETED BARS ONLY. A daily bar is used only after its session closed
  (16:00 ET); an intraday bar only after its interval ended. The previous
  fetch included today's in-progress daily bar at 9:35 ET (5 minutes of
  trading as its "close"/volume) - a different decision basis from
  AlphaLab, which decides on completed closes and fills at the next open.
  The 9:35 ET evaluation therefore decides on the prior completed session
  and its order executes near today's open - the live analogue of the
  backtest's "signal at close N, fill at open N+1".
- ADJUSTED SIGNAL HISTORY. Bars are requested with adjustment=all (split +
  dividend), matching AlphaLab's yfinance auto_adjust=True, so a split
  inside the lookback window cannot fabricate a crash in the indicators.
- RAW EXECUTABLE PRICES. Order sizing, decision prices, slippage and
  SL/TP checks use get_current_price() (latest raw trade) and the broker's
  own raw position/fill prices. Adjusted bar prices are never sent as, or
  compared with, executable prices.
"""

import logging
import math
import os
from datetime import date, datetime, time as _time, timedelta
from math import ceil
from typing import Optional, Callable, Any
from zoneinfo import ZoneInfo

import pandas as pd
from alpaca.data import StockHistoricalDataClient
from alpaca.data.enums import Adjustment
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.common.exceptions import APIError as AlpacaAPIError

from alphalive.broker.transport import install_request_timeout
from alphalive.utils.market_holidays import is_nyse_early_close, is_nyse_holiday
from alphalive.utils.retry import RetryDecision, RetryOutcome, retry_with_backoff

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")

# Regular US equity market close (ET) - the session-completion boundary
# _resample_to_weekly uses when an explicit as_of falls on the trailing
# week's own Friday (see that method's docstring). Ordinary session close
# only: daily and weekly bars do not count as complete sooner on an early close.
_MARKET_CLOSE_TIME = _time(16, 0)
_MARKET_OPEN_TIME = _time(9, 30)
_EARLY_CLOSE_TIME = _time(13, 0)


def _session(day: date) -> Optional[tuple]:
    """Open and close of the regular session on `day` in ET, None without one."""
    if day.weekday() >= 5 or is_nyse_holiday(day):
        return None
    close = _EARLY_CLOSE_TIME if is_nyse_early_close(day) else _MARKET_CLOSE_TIME
    return (
        pd.Timestamp.combine(day, _MARKET_OPEN_TIME).tz_localize(ET),
        pd.Timestamp.combine(day, close).tz_localize(ET),
    )


def _trading_minutes(start: pd.Timestamp, end: pd.Timestamp) -> float:
    """Regular trading time between two times: no nights, weekends or holidays."""
    start, end = start.tz_convert(ET), end.tz_convert(ET)
    seconds, day = 0.0, start.date()
    while day <= end.date():
        session = _session(day)
        if session:
            part = min(end, session[1]) - max(start, session[0])
            seconds += max(0.0, part.total_seconds())
        day += timedelta(days=1)
    return seconds / 60


def fetch_tf_name(timeframe: str) -> str:
    """1Week strategies fetch daily bars (resampled later)."""
    return "1Day" if timeframe == "1Week" else timeframe


def missing_newest_bar(
    df: pd.DataFrame, timeframe: str, now: datetime
) -> Optional[pd.Timestamp]:
    """Label of the newest completed bar when `df` does not reach it, else None.

    A provider can be late with a bar, and has none for an interval without a
    trade or for a one-off closure of the exchange. Weekly bars are covered by
    the staleness limit.
    """
    now_ts = pd.Timestamp(now).tz_convert(ET)
    closed_today = now_ts.time() >= _MARKET_CLOSE_TIME
    if timeframe == "1Day":
        day = now_ts.normalize().tz_localize(None)
        if not closed_today:
            day -= pd.Timedelta(days=1)
        while day.weekday() >= 5 or is_nyse_holiday(day.date()):
            day -= pd.Timedelta(days=1)
        return day if df.index[-1].date() < day.date() else None
    if timeframe in ("15Min", "1Hour"):
        session = _session(now_ts.date())
        if session is None or now_ts >= session[1]:
            return None
        step = pd.Timedelta(minutes=15 if timeframe == "15Min" else 60)
        end = now_ts.floor(step)
        if end <= session[0]:
            # Nothing of today's session has completed yet: the last bar of the
            # session before.
            day = now_ts.date() - timedelta(days=1)
            while _session(day) is None:
                day -= timedelta(days=1)
            end = _session(day)[1]
        return end - step if df.index[-1] < end - step else None
    return None


class DataStaleError(Exception):
    """Raised when data is too old for the configured timeframe."""

    pass


class MarketDataFetcher:
    """
    Fetch historical and real-time market data from Alpaca.

    Features:
    - Caching with 5-minute TTL
    - Data quality validation
    - Staleness detection by timeframe
    - Rate limit handling with retry logic
    """

    def __init__(self, api_key: str, secret_key: str):
        """
        Initialize MarketDataFetcher.

        Args:
            api_key: Alpaca API key
            secret_key: Alpaca secret key
        """
        self.client = StockHistoricalDataClient(
            api_key,
            secret_key,
            url_override=os.environ.get("ALPACA_DATA_URL") or None,
        )
        install_request_timeout(self.client)
        # IEX is the free-tier feed (a small share of consolidated volume);
        # set ALPACA_DATA_FEED=sip on a subscription that includes it.
        self.feed = os.environ.get("ALPACA_DATA_FEED", "iex")
        self.cache = {}
        self.cache_ttl_seconds = 300  # 5 minutes for intraday data
        # Weekly bars change at most once per day; cache for a full trading day
        self._weekly_cache_ttl_seconds = 24 * 3600

        logger.info("MarketDataFetcher initialized")

    def get_latest_bars(
        self, ticker: str, timeframe: str, lookback_bars: int = 200
    ) -> pd.DataFrame:
        """
        Fetch the most recent N bars for a ticker.

        Args:
            ticker: Stock ticker symbol
            timeframe: "1Day" | "1Hour" | "15Min"
            lookback_bars: Number of bars to fetch (default 200)

        Returns:
            DataFrame with columns: timestamp, open, high, low, close, volume
            Index is timezone-aware datetime (US/Eastern).
            attrs["missing_bar"] is set when the newest completed bar is not
            in it yet (see missing_newest_bar).

        Raises:
            DataStaleError: If data is too old for the timeframe
            ValueError: If data is missing or insufficient
        """
        # Check cache first
        cached = self._get_from_cache(ticker, timeframe, lookback_bars)
        if cached is not None:
            return cached

        # Fetch from Alpaca with retry logic
        try:
            logger.info(f"Fetching {lookback_bars} bars of {ticker} @ {timeframe}")

            # Map timeframe to Alpaca format
            tf = self._map_timeframe(timeframe)

            # Calculate start date (fetch extra to ensure we have enough)
            # For daily: lookback_bars * 2 days (accounts for weekends/holidays)
            if timeframe == "1Week":
                # Fetch daily bars and resample: need lookback_bars weeks of daily data
                # Add 20% buffer for weekends/holidays
                days_back = int(lookback_bars * 7 * 1.2)
            elif timeframe == "1Day":
                days_back = lookback_bars * 2
            else:  # 1Hour or 15Min
                bars_per_session, min_days = (
                    (6, 30) if timeframe == "1Hour" else (26, 14)
                )
                # Convert regular sessions to calendar days. Allow for
                # holidays, shortened sessions and a partial day at either end.
                calendar_days = lookback_bars * 7 / (bars_per_session * 5)
                days_back = max(min_days, ceil(calendar_days * 1.05) + 5)

            start_date = datetime.now(ET) - timedelta(days=days_back)
            end_date = datetime.now(ET)

            # For 1Week: always fetch daily bars from Alpaca, then resample
            fetch_tf = TimeFrame.Day if timeframe == "1Week" else tf

            request = StockBarsRequest(
                symbol_or_symbols=ticker,
                timeframe=fetch_tf,
                start=start_date,
                end=end_date,
                feed=self.feed,
                adjustment=Adjustment.ALL,
            )

            # Fetch with retry logic
            bars = self._fetch_with_retry(lambda: self.client.get_stock_bars(request))

            # Convert to DataFrame
            df = bars.df
            if df.empty:
                raise ValueError(f"No data returned for {ticker}")

            # Alpaca returns MultiIndex (symbol, timestamp), flatten it
            if isinstance(df.index, pd.MultiIndex):
                df = df.reset_index(level=0, drop=True)

            # Rename columns to lowercase
            df = df.rename(columns=str.lower)

            # Ensure timezone-aware index
            if df.index.tz is None:
                df.index = df.index.tz_localize("UTC").tz_convert(ET)
            elif str(df.index.tz) != "America/New_York":
                df.index = df.index.tz_convert(ET)

            prices = df[["open", "high", "low", "close"]]
            usable = ((prices > 0) & (prices < math.inf)).all(axis=1)
            if not usable.all():
                logger.warning(
                    f"{ticker}: left out {int((~usable).sum())} bar(s) with an "
                    f"impossible price, the last of {df.index[~usable][-1]}"
                )
                df = df[usable]

            # Completed bars only (see module docstring).
            df = self._drop_incomplete_bars(
                df, fetch_tf_name(timeframe), datetime.now(ET)
            )
            if df.empty:
                raise ValueError(f"No completed bars returned for {ticker}")

            # Resample daily → weekly (week ending Friday) for 1Week strategies.
            # `as_of` makes the wall-clock read explicit here at the call
            # site (not hidden inside the resampler, which touches no
            # clock) - "now" is what makes today's still-forming week
            # incomplete for a live fetch.
            if timeframe == "1Week":
                df = self._resample_to_weekly(df, as_of=datetime.now(ET))

            # Keep only the last N bars
            df = df.tail(lookback_bars)

            logger.info(
                f"Fetched {len(df)} bars for {ticker} "
                f"(latest: {df.index[-1].strftime('%Y-%m-%d %H:%M:%S %Z')})"
            )

            # Validate data quality
            self._validate_data_quality(df, ticker, timeframe)
            missing = missing_newest_bar(df, timeframe, datetime.now(ET))
            if missing is not None:
                df.attrs["missing_bar"] = missing

            # Cache it
            self.cache[ticker] = {
                "bars": df,
                "timestamp": datetime.now(ET),
                "timeframe": timeframe,
                "lookback_bars": lookback_bars,
            }

            return df

        except DataStaleError:
            # Re-raise staleness errors
            raise
        except Exception as e:
            logger.error(f"Failed to fetch data for {ticker}: {e}", exc_info=True)
            raise

    def get_current_price(self, ticker: str) -> float:
        """
        Get the most recent price for a ticker.

        Args:
            ticker: Stock ticker symbol

        Returns:
            Current price (from latest trade)

        Raises:
            Exception: If unable to fetch price from API or cache
        """
        try:
            request = StockLatestTradeRequest(symbol_or_symbols=ticker)
            latest_trade = self._fetch_with_retry(
                lambda: self.client.get_stock_latest_trade(request)
            )
            price = latest_trade[ticker].price
            if not (math.isfinite(price) and price > 0):
                # 0 would trigger a stop-loss, NaN would disable it.
                raise ValueError(f"latest trade has an unusable price: {price}")
            logger.debug(f"Current price for {ticker}: ${price:.2f}")
            return price

        except Exception as e:
            logger.warning(f"Failed to get current price for {ticker}: {e}")
            # No fallback to cached bars: those are split/dividend-ADJUSTED,
            # completed-bar closes (yesterday's close at 9:35), not an
            # executable raw price for sizing or SL/TP. Callers handle the
            # failure: an entry check is a retryable failed attempt; the exit
            # check falls back to the broker's own raw position mark.
            raise Exception(
                f"Unable to get current price for {ticker}: latest trade unavailable"
            ) from e

    def _get_from_cache(
        self, ticker: str, timeframe: str, lookback_bars: int
    ) -> Optional[pd.DataFrame]:
        """
        Return fresh cached data from a fetch covering the requested lookback.

        Args:
            ticker: Stock ticker
            timeframe: Timeframe string
            lookback_bars: Number of bars requested

        Returns:
            Cached DataFrame if valid, None otherwise
        """
        cached = self.cache.get(ticker)
        if cached is None:
            return None

        # Check if timeframe matches
        if cached.get("timeframe") != timeframe:
            logger.debug(
                f"Cache miss for {ticker}: timeframe mismatch "
                f"({cached.get('timeframe')} != {timeframe})"
            )
            return None

        # A successful fetch can return fewer bars than requested. Reuse it
        # until the TTL expires unless the caller asks for a larger fetch.
        if lookback_bars > cached.get("lookback_bars", len(cached["bars"])):
            logger.debug(f"Cache miss for {ticker}: larger lookback requested")
            return None

        ttl = (
            self._weekly_cache_ttl_seconds
            if timeframe == "1Week"
            else self.cache_ttl_seconds
        )
        age_seconds = (datetime.now(ET) - cached["timestamp"]).total_seconds()
        if age_seconds < ttl and (
            missing_newest_bar(cached["bars"], timeframe, datetime.now(ET)) is not None
        ):
            logger.debug(f"Cache miss for {ticker}: a newer bar has completed")
            return None
        if age_seconds < ttl:
            logger.debug(f"Using cached data for {ticker} (age: {age_seconds:.0f}s)")
            return cached["bars"]
        else:
            logger.debug(f"Cache expired for {ticker} (age: {age_seconds:.0f}s)")
            return None

    def _validate_data_quality(self, df: pd.DataFrame, ticker: str, timeframe: str):
        """
        Check data quality and raise errors/warnings as needed.

        DATA FRESHNESS THRESHOLDS BY TIMEFRAME:
        - 15Min strategies: data older than 5 minutes = STALE
        - 1Hour strategies: data older than 15 minutes = STALE
        - 1Day strategies: data older than 1440 minutes (1 day) = STALE

        MINIMUM BARS:
        - At least 20 bars required (indicator warmup)
        - Warn if fewer than 200 bars (recommended)

        Args:
            df: DataFrame to validate
            ticker: Stock ticker
            timeframe: Timeframe string

        Raises:
            DataStaleError: If data is too old for the timeframe
            ValueError: If data is empty or insufficient bars
        """
        if df.empty:
            raise ValueError(f"Empty DataFrame for {ticker}")

        # Check data freshness
        last_bar_time = df.index[-1]
        if not isinstance(last_bar_time, pd.Timestamp):
            last_bar_time = pd.Timestamp(last_bar_time)

        # Make timezone-aware if needed
        if last_bar_time.tz is None:
            last_bar_time = last_bar_time.tz_localize("US/Eastern")

        now = datetime.now(ET)
        age_minutes = (now - last_bar_time).total_seconds() / 60

        # Check staleness thresholds. Intraday bars are labelled at interval
        # START and only completed bars reach here, so measure from the bar's
        # END: one full interval may legitimately have elapsed since (the
        # current one is still forming), plus a feed-delay grace. Only trading time
        # counts: at the open, the last bar of the session before is current.
        if timeframe in ("15Min", "1Hour"):
            step = 15 if timeframe == "15Min" else 60
            grace = 5 if timeframe == "15Min" else 15
            bar_end = last_bar_time + pd.Timedelta(minutes=step)
            since_end = _trading_minutes(bar_end, pd.Timestamp(now))
            if since_end > step + grace:
                raise DataStaleError(
                    f"{ticker} data is {since_end:.1f} trading minutes past its last "
                    f"completed bar (limit: {step + grace} min for {timeframe} timeframe). "
                    f"Last bar: {last_bar_time.strftime('%Y-%m-%d %H:%M:%S %Z')}. "
                    f"Market may be closed or data feed delayed."
                )
        elif timeframe == "1Week" and age_minutes > 8 * 1440:
            # Completed weeks only: the last bar is labelled with the Friday
            # of the last completed week, so up to ~7.4 days old at a Friday
            # 9:35 evaluation is normal.
            raise DataStaleError(
                f"{ticker} weekly data is {age_minutes / 1440:.1f} days old (limit: 8 days). "
                f"Last bar: {last_bar_time.strftime('%Y-%m-%d %H:%M:%S %Z')}."
            )
        elif timeframe == "1Day":
            # Completed sessions only: the newest bar should be the most
            # recent completed weekday session. Allow one extra missing
            # weekday for an exchange holiday (no holiday calendar here).
            import numpy as np

            today = now.date()
            session_closed = now.time() >= _MARKET_CLOSE_TIME
            expected_last = today if (session_closed and today.weekday() < 5) else None
            if expected_last is None:
                expected_last = pd.Timestamp(today) - pd.offsets.BDay(1)
                expected_last = expected_last.date()
            missing = int(np.busday_count(last_bar_time.date(), expected_last))
            if missing > 1:
                raise DataStaleError(
                    f"{ticker} daily data ends {last_bar_time.date()}, but the last "
                    f"completed session should be {expected_last} ({missing} weekday "
                    f"sessions missing)."
                )

        # Check minimum bars
        if len(df) < 20:
            raise ValueError(
                f"{ticker} has only {len(df)} bars (minimum 20 required for indicator warmup)"
            )

        if len(df) < 200:
            logger.warning(
                f"{ticker} has only {len(df)} bars (recommended: 200+). "
                f"Some indicators may not be fully warmed up."
            )

        # Check for NaN in price columns
        critical_cols = ["open", "high", "low", "close", "volume"]
        for col in critical_cols:
            if col not in df.columns:
                raise ValueError(f"{ticker} missing required column: {col}")

            nan_count = df[col].isna().sum()
            if nan_count > 0:
                logger.warning(
                    f"{ticker} has {nan_count} NaN values in '{col}' column. "
                    f"This may affect indicator calculations."
                )

        # Check for zero volume bars (suspicious)
        zero_volume_bars = (df["volume"] == 0).sum()
        if zero_volume_bars > 0:
            logger.warning(
                f"{ticker} has {zero_volume_bars} bars with zero volume. "
                f"This may indicate data quality issues or a thinly traded stock."
            )

    @staticmethod
    def _drop_incomplete_bars(
        df: pd.DataFrame, timeframe: str, now: datetime
    ) -> pd.DataFrame:
        """Drop bars whose session/interval has not finished at `now` (ET).

        Daily bars (Alpaca labels them at the session date's midnight ET):
        a bar dated today is complete only from 16:00 ET; anything dated
        after today is dropped. Intraday bars (labelled at interval start):
        complete once start + interval <= now. Regular-session close only -
        daily bars do not count as complete sooner on an early close.
        """
        if df.empty:
            return df
        if now.tzinfo is None:
            now = now.replace(tzinfo=ET)
        idx = df.index
        if timeframe in ("1Day", "1Week"):
            dates = idx.tz_convert(ET).date if idx.tz is not None else idx.date
            today = now.astimezone(ET).date()
            closed_today = now.astimezone(ET).time() >= _MARKET_CLOSE_TIME
            keep = [(d < today) or (d == today and closed_today) for d in dates]
        else:
            step = (
                pd.Timedelta(minutes=15)
                if timeframe == "15Min"
                else pd.Timedelta(hours=1)
            )
            now_ts = pd.Timestamp(now)
            keep = [(ts + step) <= now_ts for ts in idx]
        dropped = len(df) - sum(keep)
        if dropped:
            logger.info(
                f"Dropped {dropped} incomplete bar(s) (latest {idx[-1]}) - "
                f"signals use completed bars only"
            )
        return df[keep]

    def _map_timeframe(self, timeframe: str) -> TimeFrame:
        """
        Map strategy timeframe string to Alpaca TimeFrame.

        Args:
            timeframe: "1Day" | "1Hour" | "15Min"

        Returns:
            Alpaca TimeFrame object

        Raises:
            ValueError: If timeframe is not supported
        """
        if timeframe == "1Day":
            return TimeFrame.Day
        elif timeframe == "1Week":
            # 1Week fetches daily bars and resamples; this path is not used directly
            return TimeFrame.Day
        elif timeframe == "1Hour":
            return TimeFrame.Hour
        elif timeframe == "15Min":
            return TimeFrame(15, TimeFrameUnit.Minute)
        else:
            raise ValueError(
                f"Unsupported timeframe: {timeframe}. "
                f"Must be one of: 1Day, 1Hour, 15Min, 1Week"
            )

    def _resample_to_weekly(
        self, df: pd.DataFrame, as_of: Optional[pd.Timestamp] = None
    ) -> pd.DataFrame:
        """Resample a daily OHLCV DataFrame to weekly bars (week ending Friday).

        Uses standard OHLCV aggregation:
          open  = first bar of the week
          high  = max of the week
          low   = min of the week
          close = last bar of the week
          volume = sum of the week

        Excludes an incomplete trailing week (weekly scheduling policy):
        pandas' `resample("W-FRI")` labels each bucket by that week's Friday
        even when the underlying daily data only covers Mon-Wed so far -
        that bucket's "close" would be a still-forming price, not the
        week's true close. A weekly strategy must never evaluate against
        that partial bar.

        Completeness reference (2026-09-11 pass 4 - session-completion
        semantics on the Friday boundary itself): this function touches no
        wall clock directly - the caller (get_latest_bars) passes its own
        fetch time as `as_of`. Two independent checks can each mark the
        trailing week incomplete:

          1. Data-driven: the week's last session (its Friday, or the
             Thursday when the exchange is closed that Friday) is later than
             the last daily bar actually present in `df` (date-only
             comparison - if the data doesn't reach that session at all,
             there's nothing session-completion could rescue).
          2. as_of-driven: comparing `as_of` against the week's Friday
             calendar date is not sufficient by itself - a `df` that (per
             upstream API behavior) already contains a same-day, still-
             forming daily bar FOR that Friday would otherwise let a
             midnight-normalized "Friday <= Friday" comparison pass while
             the trading session that day hasn't closed yet. So: if
             `as_of`'s date is strictly before the Friday, incomplete; if
             strictly after, complete (the week has fully elapsed
             regardless of intraday clock time); if `as_of` falls ON the
             Friday itself, complete only once `as_of`'s time-of-day is at
             or after the market-close boundary (_MARKET_CLOSE_TIME) - the
             calendar date arriving is not the same as the session closing.

        The week is dropped if EITHER check calls it incomplete - so this
        never extends past the data's own last bar even if `as_of` is
        later (no future information beyond what's fetched), and never
        extends past `as_of` even if the data (unexpectedly) contains
        later bars (no future information beyond the evaluation time).
        When `as_of` is omitted, only the data-driven check applies (no
        clock to reference - matches the historical/backtest-fixture use
        case, where "session completion" isn't a meaningful concept
        without a wall-clock evaluation time). Early closes are not
        specially handled here: a documented limitation, not silently
        guessed at.
        """
        weekly = (
            df.resample("W-FRI")
            .agg(
                open=("open", "first"),
                high=("high", "max"),
                low=("low", "min"),
                close=("close", "last"),
                volume=("volume", "sum"),
            )
            .dropna(subset=["close"])
        )

        if len(weekly) > 0 and len(df) > 0:
            last_daily_date = df.index[-1].normalize()
            last_weekly_label = weekly.index[-1].normalize()

            # The week is over with its last session, a Thursday when the
            # exchange is closed on the Friday.
            last_session = last_weekly_label
            while is_nyse_holiday(last_session.date()):
                last_session -= pd.Timedelta(days=1)
            incomplete_per_data = last_session > last_daily_date

            incomplete_per_as_of = False
            if as_of is not None:
                as_of_ts = pd.Timestamp(as_of)
                if df.index.tz is not None:
                    if as_of_ts.tz is None:
                        as_of_ts = as_of_ts.tz_localize(df.index.tz)
                    else:
                        as_of_ts = as_of_ts.tz_convert(df.index.tz)
                elif as_of_ts.tz is not None:
                    # df is tz-naive but as_of is tz-aware - drop tz so the
                    # two remain comparable (normalize() on a bare
                    # Timestamp vs. a tz-aware one raises otherwise).
                    as_of_ts = as_of_ts.tz_localize(None)

                as_of_date = as_of_ts.normalize()
                if as_of_date < last_weekly_label:
                    incomplete_per_as_of = True
                elif as_of_date == last_weekly_label:
                    # as_of falls on the Friday itself - the calendar date
                    # arriving is not the same as the session closing.
                    incomplete_per_as_of = as_of_ts.time() < _MARKET_CLOSE_TIME
                # else as_of_date > last_weekly_label: the week has fully
                # elapsed regardless of intraday clock time - complete.

            if incomplete_per_data or incomplete_per_as_of:
                logger.debug(
                    f"Dropping incomplete trailing week (label "
                    f"{last_weekly_label.date()}, last daily bar "
                    f"{last_daily_date.date()}, as_of "
                    f"{as_of if as_of is not None else 'n/a'}) - week hasn't "
                    f"closed yet as of the evaluation time."
                )
                weekly = weekly.iloc[:-1]

        logger.debug(f"Resampled {len(df)} daily bars → {len(weekly)} weekly bars")
        return weekly

    @staticmethod
    def _classify_fetch_retry_error(e: Exception) -> RetryOutcome:
        """Classify an exception raised while fetching market data.

        Loop mechanics live in the shared `retry_with_backoff()` helper;
        this only decides retryability and, for 429s, the Retry-After delay.
        """
        if isinstance(e, AlpacaAPIError):
            if e.status_code == 429:
                retry_after = 5  # Default
                if hasattr(e, "response") and e.response is not None:
                    retry_after = int(e.response.headers.get("Retry-After", 5))
                return RetryOutcome(
                    RetryDecision.RETRY,
                    delay_override=retry_after,
                    log_message=f"Alpaca rate limited (429). Retrying after {retry_after}s...",
                )

            if e.status_code >= 500:
                return RetryOutcome(
                    RetryDecision.RETRY,
                    log_message=f"Alpaca server error ({e.status_code}). Retrying...",
                )

            # Other 4xx errors are not retryable
            logger.error(f"Alpaca API error ({e.status_code}): {e}. Not retryable.")
            return RetryOutcome(RetryDecision.FATAL)

        return RetryOutcome(
            RetryDecision.RETRY, log_message=f"Data fetch failed: {e}. Retrying..."
        )

    def _fetch_with_retry(
        self, fetch_func: Callable[[], Any], max_retries: int = 3
    ) -> Any:
        """
        Execute a fetch function with retry logic for rate limits and server errors.

        Alpaca rate limits: 200 req/min for data endpoints.

        Args:
            fetch_func: Function to call (should return data)
            max_retries: Maximum number of retry attempts

        Returns:
            Result from fetch_func

        Raises:
            AlpacaAPIError: If non-retryable error (4xx other than 429)
            Exception: If all retries exhausted
        """
        return retry_with_backoff(
            fetch_func,
            classify=self._classify_fetch_retry_error,
            max_retries=max_retries,
            base_delay=2.0,
            multiplier=2.0,
        )

    def clear_cache(self, ticker: Optional[str] = None):
        """
        Clear cache for a specific ticker or all tickers.

        Args:
            ticker: Ticker to clear (None = clear all)
        """
        if ticker:
            if ticker in self.cache:
                del self.cache[ticker]
                logger.debug(f"Cleared cache for {ticker}")
        else:
            self.cache.clear()
            logger.debug("Cleared all cache")
