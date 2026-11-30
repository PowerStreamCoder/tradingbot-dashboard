"""
Market hours utilities — single source of truth for trading session checks.

Used by both base.py (TradingBot) and execution_manager.py (ExecutionManager).

VENDORED COPY (dashboard #98): copied from
tradingbot-bots/trading/market_hours.py so the dashboard's order endpoints
(/api/create-position, /api/close-position) refuse commands using the SAME
session rules the bots' handlers use to refuse them (region- and
extended-hours-aware, early-close sessions included). This copy was refreshed
on 2026-11-30 to pick up the shared US_EARLY_CLOSE_SESSIONS_ET table.

Do not change the logic here in isolation: change it in the bots repo first,
then re-vendor this copy. tests/test_market_hours.py pins the expected
behaviour so a divergent copy is caught in CI.
"""

import logging
from datetime import date, datetime, time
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


# Fixed US holidays as (month, day)
_US_HOLIDAYS_FIXED = {
    (1, 1),   # New Year's Day
    (1, 2),   # New Year's Day observed (when Jan 1 is Sunday)
    (7, 3),   # Independence Day observed (when Jul 4 is Saturday)
    (7, 4),   # Independence Day
    (7, 5),   # Independence Day observed (when Jul 4 is Sunday)
    (12, 24), # Christmas Eve observed (when Dec 25 is Saturday)
    (12, 25), # Christmas Day
    (12, 26), # Christmas Day observed (when Dec 25 is Sunday)
}

# Fixed EU holidays as (month, day)
_EU_HOLIDAYS_FIXED = {
    (1, 1),   # New Year's Day
    (5, 1),   # Labour Day
    (12, 25), # Christmas Day
    (12, 26), # Boxing Day / St. Stephen's Day
}


def is_us_holiday(ts: datetime) -> bool:
    """Return True if ts falls on a US stock market holiday."""
    md = (ts.month, ts.day)
    if md in _US_HOLIDAYS_FIXED:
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


def is_market_hours(ts: datetime, market_region: str = "US",
                    allow_extended_hours: bool = False) -> bool:
    """
    Return True if ts falls within trading hours for the given region.
    Excludes weekends, holidays, and respects US 13:00 ET early closes.
    """
    if ts.weekday() >= 5:
        return False

    if market_region == "EU":
        ts_local = ts.astimezone(CET) if ts.tzinfo else ts.replace(tzinfo=CET)
        if is_eu_holiday(ts_local):
            return False
        open_ = time(8, 0) if allow_extended_hours else time(9, 0)
        close = time(18, 30) if allow_extended_hours else time(17, 30)
    else:
        ts_local = ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)
        if is_us_holiday(ts_local):
            return False
        early_close = is_us_early_close(ts_local)
        open_ = time(4, 0) if allow_extended_hours else time(9, 30)
        if early_close:
            close = time(17, 0) if allow_extended_hours else time(13, 0)
        else:
            close = time(20, 0) if allow_extended_hours else time(16, 0)

    return open_ <= ts_local.time() <= close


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
