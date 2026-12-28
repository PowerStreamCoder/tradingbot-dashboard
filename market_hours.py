# GENERATED FILE — DO NOT EDIT BY HAND.
# Canonical source (only source of truth): tradingbot-bots/trading/market_hours.py
# Source-SHA256: f7863e2287408c4aa2fb7c57b12f9a762f9b73325afd6cb48e57f3e724207b75
# Regenerate: python3 tradingbot-tools/scripts/sync_market_hours.py
"""
Market hours utilities — GENERATED vendored copy for the dashboard order gate (Cloud Run).

Generated verbatim (minus the canonical module docstring) from
``tradingbot-bots/trading/market_hours.py`` by
``tradingbot-tools/scripts/sync_market_hours.py``. Change the canonical file
and re-run the sync script; hand edits here will be overwritten and will fail
the sync --check / hash parity tests.
"""

import logging
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
CET = ZoneInfo("Europe/Paris")

# US equity sessions that close early at 13:00 ET (single source of truth).
US_EARLY_CLOSE_SESSIONS_ET: frozenset = frozenset({
    date(2026, 11, 27),  # Day after Thanksgiving
    date(2026, 12, 24),  # Christmas Eve
    date(2027, 11, 26),  # Day after Thanksgiving
    date(2027, 12, 24),  # Christmas Eve
})

# Maintenance watchdog: warn this far ahead of the last versioned session so
# the annual refresh is not discovered by an alert storm on the day itself.
EARLY_CLOSE_TABLE_WARNING_DAYS = 90


def early_close_table_expiry(now: Optional[date] = None) -> Tuple[date, int]:
    """Return ``(last covered session, days remaining)`` for the shared table.

    ``now`` is injectable so the 90-day boundary is testable without waiting
    for a real calendar rollover. Defaults to today in ET (the table's timezone).
    """
    last_session = max(US_EARLY_CLOSE_SESSIONS_ET)
    today = now or datetime.now(ET).date()
    return last_session, (last_session - today).days


def check_early_close_table_expiry(
    now: Optional[date] = None,
    warning_days: int = EARLY_CLOSE_TABLE_WARNING_DAYS,
) -> Optional[str]:
    """Return a refresh warning once the table is inside its expiry window.

    Pure function: no logging and no I/O, so the ops watchdog can call it as a
    tiny CLI while the strategy code can call it without side effects.
    """
    last_session, days_remaining = early_close_table_expiry(now)
    if days_remaining > warning_days:
        return None
    if days_remaining >= 0:
        return (
            f"[SENTINEL] US_EARLY_CLOSE_SESSIONS_ET expires in {days_remaining}d "
            f"(last session {last_session.isoformat()}); refresh the table before "
            f"the next market-hours check."
        )
    return (
        f"[SENTINEL] US_EARLY_CLOSE_SESSIONS_ET expired {abs(days_remaining)}d ago "
        f"(last session {last_session.isoformat()}); refresh the table immediately."
    )


def warn_if_early_close_table_expiring(now: Optional[date] = None) -> bool:
    """Log the maintenance warning once; return whether one was emitted."""
    warning = check_early_close_table_expiry(now)
    if warning:
        logger.warning(warning)
        return True
    return False


# Fixed US holidays as (month, day) — actual calendar dates only.
# Weekend observed shifts are gated by weekday in is_us_holiday() so normal
# weekdays (e.g. Thursday 2026-12-24, an early-close session) are never
# mistaken for full holiday closures.
_US_HOLIDAYS_FIXED = {
    (1, 1),   # New Year's Day
    (7, 4),   # Independence Day
    (12, 25), # Christmas Day
}

# Fixed EU holidays as (month, day)
_EU_HOLIDAYS_FIXED = {
    (1, 1),   # New Year's Day
    (5, 1),   # Labour Day
    (12, 25), # Christmas Day
    (12, 26), # Boxing Day / St. Stephen's Day
}


def _easter_sunday(year: int) -> date:
    """Easter Sunday for ``year`` (Anonymous Gregorian computus)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    L = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * L) // 451
    month = (h + L - 7 * m + 114) // 31
    day = ((h + L - 7 * m + 114) % 31) + 1
    return date(year, month, day)


@lru_cache(maxsize=None)
def _good_friday(year: int) -> date:
    """Good Friday for ``year``: the Friday before Easter Sunday."""
    return _easter_sunday(year) - timedelta(days=2)


def is_us_holiday(ts: datetime) -> bool:
    """Return True if ts falls on a US stock market holiday."""
    md = (ts.month, ts.day)
    if md in _US_HOLIDAYS_FIXED:
        return True
    # Observed weekend shifts for fixed US holidays:
    # - New Year's Day (Jan 1): Mon Jan 2 when Jan 1 is Sunday.
    #   (NYSE does not observe Jan 1 on Fri Dec 31 when Jan 1 is Saturday.)
    if md == (1, 2) and ts.weekday() == 0:
        return True
    # - Independence Day (Jul 4): Fri Jul 3 if Saturday, Mon Jul 5 if Sunday.
    if md == (7, 3) and ts.weekday() == 4:
        return True
    if md == (7, 5) and ts.weekday() == 0:
        return True
    # - Christmas Day (Dec 25): Fri Dec 24 if Saturday, Mon Dec 26 if Sunday.
    if md == (12, 24) and ts.weekday() == 4:
        return True
    if md == (12, 26) and ts.weekday() == 0:
        return True
    # Good Friday: Friday before Easter Sunday (full NYSE/NASDAQ closure).
    gf = _good_friday(ts.year)
    if md == (gf.month, gf.day):
        return True
    # MLK Day: 3rd Monday of January
    if ts.month == 1 and ts.weekday() == 0 and 15 <= ts.day <= 21:
        return True
    # Presidents Day: 3rd Monday of February
    if ts.month == 2 and ts.weekday() == 0 and 15 <= ts.day <= 21:
        return True
    # Memorial Day: Last Monday of May
    if ts.month == 5 and ts.weekday() == 0 and ts.day >= 25:
        return True
    # Juneteenth: June 19 (observed June 18 if Friday, June 20 if Monday)
    if ts.month == 6 and ts.day in (18, 19, 20):
        if ts.day == 19 or (ts.day == 18 and ts.weekday() == 4) or (ts.day == 20 and ts.weekday() == 0):
            return True
    # Labor Day: 1st Monday of September
    if ts.month == 9 and ts.weekday() == 0 and ts.day <= 7:
        return True
    # Thanksgiving: 4th Thursday of November
    if ts.month == 11 and ts.weekday() == 3 and 22 <= ts.day <= 28:
        return True
    return False


def is_us_early_close(ts: datetime) -> bool:
    """Return True if ts falls on a US equity 13:00 ET early-close session."""
    ts_et = ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)
    if ts_et.weekday() >= 5 or is_us_holiday(ts_et):
        return False
    if ts_et.date() in US_EARLY_CLOSE_SESSIONS_ET:
        return True
    # Day after Thanksgiving: Friday immediately following 4th Thursday of November
    if ts_et.month == 11 and ts_et.weekday() == 4 and 23 <= ts_et.day <= 29:
        return True
    return False


def is_eu_holiday(ts: datetime) -> bool:
    """Return True if ts falls on an EU stock market holiday."""
    return (ts.month, ts.day) in _EU_HOLIDAYS_FIXED


def _session_bounds(
    ts: datetime,
    market_region: str = "US",
    allow_extended_hours: bool = False,
) -> Optional[Tuple[datetime, datetime, datetime]]:
    """Return ``(ts_local, session_open_dt, session_close_dt)`` or ``None`` if closed all day."""
    if market_region == "EU":
        tz = CET
        ts_local = ts.astimezone(tz) if ts.tzinfo else ts.replace(tzinfo=tz)
        if ts_local.weekday() >= 5 or is_eu_holiday(ts_local):
            return None
        open_t = time(8, 0) if allow_extended_hours else time(9, 0)
        close_t = time(18, 30) if allow_extended_hours else time(17, 30)
    else:
        tz = ET
        ts_local = ts.astimezone(tz) if ts.tzinfo else ts.replace(tzinfo=tz)
        if ts_local.weekday() >= 5 or is_us_holiday(ts_local):
            return None
        early_close = is_us_early_close(ts_local)
        open_t = time(4, 0) if allow_extended_hours else time(9, 30)
        if early_close:
            close_t = time(17, 0) if allow_extended_hours else time(13, 0)
        else:
            close_t = time(20, 0) if allow_extended_hours else time(16, 0)

    day = ts_local.date()
    return (
        ts_local,
        datetime.combine(day, open_t, tzinfo=tz),
        datetime.combine(day, close_t, tzinfo=tz),
    )


def get_session_close(ts: datetime, market_region: str = "US",
                      allow_extended_hours: bool = False) -> Optional[datetime]:
    """Return the official session close for ``ts`` in the session timezone.

    ``None`` means the market is closed all day (weekend/holiday). The close is
    16:00 ET on a normal US session and 13:00 ET on a versioned early close, so
    pre-close risk rules can derive their cutoff from one source of truth.
    """
    bounds = _session_bounds(ts, market_region=market_region,
                             allow_extended_hours=allow_extended_hours)
    if bounds is None:
        return None
    return bounds[2]


def is_market_hours(ts: datetime, market_region: str = "US",
                    allow_extended_hours: bool = False) -> bool:
    """
    Return True if ts falls within trading hours for the given region.
    Excludes weekends, holidays, and respects US 13:00 ET early closes.
    """
    bounds = _session_bounds(ts, market_region=market_region, allow_extended_hours=allow_extended_hours)
    if bounds is None:
        return False
    ts_local, open_dt, close_dt = bounds
    return open_dt <= ts_local <= close_dt


def calculate_trading_seconds(
    start_dt: datetime,
    end_dt: datetime,
    market_region: str = "US",
    allow_extended_hours: bool = False,
) -> float:
    """Return elapsed seconds inside active market sessions between ``start_dt`` and ``end_dt``.

    Excludes weekends, holidays, overnight closures, and respects early-close sessions
    so time-decay checks count actual trading time rather than calendar wall-clock time.
    """
    tz = CET if market_region == "EU" else ET
    start_local = start_dt.astimezone(tz) if start_dt.tzinfo else start_dt.replace(tzinfo=tz)
    end_local = end_dt.astimezone(tz) if end_dt.tzinfo else end_dt.replace(tzinfo=tz)
    if end_local <= start_local:
        return 0.0

    total = 0.0
    cur_date = start_local.date()
    end_date = end_local.date()
    while cur_date <= end_date:
        probe = datetime.combine(cur_date, time(12, 0), tzinfo=tz)
        bounds = _session_bounds(
            probe,
            market_region=market_region,
            allow_extended_hours=allow_extended_hours,
        )
        if bounds is not None:
            _, open_dt, close_dt = bounds
            seg_start = max(start_local, open_dt)
            seg_end = min(end_local, close_dt)
            if seg_end > seg_start:
                total += (seg_end - seg_start).total_seconds()
        cur_date += timedelta(days=1)
    return total


def is_rth(ts: datetime) -> bool:
    """
    Return True if ts is within strict US Regular Trading Hours (9:30–16:00 ET,
    or 9:30–13:00 ET on US early-close sessions), excluding weekends and US holidays.

    Used to gate features like IBKR Adaptive algo that are only allowed during RTH
    regardless of extended-hours settings.
    """
    if ts.weekday() >= 5:
        return False
    ts_et = ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)
    if is_us_holiday(ts_et):
        return False
    close = time(13, 0) if is_us_early_close(ts_et) else time(16, 0)
    return time(9, 30) <= ts_et.time() <= close


class MarketHoursCalculator:
    """Buffered operating-window calculator for ops tooling (timer schedules).

    Consolidated here from the former ``scripts/market_hours.py`` copy
    (tools#197): session bounds and holidays come from the canonical
    functions above — no ``pandas_market_calendars`` dependency. The
    operating window is the session widened by 20% of its duration in total
    (10% each side; 08:51–16:39 ET on a normal US session).
    """

    BUFFER_PERCENT = 0.20

    def is_weekend(self, dt: datetime) -> bool:
        return dt.weekday() >= 5

    def is_holiday(self, dt: datetime) -> bool:
        ts_et = dt.astimezone(ET) if dt.tzinfo else dt.replace(tzinfo=ET)
        return is_us_holiday(ts_et)

    def is_trading_day(self, dt: datetime) -> bool:
        return not self.is_weekend(dt) and not self.is_holiday(dt)

    def _operating_bounds(self, dt: datetime):
        """Return ``(operating_start, operating_end)`` datetimes or ``None``."""
        bounds = _session_bounds(dt)
        if bounds is None:
            return None
        _, open_dt, close_dt = bounds
        buffer = (close_dt - open_dt) * (self.BUFFER_PERCENT / 2)
        return open_dt - buffer, close_dt + buffer

    def is_market_open(self, dt: Optional[datetime] = None) -> bool:
        if dt is None:
            dt = datetime.now(ET)
        bounds = self._operating_bounds(dt)
        if bounds is None:
            return False
        start, end = bounds
        ts_et = dt.astimezone(ET) if dt.tzinfo else dt.replace(tzinfo=ET)
        return start <= ts_et <= end

    def next_market_open(self, from_dt: Optional[datetime] = None) -> datetime:
        """Next buffered operating-session start strictly after ``from_dt``."""
        current = from_dt or datetime.now(ET)
        if not current.tzinfo:
            current = current.replace(tzinfo=ET)
        for offset in range(11):
            day = current + timedelta(days=offset)
            bounds = self._operating_bounds(day)
            if bounds is not None and bounds[0] > current:
                return bounds[0]
        raise RuntimeError("Could not find next market open within 10 days")

    def next_market_close(self, from_dt: Optional[datetime] = None) -> datetime:
        """Next buffered operating-session end strictly after ``from_dt``."""
        current = from_dt or datetime.now(ET)
        if not current.tzinfo:
            current = current.replace(tzinfo=ET)
        for offset in range(11):
            day = current + timedelta(days=offset)
            bounds = self._operating_bounds(day)
            if bounds is not None and bounds[1] > current:
                return bounds[1]
        raise RuntimeError("Could not find next market close within 10 days")

    def get_info(self) -> dict:
        """Current status snapshot for CLI display."""
        now = datetime.now(ET)
        is_open = self.is_market_open(now)
        bounds = self._operating_bounds(now) or self._operating_bounds(self.next_market_open(now))
        start, end = bounds
        buffer_minutes = int((end - start).total_seconds() / 60 * self.BUFFER_PERCENT / (1 + self.BUFFER_PERCENT) / 2)
        info = {
            "current_time": now.isoformat(),
            "is_trading_day": self.is_trading_day(now),
            "is_weekend": self.is_weekend(now),
            "is_holiday": self.is_holiday(now),
            "is_market_open": is_open,
            "operating_hours": {
                "start": start.strftime("%H:%M"),
                "end": end.strftime("%H:%M"),
                "buffer_minutes": buffer_minutes,
                "buffer_percent": f"{self.BUFFER_PERCENT * 100}%",
            },
        }
        if is_open:
            info["next_close"] = self.next_market_close(now).isoformat()
        else:
            info["next_open"] = self.next_market_open(now).isoformat()
        return info


def main() -> int:
    """Ops entrypoint: `python -m trading.market_hours`.

    Always exits 0 — this is a reporter for the VM watchdog, not a unit whose
    failure means anything. The watchdog reads stdout for a non-empty warning.
    """
    warning = check_early_close_table_expiry()
    if warning:
        print(warning)
    else:
        last_session, days_remaining = early_close_table_expiry()
        print(f"OK: US_EARLY_CLOSE_SESSIONS_ET covers through {last_session} "
              f"({days_remaining}d remaining)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
