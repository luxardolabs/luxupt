"""
FastAPI web interface for LuxUPT.

Provides a clean, modern interface for monitoring and managing
the timelapse system without impacting core functionality.
"""

import asyncio
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    PlainTextResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles

from app.api.v1.routers.clip_events_router import router as clip_events_router
from app.clients.camera_manager import Camera, CameraManager, CameraManagerSettings
from app.core import config
from app.core.logging_config import configure_logging
from app.core.trusted_host import AllowedHostsMiddleware
from app.crud import activity_crud, camera_crud
from app.crud.fetch_settings_crud import fetch_settings_crud
from app.db.database import async_session, close_db, get_db_context, init_db
from app.db.db_wait import database_ready, wait_for_database
from app.models.enum_model import ActivityType, HealthStatus
from app.schemas.envelope_schema import ERROR_RESPONSES
from app.schemas.health_schema import HealthReport, LivenessReport, ReadinessReport
from app.services.core.health_core_service import HealthCoreService
from app.services.core.metrics_core_service import MetricsCoreService
from app.utils.exception_handlers import install_error_handlers
from app.web.error_pages import web_error_page
from app.web.rate_limit import limiter
from app.workers.clip_service import ClipService
from app.workers.retention_service import RetentionService

from .middleware import (
    AuthRedirectMiddleware,
    RequestLoggingMiddleware,
    SecurityHeadersMiddleware,
    write_security_headers,
)
from .templates import templates

# Module logger
logger = logging.getLogger(__name__)

# Resolved once at import, not inside the async server entrypoint: os.path.abspath touches
# the filesystem (getcwd), and a blocking path call in an async def stalls the event loop
# (ruff ASYNC240). The value is a static package path, so import time is the right home.
_APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _create_monitored_task(coro: Any, name: str) -> asyncio.Task[Any]:
    """Create an asyncio task with exception monitoring.

    Adds a done callback that logs any unhandled exceptions from background tasks,
    preventing the 'Task exception was never retrieved' warning.
    """

    def _handle_task_exception(task: asyncio.Task[Any]) -> None:
        """Log unhandled exceptions from background tasks to prevent silent failures."""
        if task.cancelled():
            logger.debug("Background task was cancelled", extra={"task": name})
            return
        exc = task.exception()
        if exc:
            logger.error(
                "Background task '%s' failed with exception",
                name,
                extra={"task_name": name, "error_type": type(exc).__name__},
                exc_info=exc,
            )

    task = asyncio.create_task(coro, name=name)
    task.add_done_callback(_handle_task_exception)
    return task


async def log_database_settings() -> None:
    """Log consolidated database settings after initialization."""
    from app.crud.scheduler_settings_crud import (  # noqa: PLC0415
        scheduler_settings_crud,
    )

    async with get_db_context(read_only=True) as db:
        try:
            # Get fetch settings
            fetch_settings = await fetch_settings_crud.get_settings(db)
            intervals = fetch_settings.get_intervals()

            # Get scheduler settings
            scheduler_settings = await scheduler_settings_crud.get_settings(db)

            # Get active cameras count
            active_cameras = await camera_crud.get_active(db)
            active_count = len(active_cameras) if active_cameras else 0

            logger.info(
                "Database settings loaded",
                extra={
                    "fetch_intervals": intervals,
                    "scheduler_enabled": scheduler_settings.enabled,
                    "scheduler_run_time": scheduler_settings.run_time,
                    "scheduler_days_ago": scheduler_settings.days_ago,
                    "scheduler_concurrent_jobs": scheduler_settings.concurrent_jobs,
                    "active_cameras": active_count,
                },
            )
        except Exception as e:
            logger.warning(
                "Could not load database settings for logging",
                extra={"error_type": type(e).__name__},
                exc_info=True,
            )


async def sync_cameras_to_db(camera_manager: CameraManager) -> None:
    """Sync cameras from UniFi Protect API to database and run capability detection for new cameras."""
    from datetime import datetime as dt  # noqa: PLC0415 (lazy alias, sync loop)

    try:
        logger.info("Syncing cameras to database")
        cameras = await camera_manager.get_cameras(force_refresh=True)

        new_cameras = []
        new_camera_objects = []  # Track API camera objects for detection

        async with get_db_context() as db:
            for camera in cameras:
                # Check if camera already exists
                existing = await camera_crud.get_by_camera_id(db, camera.id)

                # Build base camera data (always updated)
                camera_data = {
                    "camera_id": camera.id,
                    "name": camera.name,
                    "safe_name": camera.safe_name,
                    "mac": camera.mac,
                    "model_key": camera.model_key,
                    "video_mode": camera.video_mode,
                    "hdr_type": camera.hdr_type,
                    "state": camera.state,
                    "is_connected": camera.is_connected,
                    "is_recording": camera.is_recording,
                    "supports_full_hd_snapshot": camera.supports_full_hd_snapshot,
                    "has_hdr": camera.has_hdr,
                    "has_mic": camera.has_mic,
                    "has_speaker": camera.has_speaker,
                    "smart_detect_types": camera.smart_detect_types,
                }

                # Set defaults for new cameras only
                if not existing:
                    camera_data["first_discovered_at"] = dt.now(UTC)
                    camera_data["is_active"] = True
                    camera_data["capture_method"] = "auto"
                    camera_data["rtsp_quality"] = "high"
                    camera_data["enabled_intervals"] = [60]  # Default to 60s only
                    new_cameras.append(camera.name)
                    if camera.is_connected:
                        new_camera_objects.append(camera)

                await camera_crud.upsert_from_dict(db, data=camera_data)

        logger.info("Synced cameras to database", extra={"camera_count": len(cameras)})

        if new_cameras:
            logger.info("New cameras discovered", extra={"cameras": new_cameras})

        # Run capability detection for new connected cameras. Every probe (an HTTP call to the
        # camera) runs with no transaction open; the results are written together afterwards.
        if new_camera_objects:
            logger.info(
                "Running capability detection",
                extra={"camera_count": len(new_camera_objects)},
            )

            detected: list[tuple[Camera, dict[str, Any]]] = []
            for camera in new_camera_objects:
                try:
                    detected.append(
                        (
                            camera,
                            await camera_manager.detect_camera_capabilities(camera),
                        )
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to detect capabilities",
                        extra={"camera": camera.name, "error_type": type(e).__name__},
                        exc_info=True,
                    )

            async with get_db_context() as db:
                for camera, capabilities in detected:
                    # A savepoint per camera: one failed write is undone alone and the session
                    # stays usable for the others.
                    try:
                        async with db.begin_nested():
                            await camera_crud.update_capability_detection(
                                db,
                                camera.id,
                                api_max_resolution=capabilities.get(
                                    "api_max_resolution"
                                ),
                                rtsp_max_resolution=capabilities.get(
                                    "rtsp_max_resolution"
                                ),
                                recommended_method=capabilities.get(
                                    "recommended_method"
                                ),
                            )
                    except Exception as e:
                        logger.warning(
                            "Failed to store detected capabilities",
                            extra={
                                "camera": camera.name,
                                "error_type": type(e).__name__,
                            },
                            exc_info=True,
                        )
                        continue
                    logger.info(
                        "Detected camera capabilities",
                        extra={
                            "camera": camera.name,
                            "api_resolution": capabilities.get("api_max_resolution"),
                            "rtsp_resolution": capabilities.get("rtsp_max_resolution"),
                            "recommended_method": capabilities.get(
                                "recommended_method"
                            ),
                        },
                    )
            logger.info("Capability detection complete for new cameras")

    except Exception as e:
        logger.exception(
            "Failed to sync cameras to database", extra={"error_type": type(e).__name__}
        )


# Configure logging at module load: uvicorn imports this module as the service entrypoint
# (entrypoint.sh runs `uvicorn app.web.main:app`).
configure_logging(
    service=config.SERVICE_NAME, version=config.BUILD_VERSION, levels=config.LOG_LEVELS
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Manage application lifespan."""
    from app.cli.__main__ import (  # noqa: PLC0415
        bootstrap_on_startup,
    )
    from app.services.core.backup_core_service import (  # noqa: PLC0415
        BackupCoreService,
    )
    from app.services.core.user_core_service import (  # noqa: PLC0415
        UserCoreService,
    )
    from app.workers.fetch_service import (  # noqa: PLC0415
        FetchService,
    )
    from app.workers.timelapse_service import (  # noqa: PLC0415
        TimelapseService,
    )

    # Startup
    logger.info("Starting web interface")
    # Before anything else touches it, the database answers, within the asset's one deadline
    # (fw.lifespan_waits_for_database): an NFS-backed file can be slow to open after a node restart.
    await wait_for_database(async_session)
    # Initialize database
    logger.info("Initializing database")
    await init_db()

    # First admin: seed INITIAL_ADMIN_* into an EMPTY users table, otherwise open /setup with a
    # one-time token in this log (luxarch --doc FLEET-ADMIN-BOOTSTRAP-STANDARD).
    await bootstrap_on_startup()
    # An install upgraded from the WEB_PASSWORD login keeps that account with a placeholder hash
    # that verifies against nothing. Say how to get back in, where the operator will look.
    async with get_db_context(read_only=True) as session:
        retired = await UserCoreService(session).retired_env_logins()
    for username in retired:
        logger.warning(
            "retired_env_login_cannot_sign_in",
            extra={
                "username": username,
                "fix": f"docker exec <container> python -m app.cli reset-password {username}",
            },
        )

    # Load CameraManager settings from database
    async with get_db_context(read_only=True) as session:
        fetch_settings = await fetch_settings_crud.get_settings(session)
        cm_settings = CameraManagerSettings(
            base_url=config.UNIFI_PROTECT_BASE_URL or fetch_settings.base_url or "",
            api_key=config.UNIFI_PROTECT_API_KEY or fetch_settings.api_key or "",
            verify_ssl=config.UNIFI_PROTECT_VERIFY_SSL
            if config.UNIFI_PROTECT_BASE_URL
            else fetch_settings.verify_ssl,
            request_timeout=fetch_settings.request_timeout,
            rate_limit=fetch_settings.rate_limit,
            rate_limit_buffer=fetch_settings.rate_limit_buffer,
            min_offset_seconds=fetch_settings.min_offset_seconds,
            max_offset_seconds=fetch_settings.max_offset_seconds,
            camera_refresh_interval=fetch_settings.camera_refresh_interval,
        )

    # Initialize camera manager
    camera_manager = CameraManager(cm_settings)
    await camera_manager.__aenter__()

    # Store in app state
    app.state.camera_manager = camera_manager
    app.state.start_time = datetime.now(UTC)

    # Sync cameras from API to database
    await sync_cameras_to_db(camera_manager)

    # Log consolidated database settings
    await log_database_settings()

    # Start background services (they check database settings for enabled status)
    tasks = []

    logger.info("Starting fetch service")
    fetch_service = FetchService()
    tasks.append(_create_monitored_task(fetch_service.start(), "fetch_service"))

    logger.info("Starting timelapse service")
    timelapse_service = TimelapseService()
    tasks.append(_create_monitored_task(timelapse_service.start(), "timelapse_service"))

    logger.info("Starting backup service")
    backup_service = BackupCoreService()
    tasks.append(_create_monitored_task(backup_service.start(), "backup_service"))

    logger.info("Starting clip service")
    clip_service = ClipService()
    tasks.append(_create_monitored_task(clip_service.start(), "clip_service"))

    logger.info("Starting retention service")
    retention_service = RetentionService()
    tasks.append(_create_monitored_task(retention_service.start(), "retention_service"))

    # Record service start in the activity log
    async with get_db_context() as session:
        await activity_crud.log(
            session,
            activity_type=ActivityType.SERVICE_STARTED,
            message="LuxUPT service started",
        )
        await session.commit()

    yield

    # Shutdown
    logger.info("Shutting down services")

    # Record service stop in the activity log
    try:
        async with get_db_context() as session:
            await activity_crud.log(
                session,
                activity_type=ActivityType.SERVICE_STOPPED,
                message="LuxUPT service stopped",
            )
            await session.commit()
    except Exception as e:
        logger.warning(
            "Failed to log service stop",
            extra={"error_type": type(e).__name__},
            exc_info=True,
        )

    # Stop background services
    await fetch_service.stop()
    await timelapse_service.stop()
    await backup_service.stop()
    await clip_service.stop()
    await retention_service.stop()

    # Cancel any remaining tasks
    for task in tasks:
        if not task.done():
            task.cancel()

    # Cleanup camera manager
    await camera_manager.__aexit__(None, None, None)

    # Close database connections
    await close_db()


# Health check endpoints, registered by create_app (_add_health_routes) before its middleware.
async def health_check(request: Request, response: Response) -> HealthReport:
    """Comprehensive health check endpoint (503 when unhealthy)."""
    camera_manager = getattr(request.app.state, "camera_manager", None)
    health_service = HealthCoreService(camera_manager=camera_manager)

    # Not read-only: taking the write lock makes SQLite read the file, where a read-only session
    # would answer from its cache with the file unreadable.
    async with get_db_context() as db:
        health_status = await health_service.get_health_status(db)

    if health_status.status == HealthStatus.UNHEALTHY:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return health_status


async def liveness_check() -> LivenessReport:
    """Kubernetes liveness probe endpoint."""
    health_service = HealthCoreService()
    return await health_service.get_liveness()


async def readiness_check(response: Response) -> ReadinessReport:
    """Readiness: what the container healthcheck probes (503 when not ready).

    It asks the database only, through the emitted db-wait asset, bounded under the probe's own
    timeout (fw.compose_app_healthcheck_ready). It never asks Protect: the cameras' state is
    /health's to report.
    """
    ready = await database_ready(async_session)
    if not ready.ok:
        logger.warning("readiness: %s", ready.reason)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=ready.detail
        )
    health_service = HealthCoreService()

    async with get_db_context(read_only=True) as db:
        readiness = await health_service.get_readiness(db)

    if readiness.status == HealthStatus.UNHEALTHY:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return readiness


async def prometheus_metrics(request: Request) -> PlainTextResponse:
    """Prometheus metrics endpoint."""
    start_time = getattr(request.app.state, "start_time", datetime.now(UTC))
    metrics_service = MetricsCoreService(start_time=start_time)

    async with get_db_context(read_only=True) as db:
        metrics = await metrics_service.get_all_metrics(db)

    return PlainTextResponse(
        content=metrics, media_type="text/plain; version=0.0.4; charset=utf-8"
    )


def _add_health_routes(app: FastAPI) -> None:
    """The health and metrics routes, on the app before its middleware, which names their paths."""
    app.add_api_route(
        "/health",
        health_check,
        methods=["GET"],
        name="health.health_check",
        response_model=HealthReport,
        response_model_exclude_none=True,
    )
    app.add_api_route(
        "/health/live",
        liveness_check,
        methods=["GET"],
        name="health.liveness_check",
        response_model=LivenessReport,
    )
    app.add_api_route(
        "/health/ready",
        readiness_check,
        methods=["GET"],
        name="health.readiness_check",
        response_model=ReadinessReport,
    )
    app.add_api_route(
        "/metrics",
        prometheus_metrics,
        methods=["GET"],
        name="health.prometheus_metrics",
    )


def create_app() -> FastAPI:
    """Create and configure FastAPI application."""

    app = FastAPI(
        title="LuxUPT",
        description="Web interface for monitoring and managing time-lapse operations",
        version=os.getenv("BUILD_VERSION", "dev"),
        lifespan=lifespan,
        responses=ERROR_RESPONSES,
        docs_url="/docs" if config.LOG_LEVEL == "DEBUG" else None,
        redoc_url="/redoc" if config.LOG_LEVEL == "DEBUG" else None,
    )

    # The branded error pages (an HTTP error, a 429): the emitted exception handler asks for them
    # through its `web_error` region, which reads this (install_error_handlers, below).
    app.state.web_error_page = web_error_page

    # Before the middleware below, which names the health probe's paths by route name.
    _add_health_routes(app)

    # The request limiter (FLEET-RATE-LIMIT-STANDARD): routes carry @limiter.limit, slowapi reads
    # the instance from app.state, and an over-limit request is refused with a 429 by the emitted
    # exception handler, which registers RateLimitExceeded by its exact type.
    app.state.limiter = limiter

    # Add middleware. Starlette wraps each new middleware AROUND the ones already added, so the
    # LAST added is outermost and runs first on a request.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.WEB_CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "Authorization", "X-Requested-With"],
    )
    app.add_middleware(AuthRedirectMiddleware)
    # Refuse a forged Host before any app middleware or route sees the request (make smoke probes
    # it). Request logging wraps it, so a refusal is logged like every other 4xx. The container's own
    # HEALTHCHECK (loopback peer, Host 127.0.0.1) is let through on its probe's paths only: the
    # readiness route it probes, and liveness, which make smoke reads.
    app.add_middleware(
        AllowedHostsMiddleware,
        allowed_hosts=config.host_settings.ALLOWED_HOSTS,
        health_paths=(
            app.url_path_for("health.readiness_check"),
            app.url_path_for("health.liveness_check"),
        ),
    )
    # Around the two above, so a redirect to sign in and a refused Host carry the headers too.
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestLoggingMiddleware)

    # Static files
    # Static assets live at the fleet-canonical app/static/ (app-wide, a sibling of web/),
    # served at the /static URL. __file__ is app/web/main.py, so go up to app/.
    static_path = Path(__file__).parent.parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_path)), name="static")

    # The one shared Jinja instance lives in its §2 home (app/web/templates.py).
    app.state.templates = templates

    # Import and include HTMX routers (SQLite + view services architecture)
    from .routers import (  # noqa: PLC0415 (lazy router import avoids the app-factory import cycle)
        account_router,
        admin_bootstrap_router,
        api_keys_router,
        cameras_router,
        clips_router,
        images_router,
        pages_router,
        system_router,
        timelapse_jobs_router,
        timelapse_scheduler_router,
        timelapses_router,
    )

    # Pages router handles login, logout, dashboard
    app.include_router(pages_router, tags=["pages"])
    # /setup (first admin, claimed with the token from the log) and /account/password
    app.include_router(admin_bootstrap_router, tags=["setup"])
    app.include_router(account_router, tags=["account"])
    # Feature routers
    app.include_router(cameras_router, prefix="/cameras", tags=["cameras"])
    app.include_router(images_router, prefix="/images", tags=["images"])
    # Jobs + scheduler routers first: their specific paths register before the artifact
    # router's int-typed /{timelapse_id} catch-all (belt-and-suspenders; int typing already
    # prevents a collision).
    app.include_router(timelapse_jobs_router, prefix="/timelapses", tags=["timelapses"])
    app.include_router(
        timelapse_scheduler_router, prefix="/timelapses", tags=["timelapses"]
    )
    app.include_router(timelapses_router, prefix="/timelapses", tags=["timelapses"])
    app.include_router(clips_router, prefix="/clips", tags=["clips"])
    app.include_router(api_keys_router, prefix="/system/api-keys", tags=["api-keys"])
    app.include_router(system_router, prefix="/system", tags=["system"])
    # The JSON API: every route in it requires an API key.
    app.include_router(clip_events_router, prefix="/api/v1/clip-events")

    # NOTE: `GET /` is served by pages_router.root_redirect, which is included above and
    # therefore matches first. A second `@app.get("/")` used to be declared here and was
    # dead — Starlette matches in registration order, so it could never run. Found by the
    # route-smoke asserter's shadowed-route check.

    # ONE content-negotiating handler for every UNEXPECTED exception and every request validation
    # error (luxarch --emit exception-handler), on this app and every mounted sub-app. Routes do not
    # wrap their bodies in `except Exception` to render an error partial: that reports a bug to the
    # user as a 200 and to monitoring as success (fw.route_no_broad_except). Registered after the
    # mounts, which it walks. A 500 is built outside every middleware, so it is given the headers here.
    install_error_handlers(app, headers=write_security_headers)

    return app


def get_camera_manager(request: Request) -> CameraManager:
    """Get the camera manager from app state."""
    camera_manager: CameraManager | None = getattr(
        request.app.state, "camera_manager", None
    )
    if camera_manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Camera manager not initialized",
        )
    return camera_manager


def get_start_time(request: Request) -> datetime:
    """Get the application start time from app state."""
    return getattr(request.app.state, "start_time", datetime.now(UTC))


# Create app instance
app = create_app()


async def start_web_server() -> None:
    """Start the web server.

    Sign-in is against the users table; while it is empty, every page redirects to /setup.
    """
    logger.info(
        "Starting web server",
        extra={"port": config.WEB_PORT, "dev_reload": config.WEB_DEV_RELOAD},
    )

    # Build uvicorn config
    uvicorn_kwargs: dict[str, Any] = {
        "host": "0.0.0.0",
        "port": config.WEB_PORT,
        "log_level": "info" if config.LOG_LEVEL == "DEBUG" else "warning",
        "access_log": config.LOG_LEVEL == "DEBUG",
    }

    if config.WEB_DEV_RELOAD:
        # Use string import for reload mode
        uvicorn_kwargs["app"] = "web.main:app"
        uvicorn_kwargs["reload"] = True
        # Watch the entire app directory for changes - use absolute path

        app_dir = _APP_DIR
        uvicorn_kwargs["reload_dirs"] = [app_dir]
        # Include templates and static files
        uvicorn_kwargs["reload_includes"] = ["*.py", "*.html", "*.css", "*.js"]
        logger.info(
            "Hot reload watching", extra={"dirs": uvicorn_kwargs["reload_dirs"]}
        )
    else:
        uvicorn_kwargs["app"] = app

    # log_config=None: uvicorn would otherwise re-apply its own text config over the fleet one.
    server_config = uvicorn.Config(**uvicorn_kwargs, log_config=None)
    server = uvicorn.Server(server_config)
    await server.serve()
