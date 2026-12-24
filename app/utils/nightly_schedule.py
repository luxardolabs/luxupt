"""When the nightly timelapse is due: one run a night, at a wall-clock time in the display zone."""

from datetime import UTC, date, datetime, time, timedelta

from app.utils.timezones import business_day, display_zone

# A night missed longer ago than this is not made up.
MAX_NIGHTS = 31


def run_on(day: date, run_time: time) -> datetime:
    """The instant a day's run is due. A wall-clock time the clocks skip in spring still has one."""
    return datetime.combine(day, run_time, tzinfo=display_zone()).astimezone(UTC)


def due_runs(run_time: time, settled_until: datetime, now: datetime) -> list[datetime]:
    """The runs due after `settled_until` and not later than `now`, oldest first, as UTC instants."""
    today = business_day(now)
    day = max(business_day(settled_until), today - timedelta(days=MAX_NIGHTS - 1))
    runs = []
    while day <= today:
        run = run_on(day, run_time)
        if settled_until < run <= now:
            runs.append(run)
        day += timedelta(days=1)
    return runs


def day_made_by(run: datetime, days_ago: int) -> date:
    """The day whose timelapse a run makes."""
    return business_day(run) - timedelta(days=days_ago)
