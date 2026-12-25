"""Clip routes: footage saved around a trigger."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse

from app.web.auth import get_current_user, require_admin, require_admin_locked
from app.web.deps import ClipsViewDep, TemplatesDep
from app.web.query_params import ClipStatusFilter, PageNumber

router = APIRouter(tags=["clips"])


@router.get("", name="clips.clips_page", response_class=HTMLResponse)
async def clips_page(
    request: Request,
    templates: TemplatesDep,
    view_service: ClipsViewDep,
    camera_id: str | None = Query(None),
    status: ClipStatusFilter = None,
    page: PageNumber = 1,
    user: str = Depends(get_current_user),
) -> Response:
    """Render the clips page."""
    context = await view_service.get_clips_context(
        camera_id=camera_id or None, status=status, page=page
    )
    return templates.TemplateResponse(
        request, "pages/clips.html", {"user": user, **context}
    )


@router.get(
    "/partials/list", name="clips.clips_list_partial", response_class=HTMLResponse
)
async def clips_list_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: ClipsViewDep,
    camera_id: str | None = Query(None),
    status: ClipStatusFilter = None,
    page: PageNumber = 1,
    user: str = Depends(get_current_user),
) -> Response:
    """Render the clip list for HTMX updates."""
    context = await view_service.get_clips_context(
        camera_id=camera_id or None, status=status, page=page
    )
    return templates.TemplateResponse(
        request, "partials/clips/clip_list.html", {**context}
    )


@router.get("/create", name="clips.create_clip_panel", response_class=HTMLResponse)
async def create_clip_panel(
    request: Request,
    templates: TemplatesDep,
    view_service: ClipsViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render the save-a-clip panel."""
    return templates.TemplateResponse(
        request,
        "partials/clips/create_panel.html",
        await view_service.get_create_context(),
    )


@router.post("/create", name="clips.create_clip", response_class=HTMLResponse)
async def create_clip(
    request: Request,
    templates: TemplatesDep,
    view_service: ClipsViewDep,
    identifier: Annotated[str, Form()],
    past_minutes: Annotated[int, Form()],
    future_minutes: Annotated[int, Form()],
    camera_id: Annotated[str, Form()] = "",
    user: str = Depends(require_admin_locked),
) -> Response:
    """Save a clip by hand."""
    context, status_code = await view_service.create_clip(
        identifier=identifier,
        camera_id=camera_id,
        past_minutes=past_minutes,
        future_minutes=future_minutes,
    )
    return templates.TemplateResponse(
        request, "partials/clips/create_result.html", context, status_code=status_code
    )


@router.get("/settings", name="clips.clip_settings_panel", response_class=HTMLResponse)
async def clip_settings_panel(
    request: Request,
    templates: TemplatesDep,
    view_service: ClipsViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render the clip settings panel."""
    return templates.TemplateResponse(
        request,
        "partials/clips/clip_settings_panel.html",
        await view_service.get_clip_settings_context(),
    )


@router.post("/settings", name="clips.save_clip_settings", response_class=HTMLResponse)
async def save_clip_settings(
    request: Request,
    templates: TemplatesDep,
    view_service: ClipsViewDep,
    clip_retention_days: Annotated[str, Form()] = "",
    confirmed_days: Annotated[str, Form()] = "",
    user: str = Depends(require_admin_locked),
) -> Response:
    """Save the clip settings."""
    context, status_code = await view_service.save_clip_settings(
        clip_retention_days=clip_retention_days,
        confirmed_days=confirmed_days,
        updated_by=user,
    )
    return templates.TemplateResponse(
        request,
        "partials/clips/clip_settings_result.html",
        context,
        status_code=status_code,
    )


@router.get(
    "/{clip_id}/lightbox", name="clips.clip_lightbox", response_class=HTMLResponse
)
async def clip_lightbox(
    clip_id: str,
    request: Request,
    templates: TemplatesDep,
    view_service: ClipsViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render the player for one clip."""
    context = await view_service.get_lightbox_context(clip_id)
    if context is None:
        raise HTTPException(status_code=404, detail="Clip not found")
    return templates.TemplateResponse(request, "partials/clips/lightbox.html", context)


@router.get("/{clip_id}/video", name="clips.serve_clip")
async def serve_clip(
    clip_id: str,
    view_service: ClipsViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Serve a clip's video file."""
    found = await view_service.get_clip_file(clip_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Clip not found")
    file_path, filename = found
    return FileResponse(file_path, media_type="video/mp4", filename=filename)


@router.delete("/{clip_id}", name="clips.delete_clip")
async def delete_clip(
    clip_id: str,
    view_service: ClipsViewDep,
    user: str = Depends(require_admin_locked),
) -> Response:
    """Delete a clip and its file."""
    if not await view_service.delete_clip(clip_id, deleted_by=user):
        raise HTTPException(status_code=404, detail="Clip not found, or still saving")
    return Response(status_code=200)
