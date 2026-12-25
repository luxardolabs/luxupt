"""Capture windows on the days that are hard to get right. The sun's own height is the referee."""

from datetime import UTC, date, datetime, time, timedelta

import pytest
from astral import Observer
from astral.sun import elevation

from app.core import config
from app.models.enum_model import CaptureTimesKind
from app.utils.capture_times import CaptureTimes, daylight


def _solar(latitude: float, longitude: float) -> CaptureTimes:
    return CaptureTimes(CaptureTimesKind.SOLAR, latitude=latitude, longitude=longitude)


def _dark_minutes(latitude: float, longitude: float, first: datetime, days: int) -> int:
    """Minutes captured, without any margin, while the sun is more than 3 degrees down."""
    times, site = _solar(latitude, longitude), Observer(latitude, longitude)
    return sum(
        10
        for n in range(days * 144)
        if times.includes(at := first + timedelta(minutes=10 * n))
        and elevation(site, at, with_refraction=False) < -3
    )


@pytest.mark.parametrize(
    ("latitude", "longitude", "first"),
    [
        pytest.param(
            51.48, 0.0, datetime(2026, 9, 12, tzinfo=UTC), id="control-greenwich"
        ),
        pytest.param(
            41.88,
            -87.63,
            datetime(2026, 9, 5, tzinfo=UTC),
            id="control-chicago-week-before",
        ),
        pytest.param(41.88, -87.63, datetime(2026, 9, 13, tzinfo=UTC), id="chicago"),
        pytest.param(40.71, -74.0, datetime(2026, 8, 9, tzinfo=UTC), id="new-york"),
        pytest.param(39.74, -104.99, datetime(2026, 10, 28, tzinfo=UTC), id="denver"),
    ],
)
def test_no_night_is_captured(
    latitude: float, longitude: float, first: datetime
) -> None:
    assert _dark_minutes(latitude, longitude, first, 3) == 0


@pytest.mark.parametrize(
    "day", [date(2027, 1, 11), date(2027, 1, 14), date(2027, 1, 17)]
)
def test_the_end_of_the_polar_night_is_not_a_day_of_24_hours(day: date) -> None:
    light = daylight(69.65, 18.96, day)
    assert light is None or light[1] - light[0] < timedelta(hours=4)


@pytest.mark.parametrize("day", [date(2026, 6, 1), date(2026, 6, 20)])
def test_the_midnight_sun_is_captured_without_a_gap(day: date) -> None:
    first, second = (daylight(69.65, 18.96, day + timedelta(days=n)) for n in (0, 1))
    assert first is not None
    assert second is not None
    assert second[0] <= first[1]


@pytest.mark.parametrize(
    "at",
    [
        "2026-03-07T03:15:00-06:00",
        "2026-03-08T03:35:00-05:00",
        "2026-03-08T03:15:00-05:00",
    ],
)
def test_a_window_open_at_a_quarter_past_three_is_open_when_the_clocks_change(
    at: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")
    times = CaptureTimes(CaptureTimesKind.FIXED, time(2, 30), time(5))
    assert times.includes(datetime.fromisoformat(at))


def test_a_night_window_keeps_the_hour_the_clocks_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2026-11-01: 01:00 to 01:59 comes twice in Chicago, first at -05:00, then at -06:00
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")
    times = CaptureTimes(CaptureTimesKind.FIXED, time(22), time(1, 30))
    assert times.includes(datetime.fromisoformat("2026-11-01T01:29:00-06:00"))
    assert not times.includes(datetime.fromisoformat("2026-11-01T01:30:00-06:00"))


@pytest.mark.parametrize(
    "latitude", [-89.0, -67.0, -33.9, 0.0, 41.88, 64.1, 69.65, 89.0]
)
@pytest.mark.parametrize("longitude", [-180.0, -87.63, 0.0, 151.2, 180.0])
def test_a_year_of_windows_follows_the_sun(latitude: float, longitude: float) -> None:
    """At moments all through a year, the sun is up exactly inside a window."""
    times, site = _solar(latitude, longitude), Observer(latitude, longitude)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    for n in range(1430):
        at = start + timedelta(minutes=367 * n)
        height = elevation(site, at, with_refraction=False)
        if abs(height + 0.833) > 0.5:
            assert times.includes(at) is (height > -0.833), (at, height)
