"""Users view service for preparing user management template data."""

import logging
from typing import Any
from urllib.parse import urlencode

from fastapi import Request

from app.services.core.admin_bootstrap_core_service import (
    MIN_PASSWORD_LENGTH,
    CurrentPasswordError,
    CurrentPasswordLockedError,
    login_policy_problem,
)
from app.services.core.user_core_service import UserCoreService
from app.services.views._system_tabs import system_tabs
from app.utils.error_text import shown_error
from app.utils.password_hash import can_hash
from app.utils.route_paths import route_paths

logger = logging.getLogger(__name__)

STALE_USER = (
    "This user changed or was removed after you opened this. Close it, reload the list and "
    "try again."
)


class UsersViewService:
    """Prepares data and handles logic for user management pages."""

    def __init__(self, user_service: UserCoreService, request: Request):
        """Initialize with core user service, and the request URLs are resolved through."""
        self.path = route_paths(request.app)
        self.user_service = user_service
        self.session_user_id: int | None = getattr(
            request.state, "session_user_id", None
        )

    async def get_users_context(self) -> dict[str, Any]:
        """Get context for users list page."""
        users = await self.user_service.get_all()
        form = str(self.path("system.user_form_panel"))
        return {
            "users": users,
            "tabs": system_tabs(self.path, session_is_admin=True),
            "user_form_url": form,
            # Each row carries its own Edit and Delete targets (fw.urls_from_route_names).
            "user_rows": [
                {
                    "user": u,
                    "edit_url": f"{form}?{urlencode({'user_id': u.id})}",
                    "delete_url": str(
                        self.path("system.user_delete_confirm_panel", user_id=str(u.id))
                    ),
                }
                for u in users
            ],
        }

    def form_result_context(
        self,
        *,
        success: bool,
        message: str | None = None,
        errors: list[str] | None = None,
        action_label: str = "",
    ) -> dict[str, Any]:
        """What the create/update/delete result partial renders; a success reloads the list and
        turns off the panel's button, named `action_label`."""
        return {
            "success": success,
            "message": message,
            "errors": errors,
            "action_label": action_label,
            "users_list_url": str(self.path("system.users_list_partial")),
        }

    def form_result_headers(self, status_code: int) -> dict[str, str] | None:
        """The marker the page needs to show a 5xx answer (app/static/js/htmx-error-swap.js)."""
        return {"HX-Error-Swap": "true"} if status_code >= 500 else None

    async def get_user_form_context(self, user_id: int | None = None) -> dict[str, Any]:
        """Get context for user create/edit form."""
        edit_user = None
        if user_id:
            edit_user = await self.user_service.get_by_id(user_id)
        return {
            "edit_user": edit_user,
            "editing_own_account": edit_user is not None
            and self._is_own_account(edit_user.id),
            "account_password_url": str(self.path("account.change_password_page")),
            # Route knowledge lives in the view (fw.url_assembly_in_view); create and edit
            # post to different endpoints.
            "user_form_post_url": str(
                self.path("system.update_user", user_id=edit_user.id)
                if edit_user
                else self.path("system.create_user")
            ),
        }

    async def get_delete_confirm_context(self, user_id: int) -> dict[str, Any]:
        """Get context for delete confirmation panel."""
        delete_user = await self.user_service.get_by_id(user_id)
        user_count = await self.user_service.count()
        return {
            "delete_user": delete_user,
            "user_count": user_count,
            # The view assembles URLs (fw.no_template_logic). None when the user is gone —
            # the template already branches on delete_user, and mypy caught that this was
            # not guarded: a deleted/unknown id would have raised here.
            "user_delete_url": str(
                self.path("system.delete_user", user_id=delete_user.id)
            )
            + "?"
            + urlencode({"user_fingerprint": delete_user.user_fingerprint})
            if delete_user
            else None,
        }

    async def refuse_stale_user(
        self, user_id: int, user_fingerprint: str
    ) -> tuple[list[str], int]:
        """Refuse a form or panel opened on a user who is gone (their id perhaps given to another)
        or given another name or role since. Returns (error messages, HTTP status), as `confirm_new_user` does.

        Read in the transaction that then writes, so nothing changes in between."""
        user = await self.user_service.get_by_id(user_id)
        if user is None or user.user_fingerprint != user_fingerprint:
            return [STALE_USER], 409
        return [], 200

    async def validate_user_create(
        self,
        username: str,
        password: str,
        confirm_password: str,
    ) -> list[str]:
        """Validate user creation input. Returns list of error messages."""
        errors = []

        # Username validation
        username = username.strip()
        if not username:
            errors.append("Username is required")
        elif problem := login_policy_problem(username):
            errors.append(f"Username refused: {problem}")
        elif await self.user_service.username_exists(username):
            errors.append("Username already exists")

        # Password validation
        if not password:
            errors.append("Password is required")
        elif password != confirm_password:
            errors.append("Passwords do not match")
        elif len(password) < MIN_PASSWORD_LENGTH:
            errors.append(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
        elif not can_hash(password):
            errors.append("Password holds a character that cannot be stored")

        if errors:
            logger.debug(
                "Validation errors", extra={"errors": errors, "username": username}
            )

        return errors

    async def validate_user_update(
        self,
        user_id: int,
        username: str,
        password: str,
        confirm_password: str,
    ) -> list[str]:
        """Validate user update input. Returns list of error messages."""
        errors = []

        # Your own password is changed in one place, the account page.
        if password and self._is_own_account(user_id):
            account_page = self.path("account.change_password_page")
            return [f"Change your own password at {account_page}"]

        # Username validation. A login's stripped form is its identity. The stored login, submitted
        # stripped-equal, is unchanged: it stays editable without the policy /setup enforces, which
        # holds every rename. Either way no other user may hold the same identity.
        username = username.strip()
        current = await self.user_service.get_by_id(user_id)
        unchanged = current is not None and username == current.username.strip()
        if not username:
            errors.append("Username is required")
        elif not unchanged and (problem := login_policy_problem(username)):
            errors.append(f"Username refused: {problem}")
        elif await self.user_service.username_exists(username, exclude_id=user_id):
            errors.append("Username already exists")

        # Password validation (only if provided)
        if (password or confirm_password) and password != confirm_password:
            errors.append("Passwords do not match")
        elif password and len(password) < MIN_PASSWORD_LENGTH:
            errors.append(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
        elif not can_hash(password):
            errors.append("Password holds a character that cannot be stored")

        return errors

    async def confirm_new_user(
        self, acting_admin: str, current_password: str
    ) -> tuple[list[str], int]:
        """Check the acting administrator's own password before a user is created.

        A stolen session can use this form, and a new administrator would outlive it. Returns
        (error messages, HTTP status); no message when it may go on."""
        if not current_password:
            return ["Enter your own password to add a user"], 400
        try:
            await self.user_service.confirm_password(acting_admin, current_password)
        except CurrentPasswordLockedError as exc:
            return [str(exc)], 429
        except CurrentPasswordError:
            return ["Your own password is not correct"], 403
        return [], 200

    async def confirm_user_edit(
        self,
        user_id: int,
        *,
        password: str,
        is_admin: bool,
        acting_admin: str,
        current_password: str,
    ) -> tuple[list[str], int]:
        """`confirm_new_user` for an edit, asked only when it sets a password or makes someone an
        administrator."""
        if not await self.user_service.gives_access(
            user_id, password=password, is_admin=is_admin
        ):
            return [], 200
        if not current_password:
            return [
                "Enter your own password to set a password or make someone an administrator"
            ], 400
        return await self.confirm_new_user(acting_admin, current_password)

    def _is_own_account(self, user_id: int) -> bool:
        """Whether this row is the signed-in user's, by the id the session check resolved.

        Names can move between rows after that check commits, so a name never decides this. With
        no id on the request, the row counts as the caller's own and the password is refused.
        """
        return self.session_user_id is None or self.session_user_id == user_id

    async def create_user(
        self,
        username: str,
        password: str,
        is_admin: bool,
    ) -> tuple[bool, str, str | None]:
        """Create a new user. Returns (success, message, created username)."""
        username = username.strip()
        try:
            user = await self.user_service.create(
                username=username,
                password=password,
                is_admin=is_admin,
            )
            return True, f"User '{username}' created successfully", user.username
        except Exception as e:
            logger.exception("Failed to create user", extra={"username": username})
            return False, f"User not created. {shown_error(e)}", None

    async def update_user(
        self,
        user_id: int,
        username: str,
        password: str | None,
        is_admin: bool,
    ) -> tuple[int, str]:
        """Update an existing user. Returns (HTTP status, message); 200 is a save.

        The login is stored stripped, its identity: a stored login with surrounding spaces is
        normalised by its next save."""
        username = username.strip()
        if not is_admin and await self.user_service.is_last_admin(user_id):
            return 400, "Cannot remove the last administrator"
        try:
            user = await self.user_service.update(
                user_id,
                username=username,
                password=password if password else None,
                is_admin=is_admin,
            )
            if not user:
                return 400, "User not found"
            return 200, f"User '{username}' updated successfully"
        except Exception as e:
            logger.exception("Failed to update user", extra={"user_id": user_id})
            return 500, f"User not saved. {shown_error(e)}"

    async def delete_user(self, user_id: int) -> tuple[int, str]:
        """Delete a user. Returns (HTTP status, message); 200 is a delete."""
        # Prevent deleting the last user
        user_count = await self.user_service.count()
        if user_count <= 1:
            return 400, "Cannot delete the last user"
        if await self.user_service.is_last_admin(user_id):
            return 400, "Cannot delete the last administrator"

        # Get user info before deletion for message
        user = await self.user_service.get_by_id(user_id)
        username = user.username if user else "unknown"

        try:
            deleted = await self.user_service.delete(user_id)
            if not deleted:
                return 400, "User not found"
            return 200, f"User '{username}' deleted successfully"
        except Exception as e:
            logger.exception("Failed to delete user", extra={"user_id": user_id})
            return 500, f"User not deleted. {shown_error(e)}"
