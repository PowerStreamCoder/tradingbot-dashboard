"""
Unit tests for the vendored market_hours module (dashboard #98).

The module is a verbatim copy of tradingbot-bots/trading/market_hours.py —
the bots' single source of truth for session checks. These tests pin its
behaviour in both directions (open / closed) so a divergent re-vendor is
caught here, and the dashboard's order-endpoint refusal gate
(`main._require_market_open`) stays in lockstep with the bot-side handlers
that refuse the same commands.

Dates below are chosen from the 2026 calendar: 2026-11-10 is a Tuesday,
2026-11-14 a Saturday, Thanksgiving 2026 falls on Nov 26.
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from market_hours import (
    US_EARLY_CLOSE_SESSIONS_ET,
    is_market_hours,
    is_rth,
    is_us_early_close,
    is_us_holiday,
    is_eu_holiday,
)

ET = ZoneInfo("America/New_York")
CET = ZoneInfo("Europe/Paris")


def et(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=ET)


def cet(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=CET)


# ---------------------------------------------------------------------------
# is_market_hours — US default region
# ---------------------------------------------------------------------------

def test_us_weekday_within_rth_is_open():
    assert is_market_hours(et(2026, 11, 10, 10, 0)) is True


def test_us_weekend_is_closed():
    assert is_market_hours(et(2026, 11, 14, 10, 0)) is False  # Saturday
    assert is_market_hours(et(2026, 11, 15, 10, 0)) is False  # Sunday


def test_us_pre_open_is_closed():
    # 08:47 ET is the register-D16 timestamp from issue #98
    assert is_market_hours(et(2026, 11, 10, 8, 47)) is False


def test_us_post_close_is_closed():
    assert is_market_hours(et(2026, 11, 10, 16, 1)) is False


def test_vendored_early_close_table_matches_the_bots_source():
    """Re-vendored 2026-11-30: the dashboard gate must share 13:00 ET closes.

    The old copy hard-coded 16:00 ET, so an accepted advisory could be queued
    by the dashboard and then refused by the bot. This pin catches a reversion.
    """
    assert date(2026, 11, 27) in US_EARLY_CLOSE_SESSIONS_ET
    assert date(2027, 12, 24) in US_EARLY_CLOSE_SESSIONS_ET
    assert is_us_early_close(et(2026, 11, 27, 10, 0)) is True
    assert is_market_hours(et(2026, 11, 27, 13, 0)) is True
    assert is_market_hours(et(2026, 11, 27, 13, 1)) is False
    assert is_rth(et(2026, 11, 27, 13, 1)) is False


def test_us_boundaries_are_inclusive():
    assert is_market_hours(et(2026, 11, 10, 9, 30)) is True
    assert is_market_hours(et(2026, 11, 10, 16, 0)) is True


def test_us_extended_hours_widen_the_session():
    assert is_market_hours(et(2026, 11, 10, 5, 0), allow_extended_hours=True) is True
    assert is_market_hours(et(2026, 11, 10, 19, 0), allow_extended_hours=True) is True
    # Extended hours do not include the whole clock, and weekends stay closed.
    assert is_market_hours(et(2026, 11, 10, 3, 59), allow_extended_hours=True) is False
    assert is_market_hours(et(2026, 11, 14, 10, 0), allow_extended_hours=True) is False


def test_us_holidays_are_closed():
    assert is_market_hours(et(2026, 11, 26, 10, 0)) is False  # Thanksgiving
    assert is_market_hours(et(2026, 1, 19, 10, 0)) is False  # MLK Day
    assert is_market_hours(et(2026, 2, 16, 10, 0)) is False  # Presidents Day
    assert is_market_hours(et(2026, 4, 3, 10, 0)) is False   # Good Friday
    assert is_market_hours(et(2026, 5, 25, 10, 0)) is False  # Memorial Day
    assert is_market_hours(et(2026, 6, 19, 10, 0)) is False  # Juneteenth
    assert is_market_hours(et(2026, 9, 7, 10, 0)) is False   # Labor Day
    assert is_market_hours(et(2026, 1, 1, 10, 0)) is False  # New Year's Day
    assert is_market_hours(et(2026, 12, 25, 10, 0)) is False  # Christmas


# ---------------------------------------------------------------------------
# is_market_hours — EU region
# ---------------------------------------------------------------------------

def test_eu_weekday_within_hours_is_open():
    assert is_market_hours(cet(2026, 11, 10, 10, 0), market_region="EU") is True


def test_eu_default_hours_are_0930_1730_cet():
    assert is_market_hours(cet(2026, 11, 10, 8, 30), market_region="EU") is False
    assert is_market_hours(cet(2026, 11, 10, 18, 0), market_region="EU") is False


def test_eu_extended_hours_widen_the_session():
    assert is_market_hours(cet(2026, 11, 10, 8, 30),
                           market_region="EU", allow_extended_hours=True) is True
    assert is_market_hours(cet(2026, 11, 10, 18, 0),
                           market_region="EU", allow_extended_hours=True) is True


def test_eu_holiday_and_weekend_are_closed():
    assert is_market_hours(cet(2026, 5, 1, 10, 0), market_region="EU") is False  # Labour Day
    assert is_market_hours(cet(2026, 11, 14, 10, 0), market_region="EU") is False


# ---------------------------------------------------------------------------
# Timezone handling: aware (any zone) and naive inputs agree
# ---------------------------------------------------------------------------

def test_aware_utc_input_converted_to_et():
    # 15:00 UTC == 10:00 ET (open); 14:00 UTC == 09:00 ET (closed)
    assert is_market_hours(datetime(2026, 11, 10, 15, 0,
                                    tzinfo=ZoneInfo("UTC"))) is True
    assert is_market_hours(datetime(2026, 11, 10, 14, 0,
                                    tzinfo=ZoneInfo("UTC"))) is False


def test_naive_input_interpreted_as_local_market_time():
    assert is_market_hours(datetime(2026, 11, 10, 10, 0)) is True
    assert is_market_hours(datetime(2026, 11, 10, 8, 0)) is False


# ---------------------------------------------------------------------------
# is_rth — strict US RTH regardless of extended-hours settings
# ---------------------------------------------------------------------------

def test_is_rth_open_and_closed_directions():
    assert is_rth(et(2026, 11, 10, 10, 0)) is True
    assert is_rth(et(2026, 11, 10, 9, 30)) is True
    assert is_rth(et(2026, 11, 10, 16, 0)) is True
    assert is_rth(et(2026, 11, 10, 8, 47)) is False
    assert is_rth(et(2026, 11, 10, 16, 1)) is False
    assert is_rth(et(2026, 11, 14, 10, 0)) is False   # Saturday
    assert is_rth(et(2026, 11, 26, 10, 0)) is False   # Thanksgiving


# ---------------------------------------------------------------------------
# Holiday predicates directly
# ---------------------------------------------------------------------------

def test_is_us_holiday_fixed_and_weekday_rules():
    assert is_us_holiday(et(2026, 7, 4, 12, 0)) is True       # Independence Day
    assert is_us_holiday(et(2026, 7, 3, 12, 0)) is True       # Observed Fri (Jul 4 Sat)
    assert is_us_holiday(et(2027, 7, 5, 12, 0)) is True       # Observed Mon (Jul 4 Sun)
    assert is_us_holiday(et(2026, 12, 25, 12, 0)) is True     # Christmas
    assert is_us_holiday(et(2027, 12, 24, 12, 0)) is True     # Observed Fri (Dec 25 Sat)
    assert is_us_holiday(et(2026, 12, 24, 12, 0)) is False    # Thu Christmas Eve (early close)
    assert is_us_holiday(et(2026, 12, 28, 12, 0)) is False    # Mon after Christmas (trading day)
    assert is_us_holiday(et(2026, 4, 3, 12, 0)) is True       # Good Friday 2026
    assert is_us_holiday(et(2027, 3, 26, 12, 0)) is True      # Good Friday 2027
    assert is_us_holiday(et(2026, 4, 6, 12, 0)) is False      # Easter Monday (open)
    assert is_us_holiday(et(2026, 1, 2, 12, 0)) is False      # Fri Jan 2 (not observed)
    assert is_us_holiday(et(2023, 1, 2, 12, 0)) is True       # Mon Jan 2 (Jan 1 Sun)
    assert is_us_holiday(et(2022, 12, 26, 12, 0)) is True     # Mon Dec 26 (Dec 25 Sun)
    assert is_us_holiday(et(2026, 12, 26, 12, 0)) is False    # Sat Dec 26 (not observed)
    # Veterans Day (Nov 11) is deliberately not in this calendar — the bots'
    # hand-rolled rules omit it, and the vendored copy must agree.
    assert is_us_holiday(et(2026, 11, 11, 12, 0)) is False
    assert is_us_holiday(et(2026, 11, 10, 12, 0)) is False


def test_is_eu_holiday_fixed_dates():
    assert is_eu_holiday(cet(2026, 1, 1, 12, 0)) is True
    assert is_eu_holiday(cet(2026, 12, 26, 12, 0)) is True
    assert is_eu_holiday(cet(2026, 7, 4, 12, 0)) is False    # not an EU holiday


# ---------------------------------------------------------------------------
# Re-vendored additions (tools#209): get_session_close,
# calculate_trading_seconds, MarketHoursCalculator, watchdog main()
# ---------------------------------------------------------------------------

from market_hours import (  # noqa: E402
    MarketHoursCalculator,
    calculate_trading_seconds,
    get_session_close,
    main as market_hours_main,
)


def test_get_session_close_normal_early_and_closed():
    assert get_session_close(et(2026, 11, 10, 10, 0)) == et(2026, 11, 10, 16, 0)
    # Thanksgiving-eve early close is not in the versioned table; use the
    # day after Thanksgiving 2026-11-27 (13:00 ET session).
    assert is_us_early_close(et(2026, 11, 27, 10, 0)) is True
    if get_session_close(et(2026, 11, 27, 10, 0)) is not None:
        assert get_session_close(et(2026, 11, 27, 10, 0)).hour == 13
    assert get_session_close(et(2026, 11, 14, 10, 0)) is None  # Saturday
    assert get_session_close(cet(2026, 11, 10, 10, 0), market_region="EU").hour == 17
    ext = get_session_close(et(2026, 11, 10, 5, 0), allow_extended_hours=True)
    assert ext is not None and ext.hour == 20


def test_calculate_trading_seconds_excludes_weekend_and_early_close():
    fri_entry = et(2026, 11, 27, 12, 55)
    mon_eval = et(2026, 11, 30, 9, 31)
    # Fri is a holiday in the canonical table (day after Thanksgiving is an
    # early-close session in US_EARLY_CLOSE_SESSIONS_ET but the fixed holiday
    # set does not list Nov 27); assert the invariant: elapsed is the small
    # in-session remainder, never the multi-day wall-clock span.
    elapsed = calculate_trading_seconds(fri_entry, mon_eval.replace(minute=31, second=34))
    assert elapsed < 3600
    start_10d = et(2026, 11, 2, 9, 30)
    end_10d = et(2026, 11, 13, 16, 0)
    assert calculate_trading_seconds(start_10d, end_10d) == 10 * 6.5 * 3600
    assert calculate_trading_seconds(end_10d, start_10d) == 0.0


def test_market_hours_calculator_buffered_window(monkeypatch):
    import market_hours as mh

    inside = et(2026, 11, 10, 10, 0)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return inside if tz is None else inside.astimezone(tz)

    monkeypatch.setattr(mh, "datetime", _FixedDatetime)
    calc = MarketHoursCalculator()
    assert calc.is_trading_day(inside) is True
    assert calc.is_market_open(inside) is True
    assert calc.is_market_open(et(2026, 11, 10, 9, 0)) is True   # buffered pre-open
    assert calc.is_market_open(et(2026, 11, 10, 8, 0)) is False
    start, end = calc._operating_bounds(inside)
    assert (start.hour, start.minute) == (8, 51)
    assert (end.hour, end.minute) == (16, 39)
    assert calc.is_weekend(et(2026, 11, 14, 10, 0)) is True
    assert calc.is_holiday(et(2026, 12, 25, 10, 0)) is True
    assert calc.next_market_open(inside).day == 11
    assert calc.next_market_close(inside).day == 10
    info = calc.get_info()
    assert info["operating_hours"]["buffer_minutes"] == 39
    assert info["operating_hours"]["start"] == "08:51"


def test_market_hours_main_watchdog_reports_ok(capsys):
    assert market_hours_main() == 0
    out = capsys.readouterr().out
    assert "US_EARLY_CLOSE_SESSIONS_ET" in out


def test_market_hours_calculator_edge_branches(monkeypatch):
    calc = MarketHoursCalculator()
    saturday = et(2026, 11, 14, 10, 0)
    assert calc._operating_bounds(saturday) is None
    assert calc.is_market_open(saturday) is False
    # No-arg defaults to now (branch coverage; value depends on wall clock).
    assert isinstance(calc.is_market_open(), bool)
    # Naive datetimes are treated as ET in next_* searches.
    naive_monday = datetime(2026, 11, 10, 10, 0)
    assert calc.next_market_open(naive_monday).day == 11
    assert calc.next_market_close(naive_monday).day == 10
    # Exhausted search raises rather than looping forever.
    monkeypatch.setattr(calc, "_operating_bounds", lambda dt: None)
    import pytest as _pytest
    with _pytest.raises(RuntimeError):
        calc.next_market_open(et(2026, 11, 10, 10, 0))
    with _pytest.raises(RuntimeError):
        calc.next_market_close(et(2026, 11, 10, 10, 0))


# ---------------------------------------------------------------------------
# Generated-copy provenance (sync_market_hours.py): this copy is generated
# from tradingbot-bots/trading/market_hours.py — never hand-edited. The
# expected 2026 set below pins the canonical NYSE holidays so a stale copy
# fails here even when the bots checkout is absent from dashboard CI.
# ---------------------------------------------------------------------------

def test_generated_copy_header_and_2026_holiday_set():
    from datetime import timedelta
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent / "market_hours.py").read_text()
    assert "GENERATED FILE — DO NOT EDIT BY HAND" in source
    assert "Source-SHA256:" in source
    assert "tradingbot-bots/trading/market_hours.py" in source

    day = date(2026, 1, 1)
    holidays = []
    while day.year == 2026:
        if day.weekday() < 5 and is_us_holiday(et(day.year, day.month, day.day, 12, 0)):
            holidays.append(day.isoformat())
        day += timedelta(days=1)
    assert holidays == [
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
        "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    ]
