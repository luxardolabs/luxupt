"""API key routes: create and revoke the keys machine callers use. Administrators only."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from app.web.auth import require_admin, require_admin_locked
from app.web.deps import ApiKeysViewDep, TemplatesDep
from app.web.query_params import StoredInt

router = APIRouter(tags=["api-keys"])


@router.get("", name="api_keys.keys_page", response_class=HTMLResponse)
async def keys_page(
    request: Request,
    templates: TemplatesDep,
    view_service: ApiKeysViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render the API keys page."""
    context = await view_service.get_keys_context()
    return templates.TemplateResponse(
        request, "pages/api_keys.html", {"user": user, **context}
    )


@router.get(
    "/partials/list", name="api_keys.keys_list_partial", response_class=HTMLResponse
)
async def keys_list_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: ApiKeysViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render the key list for HTMX updates."""
    context = await view_service.get_keys_context()
    return templates.TemplateResponse(
        request, "partials/system/api_keys_list.html", context
    )


@router.get(
    "/partials/form", name="api_keys.key_form_panel", response_class=HTMLResponse
)
async def key_form_panel(
    request: Request,
    templates: TemplatesDep,
    view_service: ApiKeysViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render the new key panel."""
    return templates.TemplateResponse(
        request,
        "partials/system/api_key_form_panel.html",
        await view_service.get_form_context(),
    )


@router.post("", name="api_keys.create_key", response_class=HTMLResponse)
async def create_key(
    request: Request,
    templates: TemplatesDep,
    view_service: ApiKeysViewDep,
    name: Annotated[str, Form()],
    all_cameras: Annotated[bool, Form()] = False,  # an unticked box is omitted
    camera_ids: Annotated[list[str] | None, Form()] = None,
    user: str = Depends(require_admin_locked),
) -> Response:
    """Create a key and show it, once."""
    context, status_code = await view_service.create_key(
        name=name, all_cameras=all_cameras, camera_ids=camera_ids or []
    )
    response = templates.TemplateResponse(
        request,
        "partials/system/api_key_result.html",
        context,
        status_code=status_code,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.delete("/{api_key_id}", name="api_keys.revoke_key", response_class=HTMLResponse)
async def revoke_key(
    api_key_id: StoredInt,
    request: Request,
    templates: TemplatesDep,
    view_service: ApiKeysViewDep,
    user: str = Depends(require_admin_locked),
) -> Response:
    """Revoke a key; it stops working at once."""
    context = await view_service.revoke_key(api_key_id)
    if context is None:
        raise HTTPException(status_code=404, detail="API key not found")
    return templates.TemplateResponse(
        request, "partials/system/api_keys_list.html", context
    )
