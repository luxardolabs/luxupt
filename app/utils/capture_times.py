"""When a camera is captured: all day, between two clock times, or from sunrise to sunset.

One rule for the worker that takes the pictures, the count of pictures a day should have, and the
card that says when capture starts again. Clock times are wall-clock times in the display zone, as
the nightly run's is; one before the other's start runs past midnight. Sunrise and sunset come from
the site's location, so they do not depend on the zone.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Self

from astral import Observer
from astral.sun import elevation, noon, sunrise, sunset

from app.models.camera_model import Camera
from app.models.enum_model import CaptureTimesKind
from app.schemas.camera_schema import CameraRead
from app.utils.nightly_schedule import run_on

_HALF_DAY = timedelta(hours=12)
# The sun's upper edge touches the horizon while its centre is this far below it.
_HORIZON_DEGREES = -0.833
# A polar night is shorter than this.
_DAYS_AHEAD = 370

type Window = tuple[datetime, datetime]


@lru_cache(maxsize=1024)
def daylight(latitude: float, longitude: float, day: date) -> Window | None:
    """Sunrise and sunset around a day's solar noon, as UTC instants. None: the sun stays down.

    A day the sun stays up runs from one solar midnight to the next, and so does the open end of a
    day it only rises or only sets.
    """
    observer = Observer(latitude, longitude)
    midday = noon(observer, day)
    rises: list[datetime] = []
    sets: list[datetime] = []
    for near in (midday.date() + timedelta(days=n) for n in (-1, 0, 1)):
        for found, event in ((rises, sunrise), (sets, sunset)):
            try:
                found.append(event(observer, near))
            # swallowed-exceptions: the sun does not cross the horizon that day, which is an answer
            except ValueError:
                continue
    rise = max((r for r in rises if midday - _HALF_DAY <= r <= midday), default=None)
    fall = min((s for s in sets if midday <= s <= midday + _HALF_DAY), default=None)
    if rise is None and fall is None and elevation(observer, midday) < _HORIZON_DEGREES:
        return None
    return rise or midday - _HALF_DAY, fall or midday + _HALF_DAY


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
            window = run_on(day, self.start), run_on(last, self.end)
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
