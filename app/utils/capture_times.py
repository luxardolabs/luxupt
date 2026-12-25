"""When a camera is captured: all day, between two clock times, or from sunrise to sunset.

One rule for the worker that takes the pictures, the count of pictures a day should have, and the
card that says when capture starts again. Clock times are wall-clock times in the display zone, as
the nightly run's is; one before the other's start runs past midnight. Sunrise and sunset come from
the site's location, so they do not depend on the zone.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Self

from astral import Observer
from astral.sun import elevation, noon

from app.models.camera_model import Camera
from app.models.enum_model import CaptureTimesKind
from app.schemas.camera_schema import CameraRead
from app.utils.timezones import display_zone

# The sun's upper edge touches the horizon while its centre is this far below it.
_HORIZON_DEGREES = -0.833
# A polar night is shorter than this.
_DAYS_AHEAD = 370

type Window = tuple[datetime, datetime]


def _sun_is_up(site: Observer, at: datetime) -> bool:
    return elevation(site, at, with_refraction=False) >= _HORIZON_DEGREES


def _changes_between(
    early: datetime, late: datetime, still_early: Callable[[datetime], bool]
) -> datetime:
    """The whole second at which something true at `early` and false at `late` stops being true."""
    while late - early > timedelta(seconds=1):
        middle = early + (late - early) / 2
        if still_early(middle):
            early = middle
        else:
            late = middle
    return late.replace(microsecond=0)


@lru_cache(maxsize=1024)
def daylight(latitude: float, longitude: float, day: date) -> Window | None:
    """Sunrise and sunset of one day at a place, as UTC instants. None: the sun stays down.

    The day runs from one solar midnight to the next, and so does the light where the sun is up
    all night: the days then meet. Found from the sun's height, since a UTC date can hold two
    sunsets or none.
    """
    site = Observer(latitude, longitude)
    midday = noon(site, day)
    if not _sun_is_up(site, midday):
        return None
    before, after = (noon(site, day + timedelta(days=n)) for n in (-1, 1))
    rise = before + (midday - before) / 2
    fall = midday + (after - midday) / 2
    if not _sun_is_up(site, rise):
        rise = _changes_between(rise, midday, lambda at: not _sun_is_up(site, at))
    if not _sun_is_up(site, fall):
        fall = _changes_between(midday, fall, lambda at: _sun_is_up(site, at))
    return rise, fall


def _wall_clock(day: date, at: time, *, last: bool) -> datetime:
    """The instant the site's clocks show a time: the first, or the last, of two in autumn.

    A time the clocks skip in spring is the moment they jump.
    """
    zone = display_zone()
    local = datetime.combine(day, at, tzinfo=zone)
    first, second = (local.replace(fold=fold).astimezone(UTC) for fold in (0, 1))
    if first <= second:
        return second if last else first
    offset = second.astimezone(zone).utcoffset()
    return _changes_between(
        second, first, lambda instant: instant.astimezone(zone).utcoffset() == offset
    )


@dataclass(frozen=True)
class CaptureTimes:
    """One camera's capture times, with the site's location."""

    kind: CaptureTimesKind
    start: time | None = None
    end: time | None = None
    minutes_before_sunrise: int = 0
    minutes_after_sunset: int = 0
    latitude: float | None = None
    longitude: float | None = None

    @classmethod
    def of(
        cls,
        camera: Camera | CameraRead,
        *,
        latitude: float | None,
        longitude: float | None,
    ) -> Self:
        """A stored camera's capture times, at the site's location."""
        return cls(
            kind=camera.capture_times,
            start=camera.capture_start,
            end=camera.capture_end,
            minutes_before_sunrise=camera.minutes_before_sunrise,
            minutes_after_sunset=camera.minutes_after_sunset,
            latitude=latitude,
            longitude=longitude,
        )

    def _window(self, day: date) -> Window | None:
        """The capture window that belongs to a day; None when it has none."""
        if self.kind is CaptureTimesKind.FIXED:
            if self.start is None or self.end is None:
                return None
            last = day if self.end > self.start else day + timedelta(days=1)
            window = (
                _wall_clock(day, self.start, last=False),
                _wall_clock(last, self.end, last=True),
            )
        else:
            if self.latitude is None or self.longitude is None:
                return None
            light = daylight(self.latitude, self.longitude, day)
            if light is None:
                return None
            window = (
                light[0] - timedelta(minutes=self.minutes_before_sunrise),
                light[1] + timedelta(minutes=self.minutes_after_sunset),
            )
        # A clock change can skip a short window whole.
        return window if window[0] < window[1] else None

    def _windows(self, first: date, last: date) -> Iterator[Window]:
        """The windows of the days from first to last, in order."""
        for n in range((last - first).days + 1):
            window = self._window(first + timedelta(days=n))
            if window is not None:
                yield window

    def _all_day(self) -> bool:
        """Whether there is no window to keep to.

        Times that are incomplete count as all day: pictures nobody wanted can be deleted, and
        ones never taken cannot be made.
        """
        match self.kind:
            case CaptureTimesKind.FIXED:
                return self.start is None or self.end is None or self.start == self.end
            case CaptureTimesKind.SOLAR:
                return self.latitude is None or self.longitude is None
            case CaptureTimesKind.ALL_DAY:
                return True

    def includes(self, at: datetime) -> bool:
        """Whether a picture due at this instant is taken."""
        if self._all_day():
            return True
        # A window's day is at most two days from the UTC date of any instant in it.
        day = at.astimezone(UTC).date()
        return any(
            start <= at < end
            for start, end in self._windows(
                day - timedelta(days=2), day + timedelta(days=2)
            )
        )

    def resumes_at(self, now: datetime) -> datetime | None:
        """When capture starts again; None while it is running."""
        if self.includes(now):
            return None
        day = now.astimezone(UTC).date()
        return next(
            (
                start
                for start, _ in self._windows(
                    day - timedelta(days=2), day + timedelta(days=_DAYS_AHEAD)
                )
                if start > now
            ),
            None,
        )

    def due_count(self, first: int, now: int, interval: int) -> int:
        """How many pictures are due from the one at `first` until `now` (both Unix seconds)."""
        if self._all_day():
            return (now - first) // interval + 1 if now >= first else 0
        due = 0
        counted_to = float(first)
        for start, end in self._windows(
            datetime.fromtimestamp(first, UTC).date() - timedelta(days=2),
            datetime.fromtimestamp(now, UTC).date() + timedelta(days=2),
        ):
            # Windows can overlap (a long summer day and its margins): count each instant once.
            begins = max(counted_to, start.timestamp())
            ends = min(now + 1, end.timestamp())
            if ends > begins:
                due += _ticks_before(ends, first, interval)
                due -= _ticks_before(begins, first, interval)
                counted_to = ends
        return due


def _ticks_before(at: float, first: int, interval: int) -> int:
    """How many of first, first + interval, ... come before `at`."""
    return max(0, int(-((first - at) // interval)))
