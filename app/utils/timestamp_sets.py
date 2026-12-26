"""A set of capture timestamps in a few hundred bytes: which images a video was made from.

Captures come at a steady interval, so the gaps between them are nearly all the same number and a
day of 86,400 compresses to next to nothing.
"""

import zlib
from collections.abc import Iterable


def pack_timestamps(timestamps: Iterable[int]) -> bytes:
    """The set as compressed text: the first timestamp, then the gap to each next one."""
    gaps: list[str] = []
    last = 0
    for timestamp in sorted(set(timestamps)):
        gaps.append(str(timestamp - last))
        last = timestamp
    return zlib.compress(" ".join(gaps).encode("ascii"))


def unpack_timestamps(packed: bytes) -> set[int]:
    """The set `pack_timestamps` was given."""
    timestamps: set[int] = set()
    last = 0
    for gap in zlib.decompress(packed).split():
        last += int(gap)
        timestamps.add(last)
    return timestamps
