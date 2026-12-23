"""Unit tests for the pure Jinja template filters (web/template_filters.py).

These format user-facing values on every page; a regression shows up as wrong or
crashing output in the templates the render smokes exercise. All are pure — no DB,
no wall-clock (timeago takes an explicit `now`).
"""

from datetime import UTC, date, datetime, time, timedelta

import pytest

from app.core import config
from app.web.template_filters import (
    date_range,
    duration,
    file_size_filter,
    format_date,
    format_datetime,
    format_time,
    number_format,
    timeago,
)

NOW = datetime(2026, 7, 26, 12, 0, 0, tzinfo=UTC)


class TestDuration:
    def test_none_and_negative(self) -> None:
        assert duration(None) == "--"
        assert duration(-5) == "--"

    def test_short_style(self) -> None:
        assert duration(0) == "0s"
        assert duration(45) == "45s"
        assert (
            duration(90) == "1m"
        )  # sub-minute seconds dropped once a larger unit shows
        assert duration(3600) == "1h"
        assert duration(3661) == "1h 1m"
        assert duration(90061) == "1d 1h 1m"

    def test_long_style(self) -> None:
        assert duration(90, style="long") == "1 minute"
        assert duration(3661, style="long") == "1 hour 1 minute"

    def test_accepts_timedelta(self) -> None:
        assert duration(timedelta(minutes=2)) == "2m"


class TestNumberFormat:
    def test_thousands_separator(self) -> None:
        assert number_format(1234567) == "1,234,567"
        assert number_format(12345) == "12,345"
        assert number_format(0) == "0"

    def test_none_is_zero(self) -> None:
        assert number_format(None) == "0"


class TestFileSize:
    def test_units(self) -> None:
        assert file_size_filter(0) == "0 B"
        assert file_size_filter(512) == "512 B"
        assert file_size_filter(1024) == "1.0 KB"
        assert file_size_filter(1536) == "1.5 KB"
        assert file_size_filter(1048576) == "1.0 MB"
        assert file_size_filter(1073741824) == "1.00 GB"

    def test_none(self) -> None:
        assert file_size_filter(None) == "--"


class TestTimeago:
    def test_none(self) -> None:
        assert timeago(None, NOW) == "--"

    def test_future_and_sub_minute_are_just_now(self) -> None:
        assert timeago(NOW + timedelta(seconds=60), NOW) == "just now"
        assert timeago(NOW - timedelta(seconds=30), NOW) == "just now"

    def test_relative_units(self) -> None:
        assert timeago(NOW - timedelta(minutes=5), NOW) == "5m ago"
        assert timeago(NOW - timedelta(hours=2), NOW) == "2h ago"
        assert timeago(NOW - timedelta(days=1), NOW) == "1d ago"


class TestDisplayZone:
    """A stored instant is UTC; a page shows it in the site's zone."""

    EVENING = datetime(
        2026, 12, 24, 3, 20, tzinfo=UTC
    )  # 9:20 pm the day before in Chicago

    @pytest.fixture(autouse=True)
    def _chicago(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")

    def test_an_instant_is_shown_in_local_time(self) -> None:
        assert format_datetime(self.EVENING) == "Dec 23, 2026, 9:20 pm"
        assert format_date(self.EVENING) == "2026-12-23"
        assert format_time(self.EVENING) == "9:20 pm"

    def test_summer_time_is_followed(self) -> None:
        assert format_time(datetime(2026, 7, 1, 17, 0, tzinfo=UTC)) == "12:00 pm"

    def test_a_range_is_local(self) -> None:
        end = self.EVENING + timedelta(hours=1)
        assert date_range(self.EVENING, end, "1h") == "Dec 23 9:20 pm - 10:20 pm"
        assert date_range(self.EVENING, end, "24h") == "Dec 23, 2026"

    def test_a_calendar_day_and_a_clock_time_are_shown_as_they_are(self) -> None:
        assert format_date(date(2026, 12, 24)) == "2026-12-24"
        assert format_time(time(1, 0), "24h") == "01:00"
