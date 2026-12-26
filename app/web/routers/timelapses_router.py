"""Timelapse routes."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse

from app.web.auth import get_current_user, require_admin, require_admin_locked
from app.web.deps import TemplatesDep, TimelapsesViewDep
from app.web.query_params import (
    IntervalSeconds,
    IntFilter,
    IsoDateString,
    PageNumber,
    StoredInt,
    TimelapseStatusFilter,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["timelapses"])


@router.get("", name="timelapses.timelapses_page", response_class=HTMLResponse)
async def timelapses_page(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    camera: str | None = Query(None),
    date_str: Annotated[IsoDateString, Query(alias="date")] = None,
    interval: IntFilter = None,
    status: TimelapseStatusFilter = None,
    page: PageNumber = 1,
    user: str = Depends(get_current_user),
) -> Response:
    """Render the timelapses browser page."""
    # Handle empty strings from form

    context = await view_service.get_browser_context(
        camera=camera if camera else None,
        date_str=date_str if date_str else None,
        interval=interval,
        status=status if status else None,
        page=page,
    )

    return templates.TemplateResponse(
        request,
        "pages/timelapses.html",
        {"user": user, **context},
    )


@router.get(
    "/create", name="timelapses.create_timelapse_panel", response_class=HTMLResponse
)
async def create_timelapse_panel(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    camera: str | None = Query(None),
    user: str = Depends(require_admin),
) -> Response:
    """Render the create timelapse panel (loaded via HTMX)."""
    context = await view_service.get_create_timelapse_context(camera=camera)

    return templates.TemplateResponse(
        request,
        "partials/timelapses/create_panel.html",
        {"user": user, **context},
    )


@router.get(
    "/historical",
    name="timelapses.historical_timelapse_panel",
    response_class=HTMLResponse,
)
async def historical_timelapse_panel(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render the historical-timelapse creation panel.

    One bootstrap call to Protect populates the recording ranges for ALL
    cameras at render time. The template displays a per-camera summary so
    the operator can see what dates are available for each camera before
    submitting a job.
    """
    context = await view_service.get_historical_panel_context()

    return templates.TemplateResponse(
        request,
        "partials/timelapses/historical_panel.html",
        {"user": user, **context},
    )


@router.post(
    "/historical",
    name="timelapses.create_historical_timelapse",
    response_class=HTMLResponse,
)
async def create_historical_timelapse(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    camera_id: str = Form(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    interval: str = Form(...),
    output_mode: str = Form(default="per_day"),  # per_day | combined
    keep_images: str | None = Form(default=None),
    recreate_existing: str | None = Form(default=None),
    user: str = Depends(require_admin_locked),
) -> Response:
    """Create one or more historical timelapse jobs.

    output_mode='per_day' creates one job per day in the range (each becomes its
    own daily MP4 via the existing assembly).

    output_mode='combined' creates one job spanning the full range — the
    JobProcessor will route it to the combined-assembly path which globs frames
    across all day directories.
    """
    context = await view_service.create_historical_jobs(
        camera_id=camera_id,
        start_date=start_date,
        end_date=end_date,
        start_time=start_time,
        end_time=end_time,
        interval=interval,
        output_mode=output_mode,
        keep_images=keep_images,
        recreate_existing=recreate_existing,
    )
    return templates.TemplateResponse(
        request,
        "partials/timelapses/create_result.html",
        {**context},
    )


@router.post("/create", name="timelapses.create_timelapse", response_class=HTMLResponse)
async def create_timelapse(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    camera_id: Annotated[str, Form()],
    interval: Annotated[IntervalSeconds, Form()],
    date_str: Annotated[IsoDateString, Form(alias="date")] = None,
    start_date: Annotated[IsoDateString, Form()] = None,
    end_date: Annotated[IsoDateString, Form()] = None,
    user: str = Depends(require_admin_locked),
) -> Response:
    """Create a timelapse job from captured images: of one day (`date`), or one video of every day
    from `start_date` to `end_date`."""
    context = await view_service.create_from_captured_images(
        camera_id=camera_id,
        date_str=date_str,
        start_date=start_date,
        end_date=end_date,
        interval=interval,
    )
    return templates.TemplateResponse(
        request,
        "partials/timelapses/create_result.html",
        {**context},
    )


@router.get(
    "/partials/dates",
    name="timelapses.dates_select_partial",
    response_class=HTMLResponse,
)
async def dates_select_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    camera_id: str | None = Query(None),
    by_range: bool = Query(False),
    user: str = Depends(get_current_user),
) -> Response:
    """Return the create panel's day or range fields for a camera."""
    context = await view_service.get_dates_context(camera_id, by_range=by_range)

    return templates.TemplateResponse(
        request,
        "partials/timelapses/date_select.html",
        {**context},
    )


@router.get(
    "/partials/intervals",
    name="timelapses.intervals_select_partial",
    response_class=HTMLResponse,
)
async def intervals_select_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    camera_id: str | None = Query(None),
    date_str: Annotated[IsoDateString, Query(alias="date")] = None,
    start_date: Annotated[IsoDateString, Query()] = None,
    end_date: Annotated[IsoDateString, Query()] = None,
    interval: IntFilter = None,
    user: str = Depends(get_current_user),
) -> Response:
    """Return interval select options for a camera and a day or range of days."""
    context = await view_service.get_intervals_context(
        camera_id,
        date_str=date_str,
        start_date=start_date,
        end_date=end_date,
        interval=interval,
    )

    return templates.TemplateResponse(
        request,
        "partials/timelapses/interval_select.html",
        {**context},
    )


@router.get(
    "/partials/preview", name="timelapses.preview_partial", response_class=HTMLResponse
)
async def preview_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    camera_id: str | None = Query(None),
    date_str: Annotated[IsoDateString, Query(alias="date")] = None,
    start_date: Annotated[IsoDateString, Query()] = None,
    end_date: Annotated[IsoDateString, Query()] = None,
    interval: IntFilter = None,
    user: str = Depends(get_current_user),
) -> Response:
    """Return preview of timelapse to be created."""

    context = await view_service.get_preview_context(
        camera_id,
        date_str=date_str,
        start_date=start_date,
        end_date=end_date,
        interval=interval,
    )

    return templates.TemplateResponse(
        request,
        "partials/timelapses/preview.html",
        {**context},
    )


@router.get(
    "/partials/list",
    name="timelapses.timelapse_list_partial",
    response_class=HTMLResponse,
)
async def timelapse_list_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    camera: str | None = Query(None),
    date_str: Annotated[IsoDateString, Query(alias="date")] = None,
    interval: IntFilter = None,
    status: TimelapseStatusFilter = None,
    page: PageNumber = 1,
    user: str = Depends(get_current_user),
) -> Response:
    """Render timelapse list partial for HTMX updates."""
    # Handle empty strings from form

    context = await view_service.get_browser_context(
        camera=camera if camera else None,
        date_str=date_str if date_str else None,
        interval=interval,
        status=status if status else None,
        page=page,
    )

    return templates.TemplateResponse(
        request,
        "partials/timelapses/timelapse_list.html",
        {**context},
    )


@router.get(
    "/partials/stats", name="timelapses.stats_partial", response_class=HTMLResponse
)
async def stats_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render stats partial for HTMX polling."""
    context = await view_service.get_stats_context()

    return templates.TemplateResponse(
        request,
        "partials/timelapses/stats.html",
        {**context},
    )


@router.get(
    "/{timelapse_id}/lightbox",
    name="timelapses.timelapse_lightbox",
    response_class=HTMLResponse,
)
async def timelapse_lightbox(
    timelapse_id: StoredInt,
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render timelapse lightbox for video viewing."""
    context = await view_service.get_lightbox_context(timelapse_id)

    if not context["timelapse"]:
        raise HTTPException(status_code=404, detail="Timelapse not found")

    return templates.TemplateResponse(
        request,
        "partials/timelapses/lightbox.html",
        {**context},
    )


@router.get("/{timelapse_id}/video", name="timelapses.serve_timelapse_video")
async def serve_timelapse_video(
    timelapse_id: StoredInt,
    view_service: TimelapsesViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Serve timelapse video file."""
    file_path, filename = await view_service.get_video_path(timelapse_id)

    if not file_path:
        raise HTTPException(status_code=404, detail="Timelapse not found")

    return FileResponse(
        file_path,
        media_type="video/mp4",
        filename=filename,
    )


@router.get("/{timelapse_id}/thumbnail", name="timelapses.serve_timelapse_thumbnail")
async def serve_timelapse_thumbnail(
    timelapse_id: StoredInt,
    view_service: TimelapsesViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Serve timelapse thumbnail image."""
    return await view_service.serve_thumbnail(timelapse_id)


@router.delete(
    "/{timelapse_id}", name="timelapses.delete_timelapse", response_class=HTMLResponse
)
async def delete_timelapse(
    timelapse_id: StoredInt,
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(require_admin_locked),
) -> Response:
    """Delete a timelapse (database record and files)."""
    # Deletion + the OOB stats context the fragment re-renders are one view operation.
    context = await view_service.delete_timelapse_and_build_stats(timelapse_id)
    return templates.TemplateResponse(
        request,
        "partials/timelapses/stats_oob.html",
        {**context},
    )
