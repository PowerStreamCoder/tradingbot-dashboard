"""Vendored early-close table maintenance reporter (sentinel review item 6).

Mirrors the bots-side watchdog tests so the dashboard copy cannot silently
diverge from the source of truth it vendors.
"""

from datetime import date, datetime

import market_hours as mh


LAST_SESSION = date(2027, 12, 24)


def et_et(y, mo, d):
    return datetime(y, mo, d, tzinfo=mh.ET)


def test_table_constants_and_injectable_expiry():
    assert max(mh.US_EARLY_CLOSE_SESSIONS_ET) == LAST_SESSION
    assert mh.EARLY_CLOSE_TABLE_WARNING_DAYS == 90
    assert mh.early_close_table_expiry(date(2026, 11, 30)) == (LAST_SESSION, 389)
    assert mh.early_close_table_expiry(LAST_SESSION) == (LAST_SESSION, 0)
    # Default clock path (no injected date) must also be callable.
    assert mh.early_close_table_expiry()[0] == LAST_SESSION


def test_expiry_warning_boundaries():
    boundary = date.fromordinal(LAST_SESSION.toordinal() - 90)
    assert mh.check_early_close_table_expiry(date(2026, 11, 30)) is None
    warning = mh.check_early_close_table_expiry(boundary)
    assert "expires in 90d" in warning
    assert "2027-12-24" in warning
    assert mh.check_early_close_table_expiry(
        date.fromordinal(boundary.toordinal() - 1)
    ) is None
    expired = mh.check_early_close_table_expiry(
        date.fromordinal(LAST_SESSION.toordinal() + 2)
    )
    assert "expired 2d ago" in expired
    assert "refresh the table immediately" in expired


def test_logging_helper(caplog):
    far = date(2026, 11, 30)
    with caplog.at_level("WARNING", logger="market_hours"):
        assert mh.warn_if_early_close_table_expiring(far) is False
    assert caplog.text == ""

    boundary = date.fromordinal(LAST_SESSION.toordinal() - 20)
    with caplog.at_level("WARNING", logger="market_hours"):
        assert mh.warn_if_early_close_table_expiring(boundary) is True
    assert "US_EARLY_CLOSE_SESSIONS_ET" in caplog.text


def test_early_close_guards_cover_holiday_and_fallback_friday():
    # 2026-12-24 is Thursday (Dec 25 is Friday): 13:00 ET early-close session.
    assert mh.is_us_holiday(et_et(2026, 12, 24)) is False
    assert mh.is_us_early_close(et_et(2026, 12, 24)) is True
    # 2027-12-24 is Friday (Dec 25 is Saturday): observed Christmas holiday closure.
    assert mh.is_us_holiday(et_et(2027, 12, 24)) is True
    assert mh.is_us_early_close(et_et(2027, 12, 24)) is False
    # 2025-11-28 is the Friday after Thanksgiving but outside the versioned table.
    assert mh.is_us_early_close(et_et(2025, 11, 28)) is True


def test_cli_reports_ok_and_warning_and_always_exits_zero(capsys, monkeypatch):
    monkeypatch.setattr(mh, "check_early_close_table_expiry", lambda *a, **kw: None)
    assert mh.main() == 0
    assert "OK: US_EARLY_CLOSE_SESSIONS_ET covers through 2027-12-24" in capsys.readouterr().out

    monkeypatch.setattr(
        mh, "check_early_close_table_expiry", lambda *a, **kw: "[SENTINEL] refresh"
    )
    assert mh.main() == 0
    assert "[SENTINEL] refresh" in capsys.readouterr().out
