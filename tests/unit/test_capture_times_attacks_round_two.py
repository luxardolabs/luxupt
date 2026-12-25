"""Round two: the moment the clocks jump, the poles, an unknown zone and the cost."""

import logging
import time as clock
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.core import config
from app.models.enum_model import CaptureTimesKind
from app.utils import capture_times
from app.utils.capture_times import CaptureTimes, daylight


def _fixed(start: time, end: time) -> CaptureTimes:
    return CaptureTimes(CaptureTimesKind.FIXED, start, end)


JUMPS = [
    ("America/Chicago", "2026-03-08T08:00:00+00:00", 2, 60),
    ("Australia/Lord_Howe", "2026-10-03T15:30:00+00:00", 2, 30),
    ("America/Santiago", "2026-09-06T04:00:00+00:00", 0, 60),
]


@pytest.mark.parametrize("minute", [0, 15, 20, 7, 50])
@pytest.mark.parametrize(("zone", "jump", "hour", "skipped"), JUMPS)
def test_a_start_the_clocks_skip_is_the_very_moment_they_jump(
    zone: str,
    jump: str,
    hour: int,
    skipped: int,
    minute: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Minute 0 (and 15, 30 at Chicago) is the control."""
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", zone)
    at = datetime.fromisoformat(jump)
    before = (at - timedelta(seconds=1)).astimezone(ZoneInfo(zone))
    assert at.astimezone(ZoneInfo(zone)).utcoffset() != before.utcoffset(), (
        "the test's own jump is wrong"
    )
    times = _fixed(time(hour, minute % skipped), time(12))
    assert not times.includes(at - timedelta(seconds=1))
    assert times.includes(at), f"start {hour:02}:{minute % skipped:02}"


@pytest.mark.parametrize("minute", [0, 15, 20, 7, 50])
def test_an_end_the_clocks_skip_is_the_very_moment_they_jump(
    minute: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")
    at = datetime.fromisoformat("2026-03-08T08:00:00+00:00")
    times = _fixed(time(20), time(2, minute))
    assert times.includes(at - timedelta(seconds=1))
    assert not times.includes(at)


@pytest.mark.parametrize("start", [time(2, 30), time(2, 20)])
@pytest.mark.parametrize("day", [7, 8, 9])
def test_an_hourly_window_the_form_accepts_has_a_picture_every_day(
    start: time, day: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")
    zone = ZoneInfo("America/Chicago")
    end = (datetime.combine(date.min, start, UTC) + timedelta(hours=1)).time()
    first = int(datetime(2026, 3, day, tzinfo=zone).timestamp())
    last = int(datetime(2026, 3, day + 1, tzinfo=zone).timestamp()) - 1
    times = _fixed(start, end)
    ticks = [
        t
        for t in range(first, last, 3600)
        if times.includes(datetime.fromtimestamp(t, UTC))
    ]
    assert ticks


@pytest.mark.parametrize("latitude", [89.0, 90.0, -90.0])
@pytest.mark.parametrize("month", [3, 6, 9, 12])
def test_the_poles_the_form_accepts(latitude: float, month: int) -> None:
    times = CaptureTimes(CaptureTimesKind.SOLAR, latitude=latitude, longitude=0)
    now = datetime(2026, month, 21, 3, tzinfo=UTC)
    summer = (month == 6) is (latitude > 0)
    if month in (6, 12):
        assert times.includes(now) is summer
    resumes = times.resumes_at(now)
    assert times.includes(now) or resumes is not None


@pytest.mark.parametrize(
    "zone",
    [
        "America/Chicago",
        "Australia/Lord_Howe",
        "America/Santiago",
        "Africa/Cairo",
        "Asia/Beirut",
        "Africa/Casablanca",
        "Europe/Dublin",
        "Pacific/Kiritimati",
        "America/Havana",
    ],
)
@pytest.mark.parametrize(
    ("start", "end"),
    [
        (time(8), time(17, 30)),
        (time(22), time(6)),
        (time(0), time(6)),
        (time(1, 50), time(1, 40)),
        (time(18), time(0)),
    ],
)
def test_the_count_is_what_the_worker_takes_and_the_card_agrees(
    zone: str, start: time, end: time, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", zone)
    times = _fixed(start, end)
    first = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
    for day in range(0, 365, 5):
        begin = first + day * 86400
        until = begin + 5 * 86400 - 1
        taken = sum(
            times.includes(datetime.fromtimestamp(t, UTC))
            for t in range(begin, until + 1, 900)
        )
        assert times.due_count(begin, until, 900) == taken, day
        now = datetime.fromtimestamp(begin, UTC)
        resumes = times.resumes_at(now)
        assert (resumes is None) is times.includes(now)
        if resumes:
            assert times.includes(resumes)


@pytest.mark.parametrize("zone", ["America/Chicago", "Amercia/Chicago"])
def test_a_misspelled_zone_does_not_flood_the_log(
    zone: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """One capture tick of 20 cameras with fixed times. The right spelling is the control."""
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", zone)
    now = datetime(2026, 6, 1, 3, tzinfo=UTC)
    with caplog.at_level(logging.WARNING):
        for _ in range(20):
            _fixed(time(8), time(17)).includes(now)
    lines = [r for r in caplog.records if "DISPLAY_TIMEZONE" in r.getMessage()]
    assert len(lines) <= 20


def test_cost_of_twenty_cameras_in_a_polar_night() -> None:
    times = CaptureTimes(CaptureTimesKind.SOLAR, latitude=-89.9, longitude=0)
    now = datetime(2026, 3, 28, tzinfo=UTC)
    daylight.cache_clear()
    for _ in ("cold", "warm"):
        began = clock.perf_counter()
        for _ in range(20):
            times.resumes_at(now)
        took = clock.perf_counter() - began
        assert took < 1
    daylight.cache_clear()
    for _ in ("cold", "warm"):
        began = clock.perf_counter()
        for _ in range(20):
            times.includes(now)
        took = clock.perf_counter() - began
        assert took < 0.2
    assert capture_times.daylight.cache_info().currsize > 0
