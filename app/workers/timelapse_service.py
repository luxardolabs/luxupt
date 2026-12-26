"""FFmpeg-based timelapse video generation with progress tracking and thumbnail extraction."""

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.models.scheduler_settings_model import SchedulerSettings


from app.core import config
from app.crud import job_crud, timelapse_crud
from app.db import maintenance as db_maintenance
from app.db.database import get_db_context
from app.services.core.capture_cleanup_core_service import CaptureCleanupCoreService
from app.utils import async_fs, ffmpeg
from app.utils.timezones import business_day

# Module logger
logger = logging.getLogger(__name__)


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


def _partial(output_path: Path) -> Path:
    """Where a video or its thumbnail is made before it takes its final name."""
    return output_path.with_name(f"{output_path.stem}.partial{output_path.suffix}")


class TimelapseService:
    """Service for creating time-lapse videos from captured images."""

    def __init__(self) -> None:
        # For web interface integration
        self._progress_callback: JobProgressCallback | None = None
        self._current_job_id: str | None = None

        # The source images the finished video no longer needs, one entry per range of a day:
        # (camera, interval, day, files, first timestamp, last timestamp)
        self._spent_images: list[tuple[str, int, date, list[Path], int, int]] = []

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

    def _find_image_files(
        self, images_path: Path, camera_safe_name: str
    ) -> tuple[list[Path], str]:
        """Find image files for a camera, checking PNG then JPG. Returns (files, format)."""
        files = list(images_path.glob(f"{camera_safe_name}_*.png"))
        if files:
            return files, "png"
        files = list(images_path.glob(f"{camera_safe_name}_*.jpg"))
        return files, "jpg"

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
        job's own fetch windows), are deleted by `delete_spent_images`.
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
        image_files, image_format = await asyncio.to_thread(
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
            },
        )

        # Create output directory
        await async_fs.path_mkdir(videos_path, parents=True, exist_ok=True)

        # Define output file
        output_filename = f"{camera_safe_name}_{year}{month}{day}_{interval}s.mp4"
        output_path = videos_path / output_filename

        if not recreate_existing:
            async with get_db_context(read_only=True) as db:
                recorded = await timelapse_crud.has_day_video(
                    db,
                    camera_safe_name=camera_safe_name,
                    day=target_date.date(),
                    interval=interval,
                )
            # A file without a record is one from before the records
            if recorded or await async_fs.path_exists(output_path):
                logger.debug(
                    "Timelapse already exists, skipping",
                    extra={"camera": camera_safe_name, "interval": interval},
                )
                return "exists"  # Distinct from None (no images) and True (created)

        # Encoded beside the final name: an encode that is cut off, fails or turns out corrupt
        # leaves neither a bad video under it nor a finished one deleted
        partial_path = _partial(output_path)
        success = await self._create_video(
            images_path,
            partial_path,
            camera_safe_name,
            interval,
            encoding_settings,
            image_format,
            job_id=job_id,
        )
        if success:
            await self._refuse_if_images_went(image_files, partial_path)
            self._unpublished = (partial_path, output_path)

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

    async def publish(self) -> str | None:
        """Give the checked video and its thumbnail their final names, over the ones they replace.

        Returns the thumbnail's path. A video is published without one that cannot be.
        """
        if self._unpublished:
            await async_fs.path_replace(*self._unpublished)
            self._unpublished = None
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

    async def delete_spent_images(self) -> None:
        """Delete the images the video was built from, once it is checked and recorded.

        Until then they are the only way to make it again.
        """
        while self._spent_images:
            await self._delete_encoded_frames(*self._spent_images.pop(0))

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
        them is in the video: files are only added to a day folder while it encodes, and
        ffmpeg reads after this list was taken. A frame outside the set (another format,
        another folder, one that landed during the encode) or outside the two timestamps
        is kept. The day's failed captures between them go too.
        """
        try:
            async with get_db_context() as db:
                cleanup_service = CaptureCleanupCoreService(db)
                result = await cleanup_service.delete_frames(
                    camera_safe_name=camera_safe_name,
                    interval=interval,
                    capture_date=capture_date,
                    frames=self._encoded_frames(image_files, camera_safe_name),
                    first_timestamp=first_timestamp,
                    last_timestamp=last_timestamp,
                )
                await db.commit()
                # Reclaim freed pages after bulk capture deletion
                if result["db_records_deleted"] > 0:
                    await db_maintenance.incremental_vacuum(db)
                logger.info(
                    "Cleanup after successful video creation",
                    extra={
                        "camera": camera_safe_name,
                        "interval": interval,
                        "db_records": result["db_records_deleted"],
                        "files_queued": result["files_to_clean"],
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
            multiple day directories. Caller is responsible for sorting the list chronologically.
        """

        start_time = time.time()
        concat_file: Path | None = None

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
            concat_file = output_path.with_suffix(".concat.txt")
            input_args = await ffmpeg.concat_input_args(
                concat_file, image_files, encoding_settings.frame_rate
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
                if progress_task is not None:
                    progress_task.cancel()
                if stderr_task is not None:
                    stderr_task.cancel()
                return await self._fail_video(
                    job_key,
                    output_path,
                    f"FFmpeg timed out after {encoding_settings.ffmpeg_timeout}s",
                )

            # Stop progress tracking and collect stderr
            if progress_task is not None:
                progress_task.cancel()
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
            # Concat file is a per-run side artifact; delete on any exit path.
            if concat_file is not None:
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

        Symlinks all images from each day's directory into a staging directory
        (filenames embed Unix timestamps so an alphabetical sort is chronological),
        then reuses _create_video unchanged. With keep_images off, each day's encoded
        frames, only those inside `delete_windows` when given, are deleted by
        `delete_spent_images`.

        Output filename: {camera}_{YYYYMMDD}_to_{YYYYMMDD}_{interval}s.mp4
        Output location: output/videos/{YYYY}/{MM}/{camera}/{interval}s/   (year/month from start_date)
        """

        # Collect frames from each day's directory
        all_frames: list[Path] = []
        frames_by_day: dict[date, list[Path]] = {}
        image_format: str | None = None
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
                files, fmt = await asyncio.to_thread(
                    self._find_image_files, day_dir, camera_safe_name
                )
                if files:
                    if image_format is None:
                        image_format = fmt
                    all_frames.extend(files)
                    frames_by_day[cur] = files
            cur += timedelta(days=1)
        listed_at = int(time.time())

        if not all_frames or image_format is None:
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
        all_frames.sort(key=lambda p: p.name)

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

        logger.info(
            "Encoding combined timelapse",
            extra={
                "camera": camera_safe_name,
                "interval": interval,
                "frames": len(all_frames),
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
            image_format=image_format,
            job_id=job_id,
            frame_files=all_frames,
        )
        if success:
            await self._refuse_if_images_went(all_frames, partial_path)
            self._unpublished = (partial_path, output_path)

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
