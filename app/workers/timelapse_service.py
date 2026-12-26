"""FFmpeg-based timelapse video generation with progress tracking and thumbnail extraction."""

import asyncio
import logging
import math
import os
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

if TYPE_CHECKING:
    from app.models.job_model import Job
    from app.models.scheduler_settings_model import SchedulerSettings
    from app.models.timelapse_model import Timelapse


from app.core import config
from app.crud import job_crud, timelapse_crud
from app.db import maintenance as db_maintenance
from app.db.database import get_db_context
from app.services.core.capture_cleanup_core_service import CaptureCleanupCoreService
from app.services.core.retention_core_service import VACUUM_PAGES
from app.utils import async_fs, ffmpeg
from app.utils.capture_files import delete_images, delete_thumbnails
from app.utils.timestamp_sets import pack_timestamps, unpack_timestamps
from app.utils.timezones import business_day

# Module logger
logger = logging.getLogger(__name__)

# A capture this recent may still be being written to its file.
SETTLING_SECONDS = 120
# How a JPG and a PNG begin.
_STARTS = (b"\xff\xd8\xff", b"\x89PN")
# How they end, with room for the padding some cameras add.
_ENDS = (b"\xff\xd9", b"IEND")
_END_BYTES = 4096
# The images a finished video no longer needs go this many at a time, each lot in a transaction of
# its own, and the write lock is free for this long between two.
DELETE_BATCH = 500
DELETE_PAUSE_SECONDS = 0.15


@dataclass
class EncodingSettings:
    """FFmpeg encoding settings loaded from database - no defaults, must come from DB."""

    frame_rate: int
    crf: int
    preset: str
    pixel_format: str
    ffmpeg_timeout: int

    @classmethod
    def from_scheduler_settings(cls, settings: SchedulerSettings) -> EncodingSettings:
        """Create from scheduler settings model."""
        return cls(
            frame_rate=settings.frame_rate,
            crf=settings.crf,
            preset=settings.preset,
            pixel_format=settings.pixel_format,
            ffmpeg_timeout=settings.ffmpeg_timeout,
        )


class JobProgressCallback(Protocol):
    """Protocol for job progress callback interface."""

    async def update_job_progress(
        self,
        job_id: str,
        progress: float,
        message: str,
        current_image: str | None = None,
    ) -> None:
        """Update job progress."""
        ...


class ProgressTracker:
    """Tracks video encoding progress and calculates ETA."""

    def __init__(
        self,
        total_frames: int,
        start_time: float,
        job_key: str,
        camera_safe_name: str,
        interval: int,
        service_instance: TimelapseService,
        image_files: list[Path] | None = None,
    ) -> None:
        self.total_frames = total_frames
        self.start_time = start_time
        self.job_key = job_key
        self.camera_safe_name = camera_safe_name
        self.interval = interval
        self.service_instance = service_instance
        self.last_update: float = 0
        # Sorted list of image files for thumbnail display
        self.image_files = sorted(image_files) if image_files else []

    async def update_progress(self, current_frame: int) -> None:
        """Update progress and calculate ETA."""
        now = time.time()

        # Calculate percentage with one decimal
        progress_percent = min(
            round((current_frame / self.total_frames) * 100, 1), 100.0
        )

        # Calculate ETA
        elapsed = now - self.start_time
        if current_frame > 0:
            frames_per_second = current_frame / elapsed
            remaining_frames = self.total_frames - current_frame
            eta_seconds = (
                remaining_frames / frames_per_second if frames_per_second > 0 else 0
            )
            eta_str = self._format_eta(eta_seconds)
        else:
            eta_str = "calculating..."

        # Throttle all progress updates (UI + DB) to the same interval
        should_update = now - self.last_update > config.PROGRESS_UPDATE_INTERVAL

        if should_update:
            message = f"Encoding: {progress_percent:.1f}% ({current_frame:,}/{self.total_frames:,} frames) • ETA: {eta_str}"

            # Get current image timestamp for thumbnail display
            # Filename format: CameraName_1234567890.jpg -> extract timestamp
            current_image = None
            if self.image_files and 0 <= current_frame < len(self.image_files):
                filename = self.image_files[
                    current_frame
                ].stem  # e.g., "Camera_Name_1234567890"
                # Extract timestamp (last part after underscore)
                parts = filename.rsplit("_", 1)
                if len(parts) == 2 and parts[1].isdigit():
                    current_image = parts[1]  # Just the timestamp

            # Update progress in the database (awaited, not fire-and-forget)
            await self.service_instance._update_progress(
                self.job_key,
                progress_percent,
                message,
                current_frame=current_frame,
                total_frames=self.total_frames,
                current_image=current_image,
            )

            # Debug log
            logger.debug(
                "Encoding progress",
                extra={
                    "camera": self.camera_safe_name,
                    "interval": self.interval,
                    "progress_msg": message,
                },
            )

            self.last_update = now

    def _format_eta(self, seconds: float) -> str:
        """Format ETA in human readable format."""
        if seconds < 60:
            return f"{int(seconds)}s"
        elif seconds < 3600:
            minutes = int(seconds / 60)
            return f"{minutes}m"
        else:
            hours = int(seconds / 3600)
            minutes = int((seconds % 3600) / 60)
            return f"{hours}h {minutes}m"


def _look_at(path: Path) -> tuple[int, bool] | None:
    """When an image was last written, and whether it goes on to its end.

    None for a file that is gone or does not begin as an image. One cut short still decodes, as a
    picture that is grey below.
    """
    try:
        with path.open("rb") as f:
            if f.read(8)[:3] not in _STARTS:
                return None
            stat = os.fstat(f.fileno())
            f.seek(max(0, stat.st_size - _END_BYTES))
            tail = f.read()
    # swallowed-exceptions: deleted since it was listed, so there is no image to use
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, any(end in tail for end in _ENDS)


def _is_there(path: Path, *, empty: bool = True) -> bool:
    """Whether a file exists, an empty one only if `empty`. A disk that cannot say raises: an
    answer of no loses a video."""
    try:
        size = path.stat().st_size
    except FileNotFoundError, NotADirectoryError:
        return False
    return empty or size > 0


def files_of_a_stopped_job(job: Job, recorded: set[str]) -> list[Path]:
    """What a job left in the video folder when its process was stopped.

    Its unfinished files, and the day's video it had just named when no record tells of it: the
    record and the job's end are one transaction, so this one's images are all still there.
    """
    folder = _video_folder(job.camera_safe_name, job.target_date, job.interval)
    day_video = _day_video_name(job.camera_safe_name, job.target_date, job.interval)
    stem = Path(day_video).stem
    own = f"_{job.job_id[:8]}"
    if not folder.is_dir() or job.started_at is None:
        return []
    left: list[Path] = []
    for path in folder.iterdir():
        name, _, rest = path.name.partition(".")
        name = name.removesuffix("_thumb")
        if name != stem and not name.endswith(own):
            continue
        if rest.startswith(("partial.", "concat")) or (
            f"{name}.mp4" not in recorded
            and path.stat().st_mtime > job.started_at.timestamp()
        ):
            left.append(path)
    return left


def _made_from_some_of(record: Timelapse, images: set[int]) -> bool:
    """Whether every image a video was made from is known and is one of these."""
    packed = record.image_timestamps
    made_from = unpack_timestamps(packed) if packed else set()
    return bool(made_from) and made_from <= images


def _video_folder(camera_safe_name: str, day: date, interval: int) -> Path:
    return config.VIDEO_OUTPUT_PATH / f"{day:%Y/%m}" / camera_safe_name / f"{interval}s"


def _day_video_name(camera_safe_name: str, day: date, interval: int) -> str:
    return f"{camera_safe_name}_{day:%Y%m%d}_{interval}s.mp4"


def _partial(output_path: Path) -> Path:
    """Where a video or its thumbnail is made before it takes its final name."""
    return output_path.with_name(f"{output_path.stem}.partial{output_path.suffix}")


def _delete_batches(
    frames: list[tuple[int, str]], first_timestamp: int, last_timestamp: int
) -> list[tuple[list[tuple[int, str]], int, int]]:
    """The frames in batches by time, each with the part of the timestamp range it answers for.

    The parts meet end to end, so together they are the whole range.
    """
    ordered = sorted(frames)
    batches: list[tuple[list[tuple[int, str]], int, int]] = []
    first = first_timestamp
    for start in range(0, max(len(ordered), 1), DELETE_BATCH):
        batch = ordered[start : start + DELETE_BATCH]
        more = start + DELETE_BATCH < len(ordered)
        last = batch[-1][0] if more else last_timestamp
        batches.append((batch, first, last))
        first = last + 1
    return batches


class TimelapseService:
    """Service for creating time-lapse videos from captured images."""

    def __init__(self) -> None:
        # For web interface integration
        self._progress_callback: JobProgressCallback | None = None
        self._current_job_id: str | None = None

        # The source images the finished video no longer needs, one entry per range of a day:
        # (camera, interval, day, files, first timestamp, last timestamp)
        self._spent_images: list[tuple[str, int, date, list[Path], int, int]] = []

        # How many images the video was made from, and how many of its days it leaves out
        self._encoded_images = 0
        self._left_out = 0

        # When each listed image was last written: one written again since is not in the video
        self._written: dict[Path, int] = {}
        self._whole: set[Path] = set()

        # Those images' timestamps, packed for the video's record
        self.image_timestamps: bytes | None = None

        # The video's final name, and the records it takes the place of
        self.output_path: Path | None = None
        self.replaced_records: list[int] = []
        self._found_videos: dict[Path, list[Timelapse]] = {}
        self._first_name = Path()

        # The encoded video and the name it gets once it is checked
        self._unpublished: tuple[Path, Path] | None = None

        # The same for its thumbnail
        self._unpublished_thumbnail: tuple[Path, Path] | None = None

        # Map job_key to job_id for scheduler-initiated jobs
        self._job_key_to_id: dict[str, str] = {}

        logger.info("Timelapse service initialized")

    def set_progress_callback(self, callback: JobProgressCallback, job_id: str) -> None:
        """Set progress callback for updates when called from web interface."""
        self._progress_callback = callback
        self._current_job_id = job_id

    def _find_image_files(self, images_path: Path, camera_safe_name: str) -> list[Path]:
        """A camera's images in a day folder: its PNGs, or its JPGs when it has none.

        A file that is no image is left out: ffmpeg can end its input there and report success. So
        is a capture too recent to be sure it is written. What is left out is counted, is not in
        the video, and so is not deleted.
        """
        settled = time.time() - SETTLING_SECONDS
        usable: list[Path] = []
        listed = 0
        for extension in ("png", "jpg"):
            files = list(images_path.glob(f"{camera_safe_name}_*.{extension}"))
            listed += len(files)
            if usable:
                break
            recent = {
                path
                for timestamp, path in self._encoded_frames(files, camera_safe_name)
                if timestamp > settled
            }
            for path in files:
                seen = None if str(path) in recent else _look_at(path)
                if seen:
                    usable.append(path)
                    self._written[path], whole = seen
                    if whole:
                        self._whole.add(path)
        self._left_out += listed - len(usable)
        return usable

    async def _create_timelapse_for_camera_interval(
        self,
        camera_safe_name: str,
        interval: int,
        target_date: datetime,
        keep_images: bool,
        encoding_settings: EncodingSettings,
        job_id: str | None = None,
        recreate_existing: bool = False,
        delete_windows: list[tuple[datetime, datetime]] | None = None,
    ) -> bool | str | None:
        """Create a time-lapse video for a specific camera and interval.

        Concurrency is controlled by JobProcessor._semaphore — callers must
        acquire that semaphore before invoking this method. With keep_images off, the
        frames it encoded, only those inside `delete_windows` when given (a historical
        job's own fetch windows), are deleted by `delete_spent_images`. A video that may be the
        only copy of its images is never replaced: this one is then made beside it.
        """
        year = target_date.strftime("%Y")
        month = target_date.strftime("%m")
        day = target_date.strftime("%d")

        # Define paths
        images_path = (
            config.IMAGE_OUTPUT_PATH
            / camera_safe_name
            / f"{interval}s"
            / year
            / month
            / day
        )
        videos_path = (
            config.VIDEO_OUTPUT_PATH / year / month / camera_safe_name / f"{interval}s"
        )

        if not recreate_existing:
            self.output_path = await self.find_day_video(
                camera_safe_name, target_date.date(), interval
            )
            if self.output_path:
                logger.debug(
                    "Timelapse already exists, skipping",
                    extra={"camera": camera_safe_name, "interval": interval},
                )
                return "exists"  # Distinct from None (no images) and True (created)

        # Check if images directory exists and has images
        if not await async_fs.path_exists(images_path):
            logger.debug(
                "No images directory",
                extra={
                    "camera": camera_safe_name,
                    "interval": interval,
                    "date": target_date.strftime("%Y-%m-%d"),
                },
            )
            return None

        # Find image files - check both png (RTSP) and jpg (API) formats in one thread dispatch
        image_files = await asyncio.to_thread(
            self._find_image_files, images_path, camera_safe_name
        )
        listed_at = int(time.time())
        if not image_files:
            logger.debug(
                "No images found",
                extra={
                    "camera": camera_safe_name,
                    "interval": interval,
                    "date": target_date.strftime("%Y-%m-%d"),
                },
            )
            return None

        logger.info(
            "Creating timelapse",
            extra={
                "camera": camera_safe_name,
                "interval": interval,
                "image_count": len(image_files),
                "left_out": self._left_out,
            },
        )

        # Create output directory
        await async_fs.path_mkdir(videos_path, parents=True, exist_ok=True)

        output_path = await self._choose_day_video(
            camera_safe_name, target_date.date(), interval, image_files
        )
        self.output_path = output_path

        # Encoded beside the final name: an encode that is cut off, fails or turns out corrupt
        # leaves neither a bad video under it nor a finished one deleted
        partial_path = _partial(output_path)
        success = await self._create_video(
            images_path,
            partial_path,
            camera_safe_name,
            interval,
            encoding_settings,
            image_files[0].suffix[1:],
            job_id=job_id,
            # A folder still being added to is read by name, or the video could have more images
            # than were listed and hide that one of those is missing from it
            frame_files=sorted(image_files)
            if self._left_out or target_date.date() >= business_day()
            else None,
        )
        if success:
            await self._refuse_if_images_went(image_files, partial_path)
            self._unpublished = (partial_path, output_path)
            self._encoded_images = len(image_files)
            self.image_timestamps = pack_timestamps(
                self._whole_images(image_files, camera_safe_name)
            )

        if success and not keep_images:
            capture_date = target_date.date()
            for first_timestamp, last_timestamp in self._delete_ranges(
                listed_at, delete_windows, capture_date
            ):
                self._spent_images.append(
                    (
                        camera_safe_name,
                        interval,
                        capture_date,
                        image_files,
                        first_timestamp,
                        last_timestamp,
                    )
                )

        return success

    async def _day_videos(
        self, camera_safe_name: str, day: date, interval: int
    ) -> tuple[dict[Path, list[Timelapse]], dict[Path, list[Timelapse]]]:
        """A day's videos in the video folder, and those that are not there, by where they belong.

        Each comes with its records: none for a file from before the records. A record is looked
        for in today's video folder, which may have been moved since. An empty file is no video.
        """
        async with get_db_context(read_only=True) as db:
            records = await timelapse_crud.get_day_videos(
                db, camera_safe_name=camera_safe_name, day=day, interval=interval
            )
        folder = _video_folder(camera_safe_name, day, interval)
        by_path: dict[Path, list[Timelapse]] = {
            folder / _day_video_name(camera_safe_name, day, interval): []
        }
        for record in records:
            name = record.file_name or Path(record.file_path or "").name
            if name:
                by_path.setdefault(folder / name, []).append(record)
        found: dict[Path, list[Timelapse]] = {}
        away: dict[Path, list[Timelapse]] = {}
        for path, its_records in by_path.items():
            there = await asyncio.to_thread(_is_there, path, empty=False)
            (found if there else away)[path] = its_records
        return found, away

    async def find_day_video(
        self, camera_safe_name: str, day: date, interval: int
    ) -> Path | None:
        """A day's video in the video folder, if it has one."""
        found, _ = await self._day_videos(camera_safe_name, day, interval)
        return next(iter(found), None)

    async def _choose_day_video(
        self, camera_safe_name: str, day: date, interval: int, image_files: list[Path]
    ) -> Path:
        """The name for a day's new video: of the video it replaces, or one of its own.

        A video is replaced only by one made from all of its images and maybe more. Whatever
        deleted some of them since, it may be their only copy, and so may one whose images are not
        known. A name whose file is still in an earlier video folder is taken too.
        """
        images = self._whole_images(image_files, camera_safe_name)
        found, away = await self._day_videos(camera_safe_name, day, interval)
        folder = _video_folder(camera_safe_name, day, interval)
        self._found_videos = found
        self._first_name = folder / _day_video_name(camera_safe_name, day, interval)
        for path, records in found.items():
            if records and all(
                _made_from_some_of(record, images) for record in records
            ):
                self.replaced_records = [record.id for record in records]
                return path
        path = self._first_name
        taken = path in found
        for record in away.get(path, []):
            stored = record.file_path
            taken = taken or bool(
                stored and await asyncio.to_thread(_is_there, Path(stored))
            )
        if taken:
            return self._own_name(path)
        self.replaced_records = [record.id for record in away[path]]
        return path

    def _whole_images(self, image_files: list[Path], camera_safe_name: str) -> set[int]:
        """The timestamps of the images that go on to their end.

        All of them when none seems to: the camera then ends its files another way.
        """
        whole = [path for path in image_files if path in self._whole] or image_files
        return {
            timestamp for timestamp, _ in self._encoded_frames(whole, camera_safe_name)
        }

    def _own_name(self, path: Path) -> Path:
        """A day video's name with the job's id in it, which no other video has."""
        made_by = (self._current_job_id or uuid4().hex)[:8]
        return path.with_name(f"{path.stem}_{made_by}{path.suffix}")

    def name_once_counted(self, output_path: Path, frame_count: int) -> Path:
        """The video's name once its frames are counted.

        One that lacks images takes the place of no other, since which it lacks is not known, but
        for an earlier one of the very same images that lacked as many.
        """
        if not self._unpublished or frame_count >= self._encoded_images:
            return output_path
        if not self._found_videos:
            return output_path
        self.replaced_records = []
        output_path = self._own_name(self._first_name)
        for path, records in self._found_videos.items():
            if records and all(
                record.image_timestamps == self.image_timestamps
                and record.frame_count == frame_count
                for record in records
            ):
                output_path = path
                self.replaced_records = [record.id for record in records]
        self._unpublished = (self._unpublished[0], output_path)
        self.output_path = output_path
        return output_path

    def note_missing_images(self, frame_count: int, *, expected: int = 0) -> str | None:
        """What to say of a video that lacks images; None when it has all of them.

        ffmpeg skips an image it cannot read and reports success. The images are then kept: which
        of them the video lacks is not known. `expected` is how many the job was asked for.
        """
        notes: list[str] = []
        if frame_count < self._encoded_images:
            notes.append(
                f"The video has {frame_count:,} of {self._encoded_images:,} images."
                if frame_count
                else "The video's images could not be counted."
            )
            if self._spent_images:
                notes.append("The images were kept.")
            self._spent_images.clear()
        if self._left_out:
            notes.append(
                f"Left out and kept: {self._left_out:,} images that are damaged, still being "
                "written, or JPGs of a day that has PNGs."
            )
        if self._encoded_images + self._left_out < expected:
            notes.append(
                f"There were {expected:,} images when it was asked for; the others were "
                "deleted before it was made."
            )
        return " ".join(notes) or None

    def _not_written_since(
        self, frames: list[tuple[int, str]]
    ) -> list[tuple[int, str]]:
        """The frames whose files are as they were when they were listed.

        One fetched again since is a new image, which this video does not have.
        """
        same: list[tuple[int, str]] = []
        for timestamp, file_path in frames:
            path = Path(file_path)
            try:
                written = path.stat().st_mtime_ns
            # swallowed-exceptions: its file is gone already, so only its row is left to delete
            except FileNotFoundError:
                same.append((timestamp, file_path))
                continue
            if written == self._written.get(path):
                same.append((timestamp, file_path))
        return same

    async def _refuse_if_images_went(
        self, image_files: list[Path], partial_path: Path
    ) -> None:
        """Raise when an image was deleted during the encode, by another job or by its age.

        ffmpeg ends its input at the first missing file and reports success, so the video would be
        short, and every listed image would then be deleted as if the video had it.
        """

        def count_missing() -> int:
            present: set[Path] = set()
            for folder in {path.parent for path in image_files}:
                if folder.is_dir():
                    present.update(folder.iterdir())
            return len(set(image_files) - present)

        missing = await asyncio.to_thread(count_missing)
        if missing:
            await async_fs.path_unlink(partial_path, missing_ok=True)
            raise RuntimeError(
                f"{missing} of {len(image_files)} images were deleted while the video was being "
                "made, so it was not kept. The other images are still there."
            )

    @staticmethod
    def _delete_ranges(
        listed_at: int,
        delete_windows: list[tuple[datetime, datetime]] | None,
        day: date,
    ) -> list[tuple[int, int]]:
        """The timestamp ranges one day folder's cleanup owns, each inclusive.

        Without windows that is the whole day up to when its frames were listed. With a
        historical job's [start, end) fetch windows, it is each window touching that day.
        """
        if delete_windows is None:
            return [(0, listed_at)]
        ranges: list[tuple[int, int]] = []
        for start_at, end_at in delete_windows:
            if (
                business_day(start_at)
                <= day
                <= business_day(end_at - timedelta(seconds=1))
            ):
                first = int(start_at.timestamp())
                last = min(math.ceil(end_at.timestamp()) - 1, listed_at)
                if first <= last:
                    ranges.append((first, last))
        return ranges

    @staticmethod
    def _encoded_frames(
        image_files: list[Path], camera_safe_name: str
    ) -> list[tuple[int, str]]:
        """(timestamp, file_path) of each `{camera_safe_name}_{timestamp}.{ext}` frame."""
        prefix = f"{camera_safe_name}_"
        frames: list[tuple[int, str]] = []
        for path in image_files:
            digits = path.stem.removeprefix(prefix)
            if path.stem.startswith(prefix) and digits.isascii() and digits.isdigit():
                frames.append((int(digits), str(path)))
        return frames

    def video_to_check(self, output_path: Path) -> Path:
        """The file to check before it is published: the new encode, or the video there was."""
        return self._unpublished[0] if self._unpublished else output_path

    async def make_thumbnail(
        self, output_path: Path, duration_seconds: float, probe_timeout: int
    ) -> None:
        """Make the checked video's thumbnail, to be published with it."""
        thumb_path = output_path.with_name(f"{output_path.stem}_thumb.jpg")
        partial_path = _partial(thumb_path)
        if await ffmpeg.generate_thumbnail(
            self.video_to_check(output_path),
            partial_path,
            duration_seconds,
            probe_timeout,
        ):
            self._unpublished_thumbnail = (partial_path, thumb_path)

    async def secure(self) -> None:
        """Have the new video's contents on the disk, before anything waits for the database."""
        if self._unpublished:
            await async_fs.write_through(self._unpublished[0])

    async def publish(self) -> str | None:
        """Give the checked video and its thumbnail their final names, over the ones they replace.

        Returns the thumbnail's path. A video is published without one that cannot be. The video's
        name is on the disk when this returns, and `secure` put its contents there: its images are
        deleted next, and a power cut must not leave neither.
        """
        if self._unpublished:
            await async_fs.path_replace(*self._unpublished)
            folder = self._unpublished[1].parent
            self._unpublished = None
            for path in (folder, *folder.parents):
                if path.is_relative_to(config.VIDEO_OUTPUT_PATH):
                    await async_fs.write_through(path)
        if not self._unpublished_thumbnail:
            return None
        partial_path, thumb_path = self._unpublished_thumbnail
        self._unpublished_thumbnail = None
        try:
            await async_fs.path_replace(partial_path, thumb_path)
        except OSError as error:
            logger.warning(
                "Could not publish the thumbnail",
                extra={
                    "path": str(thumb_path),
                    "error_type": type(error).__name__,
                },
                exc_info=True,
            )
            return None
        return str(thumb_path)

    async def discard(self) -> None:
        """Delete what a cancelled job made; the video there was stays."""
        for unpublished in (self._unpublished, self._unpublished_thumbnail):
            if unpublished:
                await async_fs.path_unlink(unpublished[0], missing_ok=True)
        self._unpublished = self._unpublished_thumbnail = None

    async def delete_spent_images(
        self, day_lock: Callable[[date], asyncio.Lock] | None = None
    ) -> None:
        """Delete the images the video was built from, once it is checked and recorded.

        Until then they are the only way to make it again. With `day_lock`, each day's images go
        while it is held, so a job making that day's own video has all of them or none.
        """
        while self._spent_images:
            spent = self._spent_images.pop(0)
            async with day_lock(spent[2]) if day_lock else nullcontext():
                await self._delete_encoded_frames(*spent)

    async def _delete_encoded_frames(
        self,
        camera_safe_name: str,
        interval: int,
        capture_date: date,
        image_files: list[Path],
        first_timestamp: int,
        last_timestamp: int,
    ) -> None:
        """Delete the frames a finished video was built from: rows, images and thumbnails.

        `image_files` is one day folder's set, found before the encode, and every one of
        them is in the video. A frame outside the set (another format, another folder, one that
        landed during the encode) or outside the two timestamps is kept. The day's failed
        captures between them go too.

        Each batch is a transaction of its own, its images deleted once it is committed, and other
        writers get the database between two. Stopped in between, it leaves whole captures.
        """
        frames = [
            frame
            for frame in self._encoded_frames(image_files, camera_safe_name)
            if first_timestamp <= frame[0] <= last_timestamp
        ]
        deleted: list[dict[str, Any]] = []
        records = 0
        try:
            for batch, first, last in _delete_batches(
                frames, first_timestamp, last_timestamp
            ):
                batch = await asyncio.to_thread(self._not_written_since, batch)
                async with get_db_context() as db:
                    count, captures = await CaptureCleanupCoreService(db).delete_frames(
                        camera_safe_name=camera_safe_name,
                        interval=interval,
                        capture_date=capture_date,
                        frames=batch,
                        first_timestamp=first,
                        last_timestamp=last,
                    )
                    await db.commit()
                    # Reclaim freed pages after bulk capture deletion
                    if count:
                        await db_maintenance.incremental_vacuum(db, VACUUM_PAGES)
                records += count
                deleted.extend(captures)
                await asyncio.to_thread(delete_images, captures)
                if last < last_timestamp:
                    await asyncio.sleep(DELETE_PAUSE_SECONDS)
            logger.info(
                "Cleanup after successful video creation",
                extra={
                    "camera": camera_safe_name,
                    "interval": interval,
                    "db_records": records,
                    "files": len(deleted),
                },
            )
        except Exception as e:
            logger.exception(
                "Failed to cleanup after video creation",
                extra={
                    "camera": camera_safe_name,
                    "interval": interval,
                    "error_type": type(e).__name__,
                },
            )
        finally:
            await asyncio.to_thread(delete_thumbnails, deleted)

    async def _create_video(
        self,
        images_path: Path,
        output_path: Path,
        camera_safe_name: str,
        interval: int,
        encoding_settings: EncodingSettings,
        image_format: str = "png",
        job_id: str | None = None,
        frame_files: list[Path] | None = None,
    ) -> bool:
        """Create a video using FFmpeg with progress tracking - uses database encoding settings.

        Two input modes:
          - default (frame_files=None): glob `{camera_safe_name}_*.{image_format}` under `images_path`.
            Used by live_daily and single-day historical jobs.
          - explicit list (frame_files=[...]): writes an ffconcat file next to the output and
            uses `-f concat -safe 0 -i`. Used for combined-range jobs whose frames live across
            multiple day directories, and for a day folder with images to leave out. Caller is responsible for sorting the list chronologically.
        """

        start_time = time.time()
        concat_files: list[Path] = []

        # Generate job_key and register mapping if job_id provided
        job_key = f"{camera_safe_name}_{interval}s_{int(time.time())}"
        if job_id:
            self._job_key_to_id[job_key] = job_id

        # Resolve image list
        if frame_files is not None:
            image_files = frame_files
        else:
            image_files = await asyncio.to_thread(
                lambda: sorted(images_path.glob(f"{camera_safe_name}_*.{image_format}"))
            )
        total_frames = len(image_files)

        if total_frames == 0:
            logger.error(
                "No images found",
                extra={"camera": camera_safe_name, "interval": interval},
            )
            return False

        # Estimate video duration for better progress tracking
        estimated_video_seconds = total_frames / encoding_settings.frame_rate

        # Input: the concat demuxer for an explicit frame list, a glob otherwise
        if frame_files is not None:
            runs = ffmpeg.format_runs(image_files)
            concat_files = [
                output_path.with_suffix(f".concat{number}.txt")
                for number in range(len(runs))
            ]
            input_args = await ffmpeg.concat_input_args(
                list(zip(concat_files, runs, strict=True)),
                encoding_settings.frame_rate,
                pixel_format=encoding_settings.pixel_format,
            )
        else:
            input_args = ffmpeg.glob_input_args(
                str(images_path / f"{camera_safe_name}_*.{image_format}"),
                encoding_settings.frame_rate,
            )

        ffmpeg_command = ffmpeg.encode_command(
            input_args,
            output_path,
            crf=encoding_settings.crf,
            preset=encoding_settings.preset,
            pixel_format=encoding_settings.pixel_format,
        )

        logger.info(
            "Starting timelapse encoding",
            extra={
                "camera": camera_safe_name,
                "interval": interval,
                "total_frames": total_frames,
                "estimated_video_seconds": round(estimated_video_seconds, 1),
            },
        )

        # Initial status
        await self._update_progress(
            job_key, 0, f"Starting encoding of {total_frames} frames..."
        )

        try:
            # Start FFmpeg process
            process = await asyncio.create_subprocess_exec(
                *ffmpeg_command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            # Store PID in database for process management (killing on cancel)
            await self._store_process_pid(job_key, process.pid)
            await ffmpeg.end_before_the_app(process.pid)

            # Track progress in background (pass sorted image files for thumbnail display)
            progress_tracker = ProgressTracker(
                total_frames,
                start_time,
                job_key,
                camera_safe_name,
                interval,
                self,
                image_files=image_files,
            )

            # Start progress tracker (reads stdout) and stderr drain concurrently
            # Both pipes MUST be read during encoding to prevent pipe buffer deadlock
            progress_task: asyncio.Task[None] | None = None
            stderr_task: asyncio.Task[str] | None = None
            if process.stdout is not None:
                progress_task = asyncio.create_task(
                    ffmpeg.read_progress(
                        process.stdout, progress_tracker.update_progress
                    )
                )
            if process.stderr is not None:
                stderr_task = asyncio.create_task(ffmpeg.drain_stderr(process.stderr))

            # Wait for process completion with timeout
            try:
                returncode = await asyncio.wait_for(
                    process.wait(), timeout=encoding_settings.ffmpeg_timeout
                )
            except TimeoutError:
                # FFmpeg hung - kill the process
                logger.exception(
                    "FFmpeg timeout - killing process",
                    extra={
                        "camera": camera_safe_name,
                        "interval": interval,
                        "timeout_seconds": encoding_settings.ffmpeg_timeout,
                    },
                )
                process.kill()
                await process.wait()  # Clean up zombie process
                await asyncio.gather(*filter(None, (progress_task, stderr_task)))
                return await self._fail_video(
                    job_key,
                    output_path,
                    f"FFmpeg timed out after {encoding_settings.ffmpeg_timeout}s",
                )

            # Both pipes are at their end now. A progress write under way is let finish: cancelled,
            # it would leave its database connection open
            if progress_task is not None:
                await progress_task
            stderr = ""
            if stderr_task is not None:
                stderr = await stderr_task

            end_time = time.time()
            duration_seconds = end_time - start_time

            if returncode == 0:
                # Verify output file
                exists, file_size = await async_fs.file_exists_and_size(
                    str(output_path)
                )
                if exists:
                    formatted_size = ffmpeg.format_file_size(file_size)

                    # Success!
                    await self._update_progress(
                        job_key, 100, f"Video completed ({formatted_size})"
                    )

                    logger.info(
                        "Timelapse completed",
                        extra={
                            "camera": camera_safe_name,
                            "interval": interval,
                            "duration": ffmpeg.format_duration(duration_seconds),
                            "file_size": formatted_size,
                        },
                    )
                    await self._clear_process_pid(job_key)  # Clear PID on success
                    self._job_key_to_id.pop(job_key, None)  # Cleanup mapping
                    return True
                return await self._fail_video(
                    job_key, output_path, "Output file not created or empty"
                )
            else:
                logger.debug(
                    "FFmpeg timelapse full stderr",
                    extra={
                        "camera": camera_safe_name,
                        "interval": interval,
                        "stderr": stderr or "",
                    },
                )
                if not stderr or not stderr.strip():
                    error_msg = (
                        "FFmpeg process killed (no output) — likely out of memory. "
                        "Check container/host memory limits."
                    )
                else:
                    error_msg = stderr[:500]
                logger.error(
                    "FFmpeg failed",
                    extra={
                        "camera": camera_safe_name,
                        "interval": interval,
                        "error": error_msg,
                    },
                )
                return await self._fail_video(job_key, output_path, error_msg)

        except Exception as e:
            logger.exception(
                "Error creating video",
                extra={
                    "camera": camera_safe_name,
                    "interval": interval,
                    "error_type": type(e).__name__,
                },
            )
            return await self._fail_video(
                job_key, output_path, f"Video creation error: {str(e)}"
            )
        finally:
            # The lists are a side artifact of the encode; delete them on any exit path.
            for concat_file in concat_files:
                try:
                    await async_fs.path_unlink(concat_file, missing_ok=True)
                except OSError as unlink_error:
                    logger.warning(
                        "Could not delete concat file",
                        extra={
                            "path": str(concat_file),
                            "error_type": type(unlink_error).__name__,
                        },
                        exc_info=True,
                    )

    async def _fail_video(
        self, job_key: str, output_path: Path, error_msg: str
    ) -> bool:
        """End a failed encode: report -1 progress, drop the partial file, release the job.

        Returns False so a failure path can ``return await self._fail_video(...)``.
        """
        await self._update_progress(job_key, -1, error_msg)  # -1 indicates failure
        await async_fs.path_unlink(output_path, missing_ok=True)
        await self._clear_process_pid(job_key)
        self._job_key_to_id.pop(job_key, None)
        return False

    async def create_combined_timelapse_for_range(
        self,
        camera_safe_name: str,
        interval: int,
        start_date: date,
        end_date: date,
        keep_images: bool,
        encoding_settings: EncodingSettings,
        job_id: str | None = None,
        delete_windows: list[tuple[datetime, datetime]] | None = None,
    ) -> bool | str | None:
        """Assemble ONE timelapse MP4 spanning multiple day directories.

        The images of every day folder are listed in time order (the file names embed Unix
        timestamps), whatever their format, and encoded from that list. With keep_images off, each day's encoded
        frames, only those inside `delete_windows` when given, are deleted by
        `delete_spent_images`.

        Output filename: {camera}_{YYYYMMDD}_to_{YYYYMMDD}_{interval}s.mp4
        Output location: output/videos/{YYYY}/{MM}/{camera}/{interval}s/   (year/month from start_date)
        """

        # Collect frames from each day's directory
        all_frames: list[Path] = []
        frames_by_day: dict[date, list[Path]] = {}
        cur = start_date
        while cur <= end_date:
            day_dir = (
                config.IMAGE_OUTPUT_PATH
                / camera_safe_name
                / f"{interval}s"
                / cur.strftime("%Y")
                / cur.strftime("%m")
                / cur.strftime("%d")
            )
            if await async_fs.path_exists(day_dir):
                files = await asyncio.to_thread(
                    self._find_image_files, day_dir, camera_safe_name
                )
                if files:
                    all_frames.extend(files)
                    frames_by_day[cur] = files
            cur += timedelta(days=1)
        listed_at = int(time.time())

        if not all_frames:
            logger.info(
                "Combined timelapse: no frames found in range",
                extra={
                    "camera": camera_safe_name,
                    "interval": interval,
                    "start": start_date.isoformat(),
                    "end": end_date.isoformat(),
                },
            )
            return None

        # Sort by filename (embeds unix timestamp → chronological)
        all_frames.sort(key=lambda p: p.stem)

        year = start_date.strftime("%Y")
        month = start_date.strftime("%m")
        videos_path = (
            config.VIDEO_OUTPUT_PATH / year / month / camera_safe_name / f"{interval}s"
        )
        await async_fs.path_mkdir(videos_path, parents=True, exist_ok=True)

        range_label = (
            f"{start_date.strftime('%Y%m%d')}_to_{end_date.strftime('%Y%m%d')}"
        )
        # Job-id suffix prevents concurrent ffmpeg processes from writing to the same file
        # if a duplicate job slips through the upfront check.
        job_short = job_id[:8] if job_id else "x"
        output_filename = (
            f"{camera_safe_name}_{range_label}_{interval}s_{job_short}.mp4"
        )
        output_path = videos_path / output_filename
        self.output_path = output_path

        logger.info(
            "Encoding combined timelapse",
            extra={
                "camera": camera_safe_name,
                "interval": interval,
                "frames": len(all_frames),
                "left_out": self._left_out,
                "start": start_date.isoformat(),
                "end": end_date.isoformat(),
                "output": str(output_path),
            },
        )

        partial_path = _partial(output_path)
        # Pass the sorted file list directly — _create_video writes an ffconcat file
        # and feeds it to ffmpeg via the concat demuxer. No staging dir, no symlinks.
        success = await self._create_video(
            images_path=videos_path,  # unused when frame_files is provided, but type expects it
            output_path=partial_path,
            camera_safe_name=camera_safe_name,
            interval=interval,
            encoding_settings=encoding_settings,
            job_id=job_id,
            frame_files=all_frames,
        )
        if success:
            await self._refuse_if_images_went(all_frames, partial_path)
            self._unpublished = (partial_path, output_path)
            self._encoded_images = len(all_frames)

        if success and not keep_images:
            # Every day of the range, frames or not: a day whose fetch failed still has
            # its failed captures to delete.
            day = start_date
            while day <= end_date:
                for first_timestamp, last_timestamp in self._delete_ranges(
                    listed_at, delete_windows, day
                ):
                    self._spent_images.append(
                        (
                            camera_safe_name,
                            interval,
                            day,
                            frames_by_day.get(day, []),
                            first_timestamp,
                            last_timestamp,
                        )
                    )
                day += timedelta(days=1)

        return success

    async def _update_progress(
        self,
        job_key: str,
        progress: float,
        message: str,
        current_frame: int | None = None,
        total_frames: int | None = None,
        current_image: str | None = None,
    ) -> None:
        """Update job progress in the database via the progress callback.

        Writes are awaited directly (not fire-and-forget) so they don't pile up
        and exhaust the connection pool. The caller throttles calls to every
        PROGRESS_UPDATE_INTERVAL seconds, so SQLite contention is negligible.
        """
        if (
            hasattr(self, "_progress_callback")
            and self._progress_callback
            and hasattr(self, "_current_job_id")
            and self._current_job_id
        ):
            try:
                await self._progress_callback.update_job_progress(
                    self._current_job_id, progress, message, current_image
                )
            except Exception as e:
                logger.exception(
                    "Failed to update job progress",
                    extra={"error_type": type(e).__name__},
                )

    async def _store_process_pid(self, job_key: str, pid: int | None) -> None:
        """Store the FFmpeg process PID in the database for process management."""
        if pid is None:
            return

        # Get job_id from web-initiated job or scheduler-initiated job
        job_id = self._current_job_id or self._job_key_to_id.get(job_key)
        if not job_id:
            return

        try:
            async with get_db_context() as db:
                await job_crud.update_pid(db, job_id, pid)
                await db.commit()
            logger.debug("Stored FFmpeg PID", extra={"job_id": job_id, "pid": pid})
        except Exception as e:
            logger.warning(
                "Failed to store FFmpeg PID",
                extra={"job_id": job_id, "error_type": type(e).__name__},
                exc_info=True,
            )

    async def _clear_process_pid(self, job_key: str) -> None:
        """Clear the FFmpeg process PID from the database after completion."""
        job_id = self._current_job_id or self._job_key_to_id.get(job_key)
        if not job_id:
            return

        try:
            async with get_db_context() as db:
                await job_crud.clear_pid(db, job_id)
                await db.commit()
        except Exception as e:
            logger.warning(
                "Failed to clear FFmpeg PID",
                extra={"job_id": job_id, "error_type": type(e).__name__},
                exc_info=True,
            )
