"""User service for user management operations."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.user_crud import user_crud
from app.db.post_commit import after_commit
from app.schemas.user_schema import UserRead
from app.services.core.admin_bootstrap_core_service import (
    CurrentPasswordError,
    CurrentPasswordLockedError,
    current_password_attempt,
    current_password_verified,
    sign_in_count_forgotten,
)
from app.utils.password_hash import verify_password


class UserCoreService:
    """Service for user management operations."""

    def __init__(self, db: AsyncSession):
        """Initialize with database session."""
        self.db = db

    async def get_all(self) -> list[UserRead]:
        """Get all users ordered by username."""
        return [UserRead.model_validate(u) for u in await user_crud.get_all(self.db)]

    async def get_by_id(self, user_id: int) -> UserRead | None:
        """Get a user by ID."""
        user = await user_crud.get(self.db, user_id)
        return UserRead.model_validate(user) if user is not None else None

    async def create(
        self, username: str, password: str, is_admin: bool = True
    ) -> UserRead:
        """Create a user on an admin-assigned password, which they must change at first sign-in.

        Like `update` and `delete`, it writes inside a savepoint: when it raises, nothing it did is
        left for the caller's transaction to commit."""
        async with self.db.begin_nested():
            user = await user_crud.create_user(
                self.db,
                username=username,
                password=password,
                is_admin=is_admin,
                must_change_password=True,
            )
            created = UserRead.model_validate(user)
        after_commit(self.db, lambda: sign_in_count_forgotten(created.id))
        return created

    async def update(
        self,
        user_id: int,
        *,
        username: str | None = None,
        password: str | None = None,
        is_admin: bool | None = None,
    ) -> UserRead | None:
        """Update an existing user.

        A password set here is an admin's reset: temporary, so the user must change it at the next
        sign-in (FLEET-ADMIN-BOOTSTRAP-STANDARD §5). A user changes their own at /account/password.
        """
        user = await user_crud.get(self.db, user_id)
        if not user:
            return None

        async with self.db.begin_nested():
            user = await user_crud.update_user(
                self.db,
                user,
                username=username,
                password=password,
                is_admin=is_admin,
                must_change_password=True if password is not None else None,
            )
            updated = UserRead.model_validate(user)
        if password is not None:
            # The new password must work now, whatever a stranger's guesses locked before it.
            after_commit(self.db, lambda: sign_in_count_forgotten(user_id))
        return updated

    async def gives_access(
        self, user_id: int, *, password: str | None, is_admin: bool
    ) -> bool:
        """Whether this edit lets someone sign in on a password its editor chose, or makes someone
        an administrator."""
        if password:
            return True
        user = await user_crud.get(self.db, user_id)
        return is_admin and user is not None and not user.is_admin

    async def confirm_password(self, username: str, current_password: str) -> None:
        """Raise CurrentPasswordError unless this is the user's password.

        Counted by the lockout of the password change page, before the comparison: the two share
        one count for an account, so a stolen session gets no second set of guesses here.
        """
        user = await user_crud.get_by_username_for_update(self.db, username)
        if user is None:
            raise CurrentPasswordError
        locked = await current_password_attempt(self.db, username, user.password_hash)
        if locked:
            raise CurrentPasswordLockedError(locked)
        if not await asyncio.to_thread(
            verify_password, current_password, user.password_hash
        ):
            raise CurrentPasswordError
        await current_password_verified(self.db, username, user.password_hash)

    async def delete(self, user_id: int) -> bool:
        """Delete a user by ID. Returns True if deleted, False if not found."""
        async with self.db.begin_nested():
            user = await user_crud.delete(self.db, id=user_id)
        return user is not None

    async def count(self) -> int:
        """Count total users."""
        return await user_crud.count(self.db)

    async def retired_env_logins(self) -> list[str]:
        """Accounts left by the retired env-credential login, which cannot sign in yet."""
        return await user_crud.get_retired_env_logins(self.db)

    async def is_last_admin(self, user_id: int) -> bool:
        """True when this user is the only administrator: demoting or deleting them locks
        everyone out of user management (reset-password restores a login, not the role)."""
        user = await user_crud.get(self.db, user_id)
        if user is None or not user.is_admin:
            return False
        return await user_crud.count_admins(self.db) <= 1

    async def username_exists(
        self, username: str, exclude_id: int | None = None
    ) -> bool:
        """Whether another user already holds this login (optionally excluding one user ID).

        Logins compare by their stripped form, which is a login's identity: `bob` is taken while
        ` bob` exists."""
        ids = await user_crud.ids_with_login(self.db, username)
        return any(found != exclude_id for found in ids)
