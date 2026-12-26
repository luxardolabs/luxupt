"""System and settings routes."""

import logging
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse

from app.core import config
from app.web.auth import get_current_user, require_admin, require_admin_locked
from app.web.deps import SystemViewDep, TemplatesDep, UsersViewDep
from app.web.main import get_start_time
from app.web.query_params import IntFilter, PageNumber, StoredInt

logger = logging.getLogger(__name__)

router = APIRouter(tags=["system"])


@router.get("", name="system.system_page", response_class=HTMLResponse)
async def system_page(
    request: Request,
    templates: TemplatesDep,
    view_service: SystemViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render the system status page."""
    context = await view_service.get_system_context()

    return templates.TemplateResponse(
        request,
        "pages/system.html",
        {"user": user, **context},
    )


@router.get("/activity", name="system.activity_log_page", response_class=HTMLResponse)
async def activity_log_page(
    request: Request,
    templates: TemplatesDep,
    view_service: SystemViewDep,
    show: str = Query("problems"),
    period: str = Query("7d"),
    camera_id: str | None = Query(None),
    page: PageNumber = 1,
    user: str = Depends(get_current_user),
) -> Response:
    """Render the activity log page."""
    context = await view_service.get_activity_log_context(
        show=show,
        period=period,
        camera_id=camera_id if camera_id else None,
        page=page,
    )

    return templates.TemplateResponse(
        request,
        "pages/activity.html",
        {"user": user, **context},
    )


@router.get(
    "/partials/activity",
    name="system.activity_feed_partial",
    response_class=HTMLResponse,
)
async def activity_feed_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: SystemViewDep,
    show: str = Query("problems"),
    period: str = Query("7d"),
    camera_id: str | None = Query(None),
    page: PageNumber = 1,
    user: str = Depends(get_current_user),
) -> Response:
    """Render activity feed partial for HTMX updates."""
    context = await view_service.get_activity_log_context(
        show=show,
        period=period,
        camera_id=camera_id if camera_id else None,
        page=page,
    )

    return templates.TemplateResponse(
        request,
        "partials/activity/activity_feed.html",
        {**context},
    )


# =============================================================================
# About page
# =============================================================================


@router.get("/components", name="system.components_page", response_class=HTMLResponse)
async def components_page(
    request: Request,
    templates: TemplatesDep,
    view_service: SystemViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render the component library page (dev mode only)."""
    if config.LOG_LEVEL != "DEBUG":
        raise HTTPException(status_code=404, detail="Not found")

    return templates.TemplateResponse(
        request,
        "pages/components.html",
        {"user": user, **view_service.get_components_context()},
    )


@router.get(
    "/components/panel-demo",
    name="system.components_panel_demo",
    response_class=HTMLResponse,
)
async def components_panel_demo(
    request: Request,
    templates: TemplatesDep,
    variant: str = "drawer",
    user: str = Depends(get_current_user),
) -> Response:
    """Demo panel for the component showcase (dev mode only).

    Loaded via HTMX by panel_trigger so the fixed-overlay panel macros
    (panel_shell / panel_backdrop / panel_drawer) are exercised for real."""
    if config.LOG_LEVEL != "DEBUG":
        raise HTTPException(status_code=404, detail="Not found")

    return templates.TemplateResponse(
        request,
        "partials/system/components_panel_demo.html",
        {"user": user, "variant": variant},
    )


@router.get("/about", name="system.about_page", response_class=HTMLResponse)
async def about_page(
    request: Request,
    templates: TemplatesDep,
    view_service: SystemViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render the about page with all data loaded at once."""
    start_time = get_start_time(request)
    uptime_seconds = (datetime.now(UTC) - start_time).total_seconds()

    context = await view_service.get_about_context(uptime_seconds)

    return templates.TemplateResponse(
        request,
        "pages/about.html",
        {"user": user, **context},
    )


# =============================================================================
# User Management
# =============================================================================


@router.get("/users", name="system.users_page", response_class=HTMLResponse)
async def users_page(
    request: Request,
    templates: TemplatesDep,
    view_service: UsersViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render the user management page."""
    context = await view_service.get_users_context()

    return templates.TemplateResponse(
        request,
        "pages/users.html",
        {"user": user, **context},
    )


@router.get(
    "/partials/users", name="system.users_list_partial", response_class=HTMLResponse
)
async def users_list_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: UsersViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render the users list partial for HTMX updates."""
    context = await view_service.get_users_context()

    return templates.TemplateResponse(
        request,
        "partials/system/users_list.html",
        {**context},
    )


@router.get(
    "/partials/user-form", name="system.user_form_panel", response_class=HTMLResponse
)
async def user_form_panel(
    request: Request,
    templates: TemplatesDep,
    view_service: UsersViewDep,
    user_id: IntFilter = None,
    user: str = Depends(require_admin),
) -> Response:
    """Render the user create/edit form panel."""
    context = await view_service.get_user_form_context(user_id)

    return templates.TemplateResponse(
        request,
        "partials/system/user_form_panel.html",
        {**context},
    )


@router.post("/users", name="system.create_user", response_class=HTMLResponse)
async def create_user(
    request: Request,
    templates: TemplatesDep,
    view_service: UsersViewDep,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    confirm_password: Annotated[str, Form()],
    is_admin: Annotated[bool, Form()] = False,  # an unticked box is omitted
    current_password: Annotated[str, Form()] = "",
    user: str = Depends(require_admin_locked),
) -> Response:
    """Create a new user. Asks for the acting administrator's own password."""
    logger.debug(
        "Create user request",
        extra={
            "username": username,
            "is_admin": is_admin,
            "password_length": len(password),
        },
    )
    # Validate via view service
    errors = await view_service.validate_user_create(
        username, password, confirm_password
    )

    status_code = 400
    if not errors:
        errors, status_code = await view_service.confirm_new_user(
            user, current_password
        )
    if errors:
        return templates.TemplateResponse(
            request,
            "partials/system/user_form_result.html",
            view_service.form_result_context(success=False, errors=errors),
            status_code=status_code,
        )

    # Create via view service
    success, message, new_username = await view_service.create_user(
        username, password, is_admin
    )
    status_code = 200 if success else 500

    if success and new_username:
        logger.info(
            "User created", extra={"username": new_username, "created_by": user}
        )

    return templates.TemplateResponse(
        request,
        "partials/system/user_form_result.html",
        view_service.form_result_context(
            success=success,
            message=message if success else None,
            errors=[message] if not success else None,
            action_label="Create User",
        ),
        status_code=status_code,
        headers=view_service.form_result_headers(status_code),
    )


@router.post("/users/{user_id}", name="system.update_user", response_class=HTMLResponse)
async def update_user(
    user_id: StoredInt,
    request: Request,
    templates: TemplatesDep,
    view_service: UsersViewDep,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()] = "",
    confirm_password: Annotated[str, Form()] = "",
    is_admin: Annotated[bool, Form()] = False,  # an unticked box is omitted
    current_password: Annotated[str, Form()] = "",
    user_fingerprint: Annotated[str, Form()] = "",
    user: str = Depends(require_admin_locked),
) -> Response:
    """Update the user the form was opened on. Setting a password or granting administrator asks
    for the acting administrator's own password."""
    errors, status_code = await view_service.refuse_stale_user(
        user_id, user_fingerprint
    )
    if not errors:
        errors = await view_service.validate_user_update(
            user_id, username, password, confirm_password
        )
        status_code = 400
    if not errors:
        errors, status_code = await view_service.confirm_user_edit(
            user_id,
            password=password,
            is_admin=is_admin,
            acting_admin=user,
            current_password=current_password,
        )
    if errors:
        return templates.TemplateResponse(
            request,
            "partials/system/user_form_result.html",
            view_service.form_result_context(success=False, errors=errors),
            status_code=status_code,
        )

    # Update via view service
    status_code, message = await view_service.update_user(
        user_id, username, password if password else None, is_admin
    )
    success = status_code == 200

    if success:
        logger.info(
            "User updated",
            extra={"user_id": user_id, "username": username, "updated_by": user},
        )

    return templates.TemplateResponse(
        request,
        "partials/system/user_form_result.html",
        view_service.form_result_context(
            success=success,
            message=message if success else None,
            errors=[message] if not success else None,
            action_label="Save",
        ),
        status_code=status_code,
        headers=view_service.form_result_headers(status_code),
    )


@router.get(
    "/partials/user-delete-confirm/{user_id}",
    name="system.user_delete_confirm_panel",
    response_class=HTMLResponse,
)
async def user_delete_confirm_panel(
    user_id: StoredInt,
    request: Request,
    templates: TemplatesDep,
    view_service: UsersViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render the delete confirmation panel."""
    context = await view_service.get_delete_confirm_context(user_id)

    return templates.TemplateResponse(
        request,
        "partials/system/user_delete_confirm.html",
        {**context},
    )


@router.delete(
    "/users/{user_id}", name="system.delete_user", response_class=HTMLResponse
)
async def delete_user(
    user_id: StoredInt,
    request: Request,
    templates: TemplatesDep,
    view_service: UsersViewDep,
    user_fingerprint: str = "",
    user: str = Depends(require_admin_locked),
) -> Response:
    """Delete the user the panel was opened on."""
    errors, status_code = await view_service.refuse_stale_user(
        user_id, user_fingerprint
    )
    if errors:
        message = errors[0]
    else:
        # Delete via view service (handles last-user check)
        status_code, message = await view_service.delete_user(user_id)
    success = status_code == 200

    if success:
        logger.info("User deleted", extra={"user_id": user_id, "deleted_by": user})

    return templates.TemplateResponse(
        request,
        "partials/system/user_form_result.html",
        view_service.form_result_context(
            success=success,
            message=message if success else None,
            errors=[message] if not success else None,
            action_label="Delete User",
        ),
        status_code=status_code,
        headers=view_service.form_result_headers(status_code),
    )


# =============================================================================
# Backup Settings
# =============================================================================


@router.get(
    "/partials/backup-settings",
    name="system.backup_settings_panel",
    response_class=HTMLResponse,
)
async def backup_settings_panel(
    request: Request,
    templates: TemplatesDep,
    view_service: SystemViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render the backup settings panel for HTMX."""
    context = await view_service.get_backup_settings_context()

    return templates.TemplateResponse(
        request,
        "partials/system/backup_settings_panel.html",
        {**context},
    )


@router.post(
    "/backup-settings",
    name="system.update_backup_settings",
    response_class=HTMLResponse,
)
async def update_backup_settings(
    request: Request,
    templates: TemplatesDep,
    view_service: SystemViewDep,
    enabled: Annotated[str | None, Form()] = None,
    retention: Annotated[int | None, Form()] = None,
    interval_hours: Annotated[int | None, Form()] = None,
    backup_dir: Annotated[str, Form()] = "backups",
    user: str = Depends(require_admin_locked),
) -> Response:
    """Update backup settings."""
    context, status_code = await view_service.save_backup_settings(
        enabled=enabled,
        retention=retention,
        interval_hours=interval_hours,
        backup_dir=backup_dir,
        updated_by=user,
    )
    return templates.TemplateResponse(
        request,
        "partials/system/backup_form_result.html",
        context,
        status_code=status_code,
    )


@router.post("/backups", name="system.start_backup", response_class=HTMLResponse)
async def start_backup(
    request: Request,
    templates: TemplatesDep,
    view_service: SystemViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Start a database backup and answer at once; the panel then asks how it is going."""
    return templates.TemplateResponse(
        request,
        "partials/system/backup_run.html",
        view_service.start_backup(requested_by=user),
    )


@router.get(
    "/partials/backup-run", name="system.backup_run", response_class=HTMLResponse
)
async def backup_run(
    request: Request,
    templates: TemplatesDep,
    view_service: SystemViewDep,
    user: str = Depends(require_admin),
) -> Response:
    """Render how the latest database backup ended, or nothing (204) while it runs."""
    context = view_service.get_backup_run_context()
    if context is None:
        return Response(status_code=204)
    return templates.TemplateResponse(
        request,
        "partials/system/backup_run.html",
        context,
    )
