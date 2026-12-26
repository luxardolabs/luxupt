"""Camera routes for camera management and HTMX partials."""

import logging
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from app.web.auth import (
    admin_locked,
    get_current_user,
    require_admin,
    require_admin_locked,
)
from app.web.deps import CamerasViewDep, TemplatesDep
from app.web.query_params import IntFilter
from app.web.rate_limit import preview_allowed

logger = logging.getLogger(__name__)

router = APIRouter(tags=["cameras"])


@router.get("", name="cameras.cameras_page", response_class=HTMLResponse)
async def cameras_page(
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    cameras_view_service: CamerasViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render the cameras overview page."""
    context = await view_service.get_camera_cards_context()

    # Check if API setup is needed (no env vars and no database settings)
    fetch_context = await cameras_view_service.get_fetch_settings_context()

    return templates.TemplateResponse(
        request,
        "pages/cameras.html",
        {"user": user, "needs_api_setup": fetch_context["needs_api"], **context},
    )


@router.get(
    "/partials/list", name="cameras.camera_list_partial", response_class=HTMLResponse
)
async def camera_list_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render camera list partial for HTMX updates."""
    context = await view_service.get_camera_cards_context()
    return templates.TemplateResponse(
        request,
        "partials/cameras/camera_list.html",
        {**context},
    )


@router.get(
    "/partials/card/{camera_safe_name}",
    name="cameras.camera_card_partial",
    response_class=HTMLResponse,
)
async def camera_card_partial(
    camera_safe_name: str,
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render single camera card partial."""
    context = await view_service.get_camera_card_context(camera_safe_name)
    if not context["camera"]:
        return templates.TemplateResponse(
            request,
            "partials/cameras/camera_not_found.html",
            {},
            status_code=404,
        )

    return templates.TemplateResponse(
        request,
        "partials/cameras/camera_card.html",
        {**context},
    )


@router.get(
    "/fetch-settings", name="cameras.fetch_settings_panel", response_class=HTMLResponse
)
async def fetch_settings_panel(
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render global fetch settings panel."""
    context = await view_service.get_fetch_settings_context()

    response = templates.TemplateResponse(
        request,
        "partials/cameras/fetch_settings_panel.html",
        {**context},
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post(
    "/fetch-settings", name="cameras.save_fetch_settings", response_class=HTMLResponse
)
async def save_fetch_settings(
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    enabled: Annotated[str | None, Form()] = None,
    intervals: Annotated[list[int] | None, Form()] = None,
    default_capture_method: Annotated[str, Form()] = "auto",
    default_rtsp_quality: Annotated[str, Form()] = "high",
    # API connection settings
    api_key: Annotated[str | None, Form()] = None,
    base_url: Annotated[str | None, Form()] = None,
    username: Annotated[str | None, Form()] = None,
    password: Annotated[str | None, Form()] = None,
    remove_api_key: Annotated[str | None, Form()] = None,
    remove_password: Annotated[str | None, Form()] = None,
    verify_ssl: Annotated[str | None, Form()] = None,
    # Reliability settings
    max_retries: Annotated[int | None, Form()] = None,
    retry_delay: Annotated[int | None, Form()] = None,
    request_timeout: Annotated[int | None, Form()] = None,
    # Rate limiting
    rate_limit: Annotated[int | None, Form()] = None,
    rate_limit_buffer: Annotated[float | None, Form()] = None,
    # Camera distribution
    min_offset_seconds: Annotated[int | None, Form()] = None,
    max_offset_seconds: Annotated[int | None, Form()] = None,
    # Other settings
    camera_refresh_interval: Annotated[int | None, Form()] = None,
    high_quality_snapshots: Annotated[str | None, Form()] = None,
    # RTSP settings
    rtsp_output_format: Annotated[str | None, Form()] = None,
    png_compression_level: Annotated[int | None, Form()] = None,
    rtsp_capture_timeout: Annotated[int | None, Form()] = None,
    # Location
    latitude: Annotated[float | None, Form()] = None,
    longitude: Annotated[float | None, Form()] = None,
    # Disabled cameras to re-enable
    reactivate_cameras: Annotated[list[str] | None, Form()] = None,
    user: str = Depends(require_admin),
) -> Response:
    """Save global fetch settings."""
    (
        success,
        message,
        cameras_synced,
        reactivated,
    ) = await view_service.save_fetch_settings(
        authorize=partial(admin_locked, request),
        enabled=enabled,
        intervals=intervals,
        default_capture_method=default_capture_method,
        default_rtsp_quality=default_rtsp_quality,
        api_key=api_key,
        base_url=base_url,
        username=username,
        password=password,
        remove_api_key=remove_api_key,
        remove_password=remove_password,
        verify_ssl=verify_ssl,
        max_retries=max_retries,
        retry_delay=retry_delay,
        request_timeout=request_timeout,
        rate_limit=rate_limit,
        rate_limit_buffer=rate_limit_buffer,
        min_offset_seconds=min_offset_seconds,
        max_offset_seconds=max_offset_seconds,
        camera_refresh_interval=camera_refresh_interval,
        high_quality_snapshots=high_quality_snapshots,
        rtsp_output_format=rtsp_output_format,
        png_compression_level=png_compression_level,
        rtsp_capture_timeout=rtsp_capture_timeout,
        latitude=latitude,
        longitude=longitude,
        reactivate_cameras=reactivate_cameras,
    )

    if cameras_synced is not None and cameras_synced < 0:
        # Connection failed
        return templates.TemplateResponse(
            request,
            "partials/cameras/camera_settings_result.html",
            {
                "success": False,
                "error": "Settings saved, but connection test failed",
                "details": message,
            },
        )

    response = templates.TemplateResponse(
        request,
        "partials/cameras/camera_settings_result.html",
        {"success": True, "message": message}
        if success
        else {"success": False, "error": "Settings not saved", "details": message},
        status_code=200 if success else 400,
    )
    # Refresh the camera list in place (covers reactivated cameras and any
    # setting that changes a card) instead of a full page reload
    if success:
        response.headers["HX-Trigger"] = "camera-list-refresh"
    return response


@router.post(
    "/fetch-settings/test-protect-connection",
    name="cameras.test_protect_connection",
    response_class=HTMLResponse,
)
async def test_protect_connection(
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Test the configured Protect username/password by logging in and pulling one snapshot.

    Uses whatever creds are currently in the DB or env vars. Returns a small
    HTML partial for HTMX to swap inline next to the Test Connection button.
    """
    context = await view_service.test_protect_connection()

    return templates.TemplateResponse(
        request,
        "partials/cameras/protect_test_result.html",
        {**context},
    )


@router.get(
    "/capture-stats", name="cameras.capture_stats_panel", response_class=HTMLResponse
)
async def capture_stats_panel(
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render capture statistics panel."""
    context = await view_service.get_capture_stats_context()

    return templates.TemplateResponse(
        request,
        "partials/cameras/capture_stats_panel.html",
        {**context},
    )


@router.get(
    "/capture-stats/charts",
    name="cameras.capture_stats_charts",
    response_class=HTMLResponse,
)
async def capture_stats_charts(
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    camera: str | None = None,
    interval: IntFilter = None,
    period: str = "24h",
    offset: int = 0,
    user: str = Depends(get_current_user),
) -> Response:
    """Render capture statistics charts partial."""
    context = await view_service.get_capture_stats_charts_context(
        camera=camera,
        interval=interval,
        period=period,
        offset=offset,
    )

    return templates.TemplateResponse(
        request,
        "partials/cameras/capture_stats_charts.html",
        {**context},
    )


@router.get(
    "/{camera_id}/settings",
    name="cameras.camera_settings_panel",
    response_class=HTMLResponse,
)
async def camera_settings_panel(
    camera_id: str,
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render camera settings panel (slide-out)."""
    context = await view_service.get_camera_settings_context(camera_id)
    if not context["camera"]:
        return templates.TemplateResponse(
            request,
            "partials/cameras/camera_not_found.html",
            {},
            status_code=404,
        )

    return templates.TemplateResponse(
        request,
        "partials/cameras/camera_settings_panel.html",
        {**context},
    )


@router.post(
    "/{camera_id}/settings",
    name="cameras.save_camera_settings",
    response_class=HTMLResponse,
)
async def save_camera_settings(
    camera_id: str,
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    capture_method: Annotated[str, Form()] = "auto",
    rtsp_quality: Annotated[str, Form()] = "high",
    enabled_intervals: Annotated[list[int] | None, Form()] = None,
    is_active: Annotated[str | None, Form()] = None,
    capture_times: Annotated[str | None, Form()] = None,
    capture_start: Annotated[str | None, Form()] = None,
    capture_end: Annotated[str | None, Form()] = None,
    minutes_before_sunrise: Annotated[int | None, Form()] = None,
    minutes_after_sunset: Annotated[int | None, Form()] = None,
    user: str = Depends(require_admin_locked),
) -> Response:
    """Save camera capture settings."""
    success, message = await view_service.save_camera_settings(
        camera_id,
        capture_method=capture_method,
        rtsp_quality=rtsp_quality,
        enabled_intervals=enabled_intervals,
        is_active=is_active,
        capture_times=capture_times,
        capture_start=capture_start,
        capture_end=capture_end,
        minutes_before_sunrise=minutes_before_sunrise,
        minutes_after_sunset=minutes_after_sunset,
    )

    if not success:
        return templates.TemplateResponse(
            request,
            "partials/cameras/camera_settings_result.html",
            {"success": False, "error": message},
            status_code=400,
        )

    response = templates.TemplateResponse(
        request,
        "partials/cameras/camera_settings_result.html",
        {"success": True, "message": message},
    )
    # Refresh the camera list in place (morph swap) instead of a full page reload
    response.headers["HX-Trigger"] = "camera-list-refresh"
    return response


@router.post(
    "/{camera_id}/detect",
    name="cameras.detect_camera_capabilities",
    response_class=HTMLResponse,
)
async def detect_camera_capabilities(
    camera_id: str,
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Run capability detection for a camera."""
    capabilities = await view_service.run_capability_detection(camera_id)

    if capabilities is None:
        return templates.TemplateResponse(
            request,
            "partials/cameras/camera_settings_result.html",
            {"success": False, "error": "Camera not found or not connected"},
        )

    response = templates.TemplateResponse(
        request,
        "partials/cameras/camera_settings_result.html",
        {
            "detected": True,
            "api_resolution": capabilities.get("api_max_resolution"),
            "rtsp_resolution": capabilities.get("rtsp_max_resolution"),
            "recommended": capabilities.get("recommended_method"),
        },
    )
    # Detection updated the camera's stored capabilities — refresh its card in place
    response.headers["HX-Trigger"] = "camera-list-refresh"
    return response


@router.get(
    "/{camera_id}/preview", name="cameras.camera_preview", response_class=HTMLResponse
)
async def camera_preview(
    camera_id: str,
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Show what the camera sees right now. Nothing is saved.

    Only for a request the page itself makes: a link on another site cannot send that header, so it
    cannot use up the account's previews.
    """
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(
            request.app.url_path_for("cameras.cameras_page"), status_code=303
        )
    context, status = await view_service.get_camera_preview_context(
        camera_id, allowed=preview_allowed(user)
    )
    response = templates.TemplateResponse(
        request,
        "partials/cameras/preview_lightbox.html",
        {**context},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )
    if status == 429:
        response.headers["Retry-After"] = "60"
    return response


@router.delete(
    "/{camera_id}", name="cameras.delete_camera", response_class=HTMLResponse
)
async def delete_camera(
    camera_id: str,
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(require_admin_locked),
) -> Response:
    """Delete a camera from the database.

    Files on disk are NOT deleted. Related captures/timelapses will have their
    camera reference set to NULL.
    """
    success, message = await view_service.delete_camera(camera_id)

    response = templates.TemplateResponse(
        request,
        "partials/cameras/camera_settings_result.html",
        {
            "success": success,
            "message": message if success else None,
            "error": message if not success else None,
        },
    )
    if success:
        # Camera is gone — refresh the list in place instead of a full reload
        response.headers["HX-Trigger"] = "camera-list-refresh"
    return response


@router.get(
    "/{camera_id}/panel",
    name="cameras.camera_panel",
    response_class=HTMLResponse,
)
async def camera_panel(
    camera_id: str,
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render camera detail panel (slide-out)."""
    context = await view_service.get_camera_panel_context(camera_id)
    if not context["camera"]:
        return templates.TemplateResponse(
            request,
            "partials/cameras/camera_not_found.html",
            {},
            status_code=404,
        )

    return templates.TemplateResponse(
        request,
        "partials/cameras/camera_panel.html",
        {**context},
    )


@router.get(
    "/{camera_safe_name}",
    name="cameras.camera_detail_page",
    response_class=HTMLResponse,
)
async def camera_detail_page(
    camera_safe_name: str,
    request: Request,
    templates: TemplatesDep,
    view_service: CamerasViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render camera detail page."""
    context = await view_service.get_camera_detail_context(camera_safe_name)
    if not context["camera"]:
        return templates.TemplateResponse(
            request,
            "pages/errors/404.html",
            {"title": "Not Found", "message": "Camera not found"},
            status_code=404,
        )

    return templates.TemplateResponse(
        request,
        "pages/camera_detail.html",
        {"user": user, **context},
    )
