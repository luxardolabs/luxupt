"""An unknown login is refused at the cost of a wrong password, so the time names no account."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud.user_crud import user_crud
from app.services.core import admin_bootstrap_core_service as core
from app.utils.password_hash import verify_password


async def test_an_unknown_login_checks_one_hash_like_a_known_one(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await user_crud.create_user(db, username="cost-known", password="a-long-password")
    await db.commit()
    checked: list[str] = []

    def counted(password: str, stored: str) -> bool:
        checked.append(stored)
        return bool(verify_password(password, stored))

    monkeypatch.setattr(core, "verify_password", counted)

    costs = {}
    for username in ("cost-known", "cost-no-such-user"):
        checked.clear()
        refused = await client.post(
            "/login", data={"username": username, "password": "wrong-guess"}
        )
        assert refused.status_code == 400
        # The hash's own settings, up to its salt: the same algorithm at the same cost.
        costs[username] = [stored.split("$")[1:4] for stored in checked]

    assert len(costs["cost-known"]) == 1
    assert costs["cost-no-such-user"] == costs["cost-known"]
