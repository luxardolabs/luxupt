"""Which nightly runs are due."""

from datetime import UTC, date, datetime, time, timedelta

import pytest

from app.core import config
from app.utils.nightly_schedule import MAX_NIGHTS, day_made_by, due_runs
from app.utils.timezones import display_zone

RUN = time(0, 15)


@pytest.fixture(autouse=True)
def _chicago(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")


def _at(month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=display_zone()).astimezone(
        UTC
    )


def test_a_run_is_due_from_its_time_until_it_is_settled() -> None:
    settled = _at(11, 9, 0, 16)
    assert due_runs(RUN, settled, _at(11, 10, 0, 14)) == []
    assert due_runs(RUN, settled, _at(11, 10, 0, 15)) == [_at(11, 10, 0, 15)]
    assert due_runs(RUN, _at(11, 10, 0, 15), _at(11, 10, 23)) == []


def test_every_missed_night_is_due_oldest_first() -> None:
    runs = due_runs(RUN, _at(11, 9, 0, 16), _at(11, 12, 9))
    assert runs == [_at(11, d, 0, 15) for d in (10, 11, 12)]
    assert day_made_by(runs[0], 1) == date(2026, 11, 9)


def test_only_the_last_nights_are_due_after_a_long_gap() -> None:
    now = _at(12, 24, 9)
    runs = due_runs(RUN, _at(1, 1, 0, 16), now)
    assert len(runs) == MAX_NIGHTS
    assert runs[-1] == _at(12, 24, 0, 15)


def test_a_run_time_moved_to_later_today_is_due_again_today() -> None:
    settled = _at(11, 10, 0, 15)
    assert due_runs(time(14, 0), settled, _at(11, 10, 14)) == [_at(11, 10, 14)]


@pytest.mark.parametrize(
    ("month", "day", "run_time"),
    [(3, 8, time(2, 30)), (11, 1, time(1, 30))],
    ids=["spring skips 02:30", "autumn repeats 01:30"],
)
def test_a_night_the_clocks_change_has_one_run(
    month: int, day: int, run_time: time
) -> None:
    noon = _at(month, day, 12)
    runs = due_runs(run_time, noon - timedelta(hours=20), noon)
    assert [day_made_by(r, 0) for r in runs] == [date(2026, month, day)]
