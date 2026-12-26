"""CRUD operations for User model."""

from datetime import UTC, datetime

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.base_crud import CRUDBase
from app.models.user_model import User, new_session_version
from app.schemas.user_schema import UserCreate
from app.utils.password_hash import hash_password, verify_password

# Argon2 for new passwords, legacy bcrypt still verifiable — see app/utils/password_hash.py
# for why this no longer goes through passlib's argon2 handler.


def login_matches(login: str) -> ColumnElement[bool]:
    """The user who signs in as `login`. Logins are stored stripped, and the database allows one
    per stripped spelling (`ix_users_login_identity`), so `bob `, `\tbob` and `bob` are one login:
    every lookup by login (sign-in, the session check, the admin form's uniqueness, the recovery
    CLI, /setup and /account/password) matches the stripped login exactly."""
    matches: ColumnElement[bool] = User.username == login.strip()
    return matches


class CRUDUser(CRUDBase[User, UserCreate, UserCreate]):
    """CRUD operations for User model."""

    async def get_all(self, db: AsyncSession) -> list[User]:
        """Get all users ordered by username."""
        # unbounded-reads: the sign-in accounts of one install, created by its admin: a handful (added 2026-10-30)
        result = await db.execute(select(User).order_by(User.username))
        return list(result.scalars().all())

    async def get_by_username(self, db: AsyncSession, username: str) -> User | None:
        """The user who signs in as `username` (`login_matches`)."""
        result = await db.execute(select(User).where(login_matches(username)))
        return result.scalar_one_or_none()

    async def create_user(
        self,
        db: AsyncSession,
        *,
        username: str,
        password: str,
        is_admin: bool = True,
        must_change_password: bool = False,
    ) -> User:
        """Create a new user with hashed password."""
        password_hash = hash_password(password)
        user = User(
            username=username.strip(),
            password_hash=password_hash,
            is_admin=is_admin,
            must_change_password=must_change_password,
            # SQLite gives a deleted user's id out again: a device cookie of theirs is older.
            devices_valid_after=datetime.now(UTC),
        )
        db.add(user)
        await db.flush()
        await db.refresh(user)
        return user

    async def update_user(
        self,
        db: AsyncSession,
        user: User,
        *,
        username: str | None = None,
        password: str | None = None,
        is_admin: bool | None = None,
        must_change_password: bool | None = None,
    ) -> User:
        """Apply field updates to a user (hashing the password if given) and flush."""
        # Hashed before any field changes: a password it refuses leaves the row untouched.
        password_hash = hash_password(password) if password is not None else None
        if username is not None:
            username = username.strip()
        if password_hash is not None or (
            username is not None and username != user.username
        ):
            # A new password or a new login ends the sessions issued before it, in the same UPDATE.
            user.session_version = new_session_version()
        if username is not None:
            user.username = username
        if password_hash is not None:
            user.password_hash = password_hash
            user.devices_valid_after = datetime.now(UTC)
        if must_change_password is not None:
            user.must_change_password = must_change_password
        if is_admin is not None:
            user.is_admin = is_admin
        db.add(user)
        await db.flush()
        await db.refresh(user)
        return user

    async def verify_password(self, plain_password: str, hashed_password: str) -> bool:
        """Verify a password against its hash."""
        return verify_password(plain_password, hashed_password)

    async def authenticate(
        self, db: AsyncSession, username: str, password: str
    ) -> User | None:
        """Authenticate a user by username and password.

        Returns the User if authentication succeeds, None otherwise. The password is verified
        against a locked, fresh read of the row, so a reset or revoke cannot commit between the
        verify and the session the caller issues in this transaction.
        """
        user = await self.get_by_username_for_update(db, username)
        if not user:
            return None
        if not await self.verify_password(password, user.password_hash):
            return None
        return user

    async def get_by_username_for_update(
        self, db: AsyncSession, username: str
    ) -> User | None:
        """The user who signs in as `username` (`login_matches`), read fresh and
        locked until this transaction ends.

        `populate_existing` re-reads a row already in the session rather than trusting it. On SQLite,
        which has no row lock, the request transaction is `BEGIN IMMEDIATE` (app/db/database.py):
        it already holds the database's write lock, so no other writer commits until it ends.
        The session is flushed first: the sessionmaker does not autoflush, and the re-read would
        otherwise overwrite a change to this user that is still pending in the session.
        """
        await db.flush()
        statement = (
            select(User)
            .where(login_matches(username))
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        return (await db.scalars(statement)).first()

    async def ids_with_login(self, db: AsyncSession, login: str) -> list[int]:
        """The ids of the users who sign in as `login` (`login_matches`): at most one."""
        result = await db.execute(select(User.id).where(login_matches(login)))
        return list(result.scalars().all())

    async def get_by_login(self, db: AsyncSession, login: str) -> User | None:
        """The user who signs in as `login` (`login_matches`)."""
        statement = select(User).where(login_matches(login))
        return (await db.scalars(statement)).first()

    async def end_sessions(
        self, db: AsyncSession, username: str, *, session_version: int
    ) -> None:
        """End every session of the user who signs in as `username`, when `session_version` is
        still theirs: a token of an ended session ends nothing."""
        user = await self.get_by_username_for_update(db, username)
        if user is not None and user.session_version == session_version:
            user.session_version = new_session_version()
            await db.flush()

    async def get_retired_env_logins(self, db: AsyncSession) -> list[str]:
        """Usernames still on the retired WEB_PASSWORD login's placeholder hash, which verifies
        against nothing: they sign in again only after reset-password."""
        result = await db.execute(
            select(User.username).where(User.password_hash == "ENV_MANAGED")
        )
        return list(result.scalars().all())

    async def count_admins(self, db: AsyncSession) -> int:
        """How many users are administrators."""
        result = await db.execute(
            select(func.count(User.id)).where(User.is_admin.is_(True))
        )
        return result.scalar() or 0

    async def user_exists(self, db: AsyncSession) -> bool:
        """Check if any users exist in the database."""
        result = await db.execute(select(func.count(User.id)))
        count = result.scalar() or 0
        return count > 0

    async def update_last_login(self, db: AsyncSession, user_id: int) -> User | None:
        """Update the last_login_at timestamp for a user."""
        user = await self.get(db, user_id)
        if not user:
            return None
        user.last_login_at = datetime.now(UTC)
        db.add(user)
        await db.flush()
        await db.refresh(user)
        return user


user_crud = CRUDUser(User)
