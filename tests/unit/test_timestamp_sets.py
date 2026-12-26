"""The images a video was made from, kept in its record."""

import pytest

from app.utils.timestamp_sets import pack_timestamps, unpack_timestamps


@pytest.mark.parametrize("timestamps", [set(), {0}, {1790856120, 5, 1790856121}])
def test_what_is_packed_comes_back(timestamps: set[int]) -> None:
    assert unpack_timestamps(pack_timestamps(timestamps)) == timestamps


def test_a_day_at_one_second_takes_little_room() -> None:
    day = range(1790812800, 1790812800 + 86400)
    packed = pack_timestamps(day)
    assert len(packed) < 1000
    assert unpack_timestamps(packed) == set(day)
