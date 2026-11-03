"""
market_session.py -- is the newest daily bar still forming?

A daily bar dated "today" that the provider returns while the exchange is open is NOT a settled close: using it as a training
target, an evaluation actual or "the last close" mixes an intraday price into a daily series (look-ahead in spirit, and wrong
in fact). The newest bar is therefore dropped when it is dated today in the exchange's time zone and the session has not
ended. Rules:
  * local exchange date/time via the instrument's IANA zone;
  * a bar dated today is kept only if the exchange has closed (close time + a buffer for closing auctions / data lag), the
    day is a weekend, or the caller KNOWS the session is closed/post;
  * unknown exchange -> 16:00 local (US-style).  Exchange holidays are not modelled: on a holiday no "today" bar exists, so
    nothing is dropped, which is correct.
The table values are regular-session closes in local time PLUS a ~15 minute buffer; they are approximations (early closes,
half-days and special sessions are not modelled).
"""
from datetime import datetime, timezone
from typing import Optional

CLOSE_HOUR_LOCAL = {      # hour as decimal, regular close + buffer
    "NSE": 15.75, "BSE": 15.75,                  # 15:30
    "US/UNSPECIFIED": 16.25,                     # 16:00 (NYSE/Nasdaq)
    "LSE": 16.75,                                # 16:30
    "XETRA": 17.75, "EURONEXT-PA": 17.75,        # 17:30
    "TSE": 15.75,                                # 15:30 (since Nov 2024)
    "HKEX": 16.25,                               # 16:00 + closing auction
    "TSX": 16.25, "ASX": 16.25, "SGX": 17.25,    # 16:00 / 16:00 + auction / 17:00
}
DEFAULT_CLOSE_HOUR = 16.25


def get_close_hour(local_dt: datetime, exchange: str) -> float:
    """Returns local close hour (including closing buffer) taking into account scheduled early closes."""
    m, d, wd = local_dt.month, local_dt.day, local_dt.weekday()
    # US scheduled early closes (NYSE/NASDAQ/US): 13:00 local + 0.25 buffer = 13.25
    if exchange in ("US/UNSPECIFIED", "NYSE", "NASDAQ"):
        # Dec 24 closes early at 13:00 only on trading days (Mon-Thu, wd < 4).
        # When Dec 25 is Saturday, Friday Dec 24 is the observed holiday (full-day closure, not an early close).
        if m == 12 and d == 24 and wd < 4:
            return 13.25
        # Black Friday: always the Friday immediately following Thanksgiving (4th Thursday in November)
        if m == 11 and wd == 4 and 23 <= d <= 29:
            return 13.25
        # July 3 closes early only when July 4 is Tue-Fri (meaning July 3 is Mon-Thu, wd < 4).
        # When July 4 is Saturday, Friday July 3 is Independence Day (Observed) - full day closure.
        # When July 4 is Sun or Mon, the preceding Friday is a regular full trading day.
        if m == 7 and d == 3 and wd < 4:
            return 13.25
    # LSE scheduled early closes: 12:30 local + 0.25 buffer = 12.75 (Christmas Eve and New Year's Eve on weekdays)
    if exchange == "LSE" and m == 12 and (d == 24 or d == 31) and wd < 5:
        return 12.75
    return CLOSE_HOUR_LOCAL.get(exchange, DEFAULT_CLOSE_HOUR)


def session_is_over(local_dt: datetime, exchange: str) -> bool:
    return local_dt.hour + local_dt.minute / 60 >= get_close_hour(local_dt, exchange)


def get_exchange_session(inst, local_dt: Optional[datetime] = None, now_utc: Optional[datetime] = None) -> str:
    """Computes authoritative market session ('regular', 'pre', 'post', 'closed') for an instrument
    based on its exchange calendar, weekdays, and scheduled early closes."""
    from zoneinfo import ZoneInfo
    now_utc = now_utc or datetime.now(timezone.utc)
    tz_name = getattr(inst, "timezone", None) or "America/New_York"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("America/New_York")
    local = local_dt or now_utc.astimezone(tz)
    wd = local.weekday()
    if wd >= 5:  # Saturday or Sunday
        return "closed"

    exchange = getattr(inst, "exchange", "US/UNSPECIFIED")
    hr = local.hour + local.minute / 60.0
    close_hr = get_close_hour(local, exchange)

    if exchange in ("NSE", "BSE"):
        if hr < 9.0:
            return "closed"
        if hr < 9.25:
            return "pre"
        if hr < 15.5:
            return "regular"
        if hr < 16.0:
            return "post"
        return "closed"
    elif exchange in ("US/UNSPECIFIED", "NYSE", "NASDAQ"):
        reg_close = 13.0 if close_hr < 14.0 else 16.0
        if hr < 4.0:
            return "closed"
        if hr < 9.5:
            return "pre"
        if hr < reg_close:
            return "regular"
        if hr < 20.0:
            return "post"
        return "closed"
    elif exchange == "LSE":
        reg_close = 12.5 if close_hr < 13.0 else 16.5
        if hr < 7.0:
            return "closed"
        if hr < 8.0:
            return "pre"
        if hr < reg_close:
            return "regular"
        if hr < 17.25:
            return "post"
        return "closed"
    else:
        reg_close = close_hr - 0.25
        if hr < 8.0:
            return "closed"
        if hr < 9.0:
            return "pre"
        if hr < reg_close:
            return "regular"
        if hr < reg_close + 1.0:
            return "post"
        return "closed"


def _idx_date_str(d, tz) -> str:
    if hasattr(d, "tzinfo") and d.tzinfo is not None:
        return d.astimezone(tz).date().isoformat()
    return str(d)[:10]


def drop_partial_bar(df, inst, session: Optional[str], now: Optional[datetime] = None):
    """Returns (df_without_forming_bar, dropped_date_or_None). `inst` needs .timezone and .exchange."""
    from zoneinfo import ZoneInfo
    import numpy as np
    if df is None or len(df) == 0:
        return df, None
    now = now or datetime.now(timezone.utc)
    tz_name = getattr(inst, "timezone", None) or "America/New_York"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("America/New_York")
    local = now.astimezone(tz)
    if not df.index.is_monotonic_increasing:
        df = df.sort_index()
    last = df.index[-1]
    last_date_str = _idx_date_str(last, tz)

    if last_date_str != local.date().isoformat():
        return df, None                       # newest bar is from an earlier day: settled
    if session in ("closed", "post"):
        return df, None
    if session in ("regular", "open"):
        mask = np.array([_idx_date_str(d, tz) == last_date_str for d in df.index])
        return df.iloc[~mask], last_date_str
    if local.weekday() >= 5:
        return df, None
    if session is None and session_is_over(local, getattr(inst, "exchange", "US/UNSPECIFIED")):
        return df, None
    mask = np.array([_idx_date_str(d, tz) == last_date_str for d in df.index])
    return df.iloc[~mask], last_date_str
