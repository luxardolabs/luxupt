"""
Health check service.

Provides comprehensive health checks for the application.
"""

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud import camera_crud, job_crud, scheduler_settings_crud
from app.db import maintenance as db_maintenance
from app.models.enum_model import HealthStatus
from app.schemas.health_schema import (
    HealthCheckResult,
    HealthReport,
    LivenessReport,
    ReadinessReport,
)
from app.services.core.retention_core_service import RetentionCoreService
from app.utils.error_text import shown_error
from app.utils.nightly_schedule import day_made_by, due_runs

logger = logging.getLogger(__name__)

# A nightly timelapse still not made this long after it was due is reported.
NIGHTLY_GRACE = timedelta(hours=1)


class HealthCoreService:
    """Service for performing health checks."""

    def __init__(
        self,
        services_running: dict[str, bool] | None = None,
        start_time: datetime | None = None,
    ):
        self.services_running = services_running
        self.start_time = start_time or datetime.now(UTC)

    async def check_database(self, db: AsyncSession) -> dict[str, Any]:
        """Check database connectivity."""
        try:
            # Simple query to verify database is accessible
            await db_maintenance.ping(db)

            return {
                "status": HealthStatus.HEALTHY,
                "message": "Database connected",
            }
        except Exception as e:
            logger.exception(
                "Database health check failed", extra={"error_type": type(e).__name__}
            )
            return {
                "status": HealthStatus.UNHEALTHY,
                "message": f"Database error: {shown_error(e)}",
            }

    async def check_cameras(self, db: AsyncSession) -> dict[str, Any]:
        """Report the cameras as the capture worker last stored them.

        Protect is never asked: a monitor polls this without a login, and a console that does not
        answer would hold it up.
        """
        try:
            counts = await camera_crud.count_by_state(db)
        except Exception as e:
            logger.exception(
                "Camera health check failed", extra={"error_type": type(e).__name__}
            )
            return {
                "status": HealthStatus.UNHEALTHY,
                "message": "Camera manager error",
            }
        if counts.total == 0:
            status, message = HealthStatus.DEGRADED, "No cameras discovered"
        elif counts.connected == 0:
            status, message = HealthStatus.DEGRADED, "No cameras connected"
        else:
            status, message = HealthStatus.HEALTHY, "Camera manager operational"
        return {
            "status": status,
            "message": message,
            "cameras_total": counts.total,
            "cameras_connected": counts.connected,
        }

    def check_storage(self) -> dict[str, Any]:
        """Check storage availability."""
        issues = []

        for path_name, path in [
            ("images", config.IMAGE_OUTPUT_PATH),
            ("videos", config.VIDEO_OUTPUT_PATH),
        ]:
            if not path.exists():
                issues.append(f"{path_name} path does not exist")
                continue

            if not os.access(path, os.W_OK):
                issues.append(f"{path_name} path is not writable")

        if issues:
            return {
                "status": HealthStatus.UNHEALTHY,
                "message": "; ".join(issues),
            }

        return {
            "status": HealthStatus.HEALTHY,
            "message": "Storage accessible",
        }

    def check_services(self) -> dict[str, Any]:
        """Check that the background services are running."""
        if self.services_running is None:
            return {
                "status": HealthStatus.DEGRADED,
                "message": "Background services not started",
            }
        ended = [name for name, up in self.services_running.items() if not up]
        return {
            "status": HealthStatus.DEGRADED if ended else HealthStatus.HEALTHY,
            "message": f"Stopped, starting again: {', '.join(ended)}"
            if ended
            else "All services running",
            "services": self.services_running | {"web": True},
        }

    async def check_nightly_timelapse(self, db: AsyncSession) -> dict[str, Any]:
        """Check that every night's timelapse has been made.

        One late night is fine while its jobs run. With a second one due, the first has been
        waiting for a day, whatever its jobs say.
        """
        try:
            settings = await scheduler_settings_crud.get_settings(db)
            now = datetime.now(UTC)
            waiting = (
                due_runs(settings.run_time, settings.settled_until or now, now)
                if settings.enabled
                else []
            )
            late = [run for run in waiting if now - run > NIGHTLY_GRACE]
            working = len(late) == 1 and await job_crud.get_active(db)
        except Exception as e:
            logger.exception(
                "Nightly timelapse health check failed",
                extra={"error_type": type(e).__name__},
            )
            return {
                "status": HealthStatus.UNHEALTHY,
                "message": f"Database error: {shown_error(e)}",
            }
        if late and not working:
            return {
                "status": HealthStatus.DEGRADED,
                "message": "Nightly timelapses not made, starting with the one for "
                f"{day_made_by(late[0], settings.days_ago)}",
                "nights_missed": len(late),
            }
        return {
            "status": HealthStatus.HEALTHY,
            "message": "Nightly timelapses up to date"
            if settings.enabled
            else "The nightly timelapse is turned off",
            "nights_missed": 0,
        }

    async def check_database_size(self, db: AsyncSession) -> dict[str, Any]:
        """Check that a large database has a limit on its history."""
        try:
            warning = await RetentionCoreService(db).size_warning()
        except Exception as e:
            logger.exception(
                "Database size health check failed",
                extra={"error_type": type(e).__name__},
            )
            return {
                "status": HealthStatus.UNHEALTHY,
                "message": f"Database error: {shown_error(e)}",
            }
        return {
            "status": HealthStatus.DEGRADED if warning else HealthStatus.HEALTHY,
            "message": warning or "Database size as expected",
        }

    async def get_health_status(self, db: AsyncSession) -> HealthReport:
        """Get comprehensive health status.

        The storage paths are checked before the database is pinged: the ping opens a transaction
        that holds the write lock until the caller commits, and a mounted disk can be slow.
        """
        checks = {}
        overall_status = HealthStatus.HEALTHY

        storage_check = await asyncio.to_thread(self.check_storage)

        # Database check
        checks["database"] = await self.check_database(db)
        if checks["database"]["status"] == HealthStatus.UNHEALTHY:
            overall_status = HealthStatus.UNHEALTHY
        elif (
            checks["database"]["status"] == HealthStatus.DEGRADED
            and overall_status == HealthStatus.HEALTHY
        ):
            overall_status = HealthStatus.DEGRADED

        # Camera check, under the name monitoring reads
        checks["camera_manager"] = await self.check_cameras(db)
        if checks["camera_manager"]["status"] == HealthStatus.UNHEALTHY:
            overall_status = HealthStatus.UNHEALTHY
        elif (
            checks["camera_manager"]["status"] == HealthStatus.DEGRADED
            and overall_status == HealthStatus.HEALTHY
        ):
            overall_status = HealthStatus.DEGRADED

        # Storage check
        checks["storage"] = storage_check
        if checks["storage"]["status"] == HealthStatus.UNHEALTHY:
            overall_status = HealthStatus.UNHEALTHY
        elif (
            checks["storage"]["status"] == HealthStatus.DEGRADED
            and overall_status == HealthStatus.HEALTHY
        ):
            overall_status = HealthStatus.DEGRADED

        # Services check
        checks["services"] = self.check_services()
        if (
            checks["services"]["status"] == HealthStatus.DEGRADED
            and overall_status == HealthStatus.HEALTHY
        ):
            overall_status = HealthStatus.DEGRADED

        # Nightly timelapse check
        checks["nightly_timelapse"] = await self.check_nightly_timelapse(db)
        if checks["nightly_timelapse"]["status"] == HealthStatus.UNHEALTHY:
            overall_status = HealthStatus.UNHEALTHY
        elif (
            checks["nightly_timelapse"]["status"] == HealthStatus.DEGRADED
            and overall_status == HealthStatus.HEALTHY
        ):
            overall_status = HealthStatus.DEGRADED

        # Database size check
        checks["database_size"] = await self.check_database_size(db)
        if checks["database_size"]["status"] == HealthStatus.UNHEALTHY:
            overall_status = HealthStatus.UNHEALTHY
        elif (
            checks["database_size"]["status"] == HealthStatus.DEGRADED
            and overall_status == HealthStatus.HEALTHY
        ):
            overall_status = HealthStatus.DEGRADED

        # Calculate uptime
        uptime_seconds = (datetime.now(UTC) - self.start_time).total_seconds()

        return HealthReport(
            status=overall_status,
            timestamp=datetime.now(UTC).isoformat(),
            version=config.BUILD_VERSION,
            commit=config.BUILD_COMMIT,
            uptime_seconds=int(uptime_seconds),
            checks={
                name: HealthCheckResult.model_validate(check)
                for name, check in checks.items()
            },
        )

    async def get_liveness(self) -> LivenessReport:
        """Simple liveness check (is the application running)."""
        return LivenessReport(
            status=HealthStatus.HEALTHY,
            timestamp=datetime.now(UTC).isoformat(),
            commit=config.BUILD_COMMIT,
            version=config.BUILD_VERSION,
        )

    async def get_readiness(self, db: AsyncSession) -> ReadinessReport:
        """Readiness: whether the app can serve its pages, which needs the database and nothing else.

        The container healthcheck probes this, so it never asks Protect: a console that is not
        configured yet, rebooting or unreachable leaves every page working, and the cameras' state
        is /health's (get_health_status) to report.
        """
        db_check = await self.check_database(db)

        if db_check["status"] == HealthStatus.UNHEALTHY:
            return ReadinessReport(
                status=HealthStatus.UNHEALTHY,
                timestamp=datetime.now(UTC).isoformat(),
                message="Database not available",
            )

        return ReadinessReport(
            status=HealthStatus.HEALTHY,
            timestamp=datetime.now(UTC).isoformat(),
            message="Application ready",
        )
