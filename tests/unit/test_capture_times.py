"""When a camera is captured, in every season, zone and latitude."""

from datetime import UTC, date, datetime, time, timedelta

import pytest

from app.core import config
from app.models.enum_model import CaptureTimesKind
from app.utils.capture_times import CaptureTimes, daylight

GREENWICH = (51.48, 0.0)
SYDNEY = (-33.87, 151.21)
TROMSO = (69.65, 18.96)
FIJI = (-17.7, 178.0)
SAMOA = (-13.8, -171.8)
HOUR = 3600


@pytest.fixture(autouse=True)
def _chicago(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")


def _fixed(start: str, end: str) -> CaptureTimes:
    return CaptureTimes(
        CaptureTimesKind.FIXED, time.fromisoformat(start), time.fromisoformat(end)
    )


def _solar(place: tuple[float, float], before: int = 0, after: int = 0) -> CaptureTimes:
    return CaptureTimes(
        CaptureTimesKind.SOLAR,
        minutes_before_sunrise=before,
        minutes_after_sunset=after,
        latitude=place[0],
        longitude=place[1],
    )


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text)


@pytest.mark.parametrize(
    ("at", "inside"),
    [
        ("2026-12-25T07:59:59-06:00", False),
        ("2026-12-25T08:00:00-06:00", True),
        ("2026-12-25T16:59:59-06:00", True),
        ("2026-12-25T17:00:00-06:00", False),
        # The same wall clock in summer is another instant
        ("2026-07-01T08:00:00-05:00", True),
        ("2026-07-01T07:59:00-05:00", False),
    ],
)
def test_fixed_times_are_the_sites_wall_clock(at: str, inside: bool) -> None:
    assert _fixed("08:00", "17:00").includes(_at(at)) is inside


@pytest.mark.parametrize(
    ("at", "inside"),
    [
        ("2026-12-25T21:59:00-06:00", False),
        ("2026-12-25T22:00:00-06:00", True),
        ("2026-12-26T00:00:00-06:00", True),
        ("2026-12-26T05:59:00-06:00", True),
        ("2026-12-26T06:00:00-06:00", False),
    ],
)
def test_an_end_before_the_start_runs_past_midnight(at: str, inside: bool) -> None:
    assert _fixed("22:00", "06:00").includes(_at(at)) is inside


def test_capture_starts_again_at_the_next_start() -> None:
    times = _fixed("08:00", "17:00")
    assert times.resumes_at(_at("2026-12-25T12:00:00-06:00")) is None
    assert times.resumes_at(_at("2026-12-25T06:00:00-06:00")) == _at(
        "2026-12-25T08:00:00-06:00"
    )
    assert times.resumes_at(_at("2026-12-25T17:00:00-06:00")) == _at(
        "2026-12-26T08:00:00-06:00"
    )


def test_a_window_the_clock_change_skips_waits_for_the_next_day() -> None:
    # 2026-03-08: 02:00 becomes 03:00 in Chicago
    times = _fixed("02:15", "03:00")
    assert times.resumes_at(_at("2026-03-08T00:00:00-06:00")) == _at(
        "2026-03-09T02:15:00-05:00"
    )


@pytest.mark.parametrize(
    "times",
    [
        CaptureTimes(CaptureTimesKind.ALL_DAY),
        CaptureTimes(CaptureTimesKind.SOLAR),
        CaptureTimes(CaptureTimesKind.FIXED, start=time(8)),
        _fixed("08:00", "08:00"),
    ],
)
def test_all_day_and_unfinished_times_never_stop_capture(times: CaptureTimes) -> None:
    midnight = _at("2026-12-25T00:00:00+00:00")
    for hour in range(24):
        at = midnight + timedelta(hours=hour)
        assert times.includes(at)
        assert times.resumes_at(at) is None


@pytest.mark.parametrize(
    ("place", "day", "rise", "fall"),
    [
        # Published times, to the minute
        (GREENWICH, date(2026, 6, 21), "2026-06-21T03:43Z", "2026-06-21T20:21Z"),
        (GREENWICH, date(2026, 12, 21), "2026-12-21T08:03Z", "2026-12-21T15:53Z"),
        # East and west of UTC, the sun rises or sets on another UTC date
        (SYDNEY, date(2026, 12, 21), "2026-12-20T18:41Z", "2026-12-21T09:05Z"),
    ],
)
def test_sunrise_and_sunset(
    place: tuple[float, float], day: date, rise: str, fall: str
) -> None:
    light = daylight(*place, day)
    assert light is not None
    assert abs(light[0] - _at(rise)) < timedelta(minutes=3)
    assert abs(light[1] - _at(fall)) < timedelta(minutes=3)


@pytest.mark.parametrize(
    "place", [GREENWICH, SYDNEY, FIJI, SAMOA, (0.0, 180.0), (0.0, -180.0)]
)
def test_every_day_has_one_daylight_and_one_night(place: tuple[float, float]) -> None:
    """Whatever the longitude, a year is 365 separate days in order, each with its own night."""
    days = [daylight(*place, date(2026, 1, 1) + timedelta(days=n)) for n in range(365)]
    previous_end = datetime(2025, 12, 1, tzinfo=UTC)
    for light in days:
        assert light is not None
        rise, fall = light
        assert previous_end < rise < fall
        assert timedelta(hours=7) < fall - rise < timedelta(hours=17)
        previous_end = fall


def test_the_margins_widen_the_day() -> None:
    light = daylight(*GREENWICH, date(2026, 12, 21))
    assert light is not None
    times = _solar(GREENWICH, before=30, after=45)
    second = timedelta(seconds=1)
    assert not times.includes(light[0] - timedelta(minutes=30) - second)
    assert times.includes(light[0] - timedelta(minutes=30))
    assert times.includes(light[1] + timedelta(minutes=45) - second)
    assert not times.includes(light[1] + timedelta(minutes=45))


def test_a_site_in_another_zone_keeps_its_own_day() -> None:
    """Noon in Sydney is evening in the display zone, and is still daylight there."""
    times = _solar(SYDNEY)
    assert times.includes(_at("2026-12-21T12:00:00+11:00"))
    assert not times.includes(_at("2026-12-21T23:00:00+11:00"))


def test_midnight_sun_and_polar_night() -> None:
    times = _solar(TROMSO, before=30, after=30)
    for hour in range(48):
        assert times.includes(_at("2026-06-20T00:00:00+00:00") + timedelta(hours=hour))
        assert not times.includes(
            _at("2026-12-20T00:00:00+00:00") + timedelta(hours=hour)
        )
    resumes = times.resumes_at(_at("2026-12-20T12:00:00+00:00"))
    assert resumes is not None
    assert date(2027, 1, 10) < resumes.date() < date(2027, 1, 20)


@pytest.mark.parametrize("latitude", [90.0, -90.0, 66.5, -66.5, 78.2])
def test_near_the_poles_every_day_of_the_year_has_an_answer(latitude: float) -> None:
    times = _solar((latitude, 15.0), before=180, after=180)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    states = set()
    for day in range(365):
        at = start + timedelta(days=day, hours=11)
        states.add(times.includes(at))
        assert times.includes(at) or times.resumes_at(at) is not None
    assert True in states


def _by_hand(times: CaptureTimes, first: int, now: int, interval: int) -> int:
    return sum(
        times.includes(datetime.fromtimestamp(t, UTC))
        for t in range(first, now + 1, interval)
    )


@pytest.mark.parametrize(
    "times",
    [
        CaptureTimes(CaptureTimesKind.ALL_DAY),
        _fixed("08:00", "17:00"),
        _fixed("22:00", "06:00"),
        _fixed("08:00:30", "08:07:10"),
        _solar(GREENWICH, 30, 30),
        _solar(TROMSO, 180, 180),
    ],
)
@pytest.mark.parametrize(
    "start", ["2026-12-25", "2026-06-20", "2026-05-17", "2026-03-08"]
)
@pytest.mark.parametrize("interval", [60, 420])
def test_the_count_due_is_the_pictures_the_worker_takes(
    times: CaptureTimes, start: str, interval: int
) -> None:
    first = int(_at(f"{start}T00:00:00-06:00").timestamp())
    for hours in (0, 9.5, 24):
        now = int(first + hours * HOUR)
        assert times.due_count(first, now, interval) == _by_hand(
            times, first, now, interval
        )


def test_nothing_is_due_before_the_first_picture() -> None:
    assert CaptureTimes(CaptureTimesKind.ALL_DAY).due_count(1000, 900, 60) == 0
    assert _fixed("08:00", "17:00").due_count(1000, 900, 60) == 0
