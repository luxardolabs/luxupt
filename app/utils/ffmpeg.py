"""ffmpeg / ffprobe invocation: the encode command, its pipes, probing and thumbnails.

Pure process plumbing with no service state, shared by the timelapse worker
(``app/workers/timelapse_service.py``) and the job processor
(``app/services/core/job_core_service.py``), which used to carry identical private copies of
the probe and thumbnail code.
"""

import asyncio
import json
import logging
import os
import re
import signal
import subprocess
from collections.abc import Awaitable, Callable
from itertools import groupby
from pathlib import Path
from urllib.parse import urlsplit

from app.utils import async_fs

logger = logging.getLogger(__name__)

_URL_IN_TEXT = re.compile(r"(?<![a-zA-Z0-9+.-])([a-zA-Z0-9+.-]+)://\S+")
# A stream's own title and comment, as ffmpeg lists them: the console's words, on one line or more
_STREAM_WORDS = re.compile(
    r"^([ \t]+(?:title|comment)[ \t]*:).*(?:\n[ \t]+:.*)*", re.IGNORECASE | re.MULTILINE
)
_UNRESOLVED_HOST = re.compile(r"(Failed to resolve hostname ).+?(: )")


def redact_stream_address(text: str, stream_url: str) -> str:
    """ffmpeg's error text without the address of the stream it was reading.

    A Protect stream URL opens the camera with no login, so its alias is as good as a password. The
    text reaches every signed-in user through the activity log. The URL, its host and its alias are
    replaced wherever they appear as whole names, whatever their case. Any other URL ffmpeg printed
    loses everything after its scheme, and a host it could not resolve loses its name, so the rest
    of the diagnosis stays readable. A URL that cannot be parsed still loses those. The stream's
    title and comment go too: the console wrote them, and they can name it.
    """
    redacted = text.replace(stream_url, "<stream-url>")
    try:
        parts = urlsplit(stream_url)
        secrets = (parts.hostname, parts.path.strip("/"))
    except ValueError:
        secrets = (None, "")
    for secret in secrets:
        if secret:
            whole_name = rf"(?<![\w.-]){re.escape(secret)}(?![\w-]|\.\w)"
            redacted = re.sub(whole_name, "<redacted>", redacted, flags=re.IGNORECASE)
    redacted = _STREAM_WORDS.sub(r"\1 <redacted>", redacted)
    redacted = _URL_IN_TEXT.sub(r"\1://<redacted>", redacted)
    return _UNRESOLVED_HOST.sub(r"\1<redacted>\2", redacted)


PROC = Path("/proc")


async def end_before_the_app(pid: int) -> None:
    """Have the kernel end this process before the web app when memory runs out.

    A child inherits the container's ``oom_score_adj``, which protects the app, and an encode is
    what uses the memory. Raising the value needs no privilege. A host that refuses it encodes all
    the same.
    """

    def _raise() -> None:
        score = PROC / str(pid) / "oom_score_adj"
        if int(score.read_text()) < 0:
            score.write_text("0")

    try:
        await asyncio.to_thread(_raise)
    except (OSError, ValueError) as e:
        logger.warning(
            "Could not raise ffmpeg's oom_score_adj",
            extra={"pid": pid, "error_type": type(e).__name__},
        )


def end_encode(pid: int) -> bool:
    """Stop the ffmpeg with this stored process id. True when it was told to stop.

    An id outlives its process: after a restart it can belong to anything in the container, the
    app included, so only a process that is ffmpeg gets the signal.
    """
    try:
        name = (PROC / str(pid) / "comm").read_text().strip()
        if name != "ffmpeg":
            logger.info("No encode to stop: its process id is another program's now")
            return False
        os.kill(pid, signal.SIGTERM)
    except FileNotFoundError, ProcessLookupError:
        logger.debug("The encode had already ended", extra={"pid": pid})
        return False
    except OSError as e:
        logger.warning(
            "Could not stop an encode",
            extra={"pid": pid, "error_type": type(e).__name__},
            exc_info=True,
        )
        return False
    return True


# How long reading one image's size may take.
PROBE_IMAGE_SECONDS = 60
PROBED_IMAGES = 20

_FRAME_PATTERN = re.compile(r"frame=\s*(\d+)")


# ffmpeg opens every input at once, each with a decoder of its own.
MAX_FORMAT_RUNS = 8


class TooManyFormatChangesError(ValueError):
    """The images change between PNG and JPG more often than one encode can follow."""

    def __init__(self) -> None:
        """Say what to do about it."""
        super().__init__(
            f"The images change between PNG and JPG more than {MAX_FORMAT_RUNS - 1} times. "
            "Choose fewer days."
        )


def format_runs(image_files: list[Path]) -> list[list[Path]]:
    """The images, in their order, split wherever their format changes.

    The concat demuxer decodes its whole list as the first image's format, and drops the others.
    """
    runs = [list(run) for _, run in groupby(image_files, key=lambda p: p.suffix)]
    if len(runs) > MAX_FORMAT_RUNS:
        raise TooManyFormatChangesError
    return runs


async def _first_size(image_files: list[Path]) -> str:
    """The size (`1920x1080`) of the first image that can be read, of those tried."""
    for path in image_files[:PROBED_IMAGES]:
        _, size, _ = await probe_video_metadata(path, 1, PROBE_IMAGE_SECONDS)
        if size is not None:
            return size
    raise ValueError(f"The image {image_files[0].name} and those after it are damaged")


async def concat_input_args(
    lists: list[tuple[Path, list[Path]]], frame_rate: int, *, pixel_format: str
) -> list[str]:
    """Write one ffconcat list per run of images and return the input args that read them in turn.

    A list carries no per-file ``duration`` lines; the input framerate is set with ``-r`` so
    each image maps 1:1 to an output frame. Per-file durations caused cumulative
    floating-point drift that dropped ~16% of frames on long sequences.

    Two or more runs are joined by the concat filter, which takes one size and pixel format: the
    first image's size, as ffmpeg itself does within one input.
    """

    def _write() -> None:
        folders: dict[Path, Path] = {}
        for concat_file, image_files in lists:
            with concat_file.open("w", encoding="utf-8") as f:
                f.write("ffconcat version 1.0\n")
                for src in image_files:
                    if src.parent not in folders:
                        folders[src.parent] = src.parent.resolve()
                    path = str(folders[src.parent] / src.name)
                    escaped = path.replace("'", "'\\''")
                    f.write(f"file '{escaped}'\n")

    several = len(lists) > 1
    size = None
    if several:
        size = await _first_size([path for _, files in lists for path in files])
    await asyncio.to_thread(_write)
    args: list[str] = []
    for concat_file, _ in lists:
        # A graph rebuilt for an image of another size would start the join again
        args += ["-reinit_filter", "0"] if several else []
        args += ["-r", str(frame_rate), "-f", "concat", "-safe", "0"]
        args += ["-i", str(concat_file)]
    if size is None:
        return args

    scaled = "".join(
        f"[{n}:v]scale={size.replace('x', ':')},setsar=1,format={pixel_format}[v{n}];"
        for n in range(len(lists))
    )
    joined = "".join(f"[v{n}]" for n in range(len(lists)))
    graph = f"{scaled}{joined}concat=n={len(lists)}:v=1:a=0[video]"
    return [*args, "-filter_complex", graph, "-map", "[video]"]


def glob_input_args(input_pattern: str, frame_rate: int) -> list[str]:
    """Input args that read every file matching a glob ``input_pattern``."""
    return ["-r", str(frame_rate), "-pattern_type", "glob", "-i", input_pattern]


def encode_command(
    input_args: list[str],
    output_path: Path,
    *,
    crf: int,
    preset: str,
    pixel_format: str,
) -> list[str]:
    """The HEVC encode: progress on stdout (``-progress pipe:1``), warnings only on stderr."""
    return [
        "ffmpeg",
        "-y",  # Always overwrite (callers check existence before encoding)
        "-loglevel",
        "warning",
        "-nostats",  # progress comes from -progress pipe:1, not the stats line
        "-progress",
        "pipe:1",
        *input_args,
        "-c:v",
        "libx265",
        "-x265-params",
        f"log-level=0:crf={crf}",
        "-preset",
        preset,
        "-pix_fmt",
        pixel_format,
        "-tag:v",
        "hvc1",
        "-movflags",
        "+faststart",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        str(output_path),
    ]


async def drain_stderr(stderr: asyncio.StreamReader) -> str:
    """Drain stderr to prevent pipe buffer deadlock.

    FFmpeg blocks if the stderr pipe buffer fills up (64KB), so this reads it concurrently
    during encoding. Returns the collected output for error reporting on failure.
    """
    chunks: list[str] = []
    try:
        while True:
            chunk = await stderr.read(4096)
            if not chunk:
                break
            chunks.append(chunk.decode("utf-8", errors="ignore"))
    except asyncio.CancelledError:
        # The drain task is cancelled when the process ends -- expected, not a failure.
        pass
    except OSError as read_error:
        logger.warning(
            "Failed reading ffmpeg stderr",
            extra={"error_type": type(read_error).__name__},
            exc_info=True,
        )
    return "".join(chunks)


async def read_progress(
    stdout: asyncio.StreamReader, on_frame: Callable[[int], Awaitable[None]]
) -> None:
    """Parse ``-progress pipe:1`` output and report each frame count to ``on_frame``."""
    try:
        buffer = ""
        while True:
            chunk = await stdout.read(1024)
            if not chunk:
                break

            buffer += chunk.decode("utf-8", errors="ignore")
            lines = buffer.split("\n")
            buffer = lines[-1]  # keep the incomplete line

            for line in lines[:-1]:
                frame_match = _FRAME_PATTERN.search(line)
                if frame_match:
                    await on_frame(int(frame_match.group(1)))

    except asyncio.CancelledError:
        # Normal when the process completes
        pass
    except Exception as e:
        logger.exception(
            "Error tracking FFmpeg progress", extra={"error_type": type(e).__name__}
        )


async def probe_video_metadata(
    output_path: Path, frame_rate: int, probe_timeout: int
) -> tuple[float, str | None, int]:
    """Probe a video file. Returns (duration_seconds, resolution, frame_count)."""
    duration_seconds = 0.0
    resolution = None
    frame_count = 0

    def run_ffprobe() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(output_path),
            ],
            capture_output=True,
            text=True,
            timeout=probe_timeout,
        )

    try:
        result = await asyncio.to_thread(run_ffprobe)
        if result.returncode == 0:
            probe_data = json.loads(result.stdout)

            if "format" in probe_data and "duration" in probe_data["format"]:
                duration_seconds = float(probe_data["format"]["duration"])

            for stream in probe_data.get("streams", []):
                if stream.get("codec_type") == "video":
                    width = stream.get("width", 0)
                    height = stream.get("height", 0)
                    if width and height:
                        resolution = f"{width}x{height}"
                    if "nb_frames" in stream:
                        frame_count = int(stream["nb_frames"])
                    elif duration_seconds > 0:
                        frame_count = int(duration_seconds * frame_rate)
                    break
    except Exception as e:
        logger.warning(
            "Could not probe video metadata",
            extra={"error_type": type(e).__name__},
            exc_info=True,
        )

    return duration_seconds, resolution, frame_count


async def generate_thumbnail(
    video_path: Path, thumb_path: Path, duration_seconds: float, probe_timeout: int
) -> bool:
    """Extract one frame of the video as a 480px JPEG at `thumb_path`. True when it was made."""
    seek_time = min(1.0, duration_seconds * 0.1) if duration_seconds > 0 else 0

    def run_ffmpeg_thumb() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                str(seek_time),
                "-i",
                str(video_path),
                "-vframes",
                "1",
                "-vf",
                "scale=480:-1",
                "-q:v",
                "3",
                str(thumb_path),
            ],
            capture_output=True,
            text=True,
            timeout=probe_timeout,
        )

    try:
        result = await asyncio.to_thread(run_ffmpeg_thumb)
        if result.returncode == 0 and await async_fs.path_exists(thumb_path):
            logger.info("Generated thumbnail", extra={"path": str(thumb_path)})
            return True
        logger.warning("Thumbnail generation failed", extra={"stderr": result.stderr})
    except Exception as e:
        logger.warning(
            "Could not generate thumbnail",
            extra={"error_type": type(e).__name__},
            exc_info=True,
        )

    return False


def format_file_size(size_bytes: int) -> str:
    """Format a byte count as B / KB / MB / GB / TB."""
    size = float(size_bytes)
    for unit in ["B", "KB", "MB", "GB"]:
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def format_duration(seconds: float) -> str:
    """Format seconds as `1h 2m 3s` / `2m 3s` / `3s`."""
    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    if minutes > 0:
        return f"{minutes}m {secs}s"
    return f"{secs}s"
