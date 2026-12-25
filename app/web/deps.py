"""Dependencies for web routes."""

from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.services.core.activity_core_service import ActivityCoreService
from app.services.core.api_key_core_service import ApiKeyCoreService
from app.services.core.camera_core_service import CameraCoreService
from app.services.core.capture_cleanup_core_service import CaptureCleanupCoreService
from app.services.core.capture_core_service import CaptureCoreService
from app.services.core.capture_stats_core_service import CaptureStatsCoreService
from app.services.core.clip_core_service import ClipCoreService
from app.services.core.job_core_service import JobCoreService
from app.services.core.retention_core_service import RetentionCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.services.core.timelapse_browser_core_service import TimelapseBrowserCoreService
from app.services.core.user_core_service import UserCoreService
from app.services.views.api_keys_view_service import ApiKeysViewService
from app.services.views.cameras_view_service import CamerasViewService
from app.services.views.clips_view_service import ClipsViewService
from app.services.views.images_view_service import ImagesViewService
from app.services.views.system_view_service import SystemViewService
from app.services.views.timelapses_view_service import TimelapsesViewService
from app.services.views.users_view_service import UsersViewService

# The request's session: get_db owns its transaction (commit on success, rollback on raise), and
# scope="function" runs that commit when the route returns, before the response is sent.
DbSession = Annotated[AsyncSession, Depends(get_db, scope="function")]


# Core service dependencies
async def get_activity_service(db: DbSession) -> ActivityCoreService:
    """Get activity service instance."""
    return ActivityCoreService(db)


async def get_camera_service(db: DbSession) -> CameraCoreService:
    """Get camera service instance."""
    return CameraCoreService(db)


async def get_capture_service(db: DbSession) -> CaptureCoreService:
    """Get capture service instance."""
    return CaptureCoreService(db)


async def get_capture_stats_service(db: DbSession) -> CaptureStatsCoreService:
    """Get capture stats service instance."""
    return CaptureStatsCoreService(db)


async def get_job_service(db: DbSession) -> JobCoreService:
    """Get job service instance."""
    return JobCoreService(db)


async def get_settings_service(db: DbSession) -> SettingsCoreService:
    """Get settings service instance."""
    return SettingsCoreService(db)


async def get_timelapse_browser_service(db: DbSession) -> TimelapseBrowserCoreService:
    """Get timelapse browser service instance."""
    return TimelapseBrowserCoreService(db)


async def get_capture_cleanup_service(db: DbSession) -> CaptureCleanupCoreService:
    """Get capture cleanup service instance."""
    return CaptureCleanupCoreService(db)


async def get_retention_service(db: DbSession) -> RetentionCoreService:
    """Get retention service instance."""
    return RetentionCoreService(db)


async def get_user_service(db: DbSession) -> UserCoreService:
    """Get user service instance."""
    return UserCoreService(db)


# Type aliases for dependency injection - Core services
ActivityServiceDep = Annotated[ActivityCoreService, Depends(get_activity_service)]
CameraServiceDep = Annotated[CameraCoreService, Depends(get_camera_service)]
CaptureCleanupServiceDep = Annotated[
    CaptureCleanupCoreService, Depends(get_capture_cleanup_service)
]
CaptureServiceDep = Annotated[CaptureCoreService, Depends(get_capture_service)]
CaptureStatsServiceDep = Annotated[
    CaptureStatsCoreService, Depends(get_capture_stats_service)
]
JobServiceDep = Annotated[JobCoreService, Depends(get_job_service)]
RetentionServiceDep = Annotated[RetentionCoreService, Depends(get_retention_service)]
SettingsServiceDep = Annotated[SettingsCoreService, Depends(get_settings_service)]
TimelapseBrowserServiceDep = Annotated[
    TimelapseBrowserCoreService, Depends(get_timelapse_browser_service)
]
UserServiceDep = Annotated[UserCoreService, Depends(get_user_service)]


# View service dependencies - each receives core services as dependencies
async def get_cameras_view_service(
    request: Request,
    db: DbSession,
    camera_service: CameraServiceDep,
    capture_service: CaptureServiceDep,
    capture_stats_service: CaptureStatsServiceDep,
    settings_service: SettingsServiceDep,
) -> CamerasViewService:
    """Get cameras view service instance."""
    return CamerasViewService(
        db,
        camera_service,
        capture_service,
        capture_stats_service,
        settings_service,
        request,
    )


async def get_images_view_service(
    request: Request,
    camera_service: CameraServiceDep,
    capture_service: CaptureServiceDep,
    cleanup_service: CaptureCleanupServiceDep,
) -> ImagesViewService:
    """Get images view service instance."""
    return ImagesViewService(
        camera_service,
        capture_service,
        cleanup_service,
        request,
    )


async def get_timelapses_view_service(
    request: Request,
    db: DbSession,
    camera_service: CameraServiceDep,
    capture_service: CaptureServiceDep,
    timelapse_service: TimelapseBrowserServiceDep,
    job_service: JobServiceDep,
    settings_service: SettingsServiceDep,
) -> TimelapsesViewService:
    """Get timelapses view service instance."""
    return TimelapsesViewService(
        db,
        camera_service,
        capture_service,
        timelapse_service,
        job_service,
        settings_service,
        request,
    )


async def get_system_view_service(
    request: Request,
    camera_service: CameraServiceDep,
    capture_stats_service: CaptureStatsServiceDep,
    timelapse_service: TimelapseBrowserServiceDep,
    activity_service: ActivityServiceDep,
    settings_service: SettingsServiceDep,
    retention_service: RetentionServiceDep,
) -> SystemViewService:
    """Get system view service instance."""
    return SystemViewService(
        camera_service,
        capture_stats_service,
        timelapse_service,
        activity_service,
        settings_service,
        retention_service,
        request,
    )


async def get_users_view_service(
    request: Request,
    user_service: UserServiceDep,
) -> UsersViewService:
    """Get users view service instance."""
    return UsersViewService(user_service, request)


async def get_clips_view_service(
    request: Request, db: DbSession, camera_service: CameraServiceDep
) -> ClipsViewService:
    """Get clips view service instance."""
    return ClipsViewService(ClipCoreService(db), camera_service, request)


async def get_api_keys_view_service(
    request: Request, db: DbSession, camera_service: CameraServiceDep
) -> ApiKeysViewService:
    """Get API keys view service instance."""
    return ApiKeysViewService(ApiKeyCoreService(db), camera_service, request)


# Type aliases for dependency injection - View services
ApiKeysViewDep = Annotated[ApiKeysViewService, Depends(get_api_keys_view_service)]
ClipsViewDep = Annotated[ClipsViewService, Depends(get_clips_view_service)]
CamerasViewDep = Annotated[CamerasViewService, Depends(get_cameras_view_service)]
ImagesViewDep = Annotated[ImagesViewService, Depends(get_images_view_service)]
TimelapsesViewDep = Annotated[
    TimelapsesViewService, Depends(get_timelapses_view_service)
]
SystemViewDep = Annotated[SystemViewService, Depends(get_system_view_service)]
UsersViewDep = Annotated[UsersViewService, Depends(get_users_view_service)]


def get_templates(request: Request) -> Jinja2Templates:
    """Get templates from app state."""
    templates = getattr(request.app.state, "templates", None)
    if templates is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Templates not initialized",
        )
    if not isinstance(templates, Jinja2Templates):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Templates incorrectly initialized",
        )
    return templates


TemplatesDep = Annotated[Jinja2Templates, Depends(get_templates)]
