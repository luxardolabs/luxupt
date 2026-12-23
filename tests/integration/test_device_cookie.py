"""A browser that signed in keeps its trust: the device cookie is set at sign-in and at a password
change, and a password change revokes the ones issued before it."""

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.user_crud import user_crud
from app.services.core.admin_bootstrap_core_service import DEVICE_COOKIE_NAME

OLD = "a-long-enough-password"
NEW = "another-long-enough-password"


async def test_sign_in_and_a_password_change_each_trust_the_browser(
    client: AsyncClient, db: AsyncSession
) -> None:
    user = await user_crud.create_user(db, username="device-owner", password=OLD)
    await db.commit()

    signed_in = await client.post(
        "/login", data={"username": "device-owner", "password": OLD}
    )
    changed = await client.post(
        "/account/password",
        data={
            "current_password": OLD,
            "new_password": NEW,
            "confirm_password": NEW,
        },
    )

    assert signed_in.status_code == 302
    assert changed.status_code == 303
    first = signed_in.cookies.get(DEVICE_COOKIE_NAME)
    second = changed.cookies.get(DEVICE_COOKIE_NAME)
    assert first
    assert second
    assert first != second
    await db.refresh(user)
    assert user.devices_valid_after is not None


async def test_a_refused_sign_in_trusts_nothing(client: AsyncClient) -> None:
    refused = await client.post(
        "/login", data={"username": "device-stranger", "password": "wrong-password"}
    )

    assert refused.status_code == 400
    assert DEVICE_COOKIE_NAME not in refused.cookies
