"""An encode is what the kernel ends when memory runs out, never the web app."""

import logging
from pathlib import Path

import pytest

from app.utils import ffmpeg
from tests.integration.test_images_the_video_lacks import DAY, Archive, archive

__all__ = ["archive"]

PID = 4242


def _process(proc: Path, score: str) -> Path:
    """A process with this oom_score_adj, as /proc shows it."""
    path = proc / str(PID) / "oom_score_adj"
    path.parent.mkdir()
    path.write_text(score)
    return path


@pytest.mark.parametrize(
    ("inherited", "after"),
    [("-500\n", "0"), ("0\n", "0\n"), ("300\n", "300\n")],
    ids=["protected", "plain", "already-first"],
)
async def test_only_an_inherited_protection_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited: str, after: str
) -> None:
    monkeypatch.setattr(ffmpeg, "PROC", tmp_path)
    score = _process(tmp_path, inherited)
    await ffmpeg.end_before_the_app(PID)
    assert score.read_text() == after


async def test_a_process_already_gone_is_only_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(ffmpeg, "PROC", tmp_path)
    with caplog.at_level(logging.WARNING, logger=ffmpeg.__name__):
        await ffmpeg.end_before_the_app(PID)
    assert "oom_score_adj" in caplog.text


async def test_every_encode_gives_up_the_protection(
    archive: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    raised: list[str] = []

    async def record(pid: int) -> None:
        raised.append((Path("/proc") / str(pid) / "comm").read_text().strip())

    monkeypatch.setattr(ffmpeg, "end_before_the_app", record)
    await archive.fill(DAY)
    await archive.run(keep_images=True)
    assert raised == ["ffmpeg"]
