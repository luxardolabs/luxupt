"""The clip and API key pages, rendered with rows on them."""

import os
import re
from datetime import UTC, datetime
from html import unescape
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud.user_crud import user_crud
from app.models.api_key_model import ApiKey
from app.models.camera_model import Camera
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import ClipEventStatus, ClipStatus

PASSWORD = "a-long-enough-password"


@pytest.fixture
async def clip(
    db: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Clip:
    monkeypatch.setattr(config, "CLIP_OUTPUT_PATH", tmp_path)
    video = tmp_path / "front_door.mp4"
    video.write_bytes(b"video")
    now = datetime.now(UTC)
    db.add(Camera(camera_id="cam", name="Front Door", safe_name="front_door"))
    event = ClipEvent(
        identifier="<b>door</b>",
        start_at=now,
        end_at=now,
        wanted_until=now,
        status=ClipEventStatus.CLOSED,
    )
    db.add(event)
    db.add(
        ClipEvent(identifier="still-going", start_at=now, end_at=now, wanted_until=now)
    )
    await db.flush()
    row = Clip(
        event_id=event.event_id,
        identifier=event.identifier,
        camera_id="cam",
        camera_name="Front Door",
        camera_safe_name="front_door",
        start_at=now,
        end_at=now,
        next_attempt_at=now,
        status=ClipStatus.COMPLETED,
        file_path=str(video),
        file_size=5,
    )
    db.add(row)
    await db.commit()
    return row


async def test_the_clip_pages_render_and_escape_the_callers_text(
    auth_client: AsyncClient, clip: Clip
) -> None:
    for path in (
        "/clips",
        "/clips/partials/list?camera_id=&status=",
        "/clips/partials/list?camera_id=cam&status=completed",
        f"/clips/{clip.clip_id}/lightbox",
    ):
        page = await auth_client.get(path)
        assert page.status_code == 200, path
        assert "&lt;b&gt;door&lt;/b&gt;" in page.text, path
        assert "<b>door</b>" not in page.text, path
    assert "still-going" in (await auth_client.get("/clips")).text


async def test_a_clip_plays_and_is_deleted_with_its_file(
    auth_client: AsyncClient, clip: Clip, tmp_path: Path
) -> None:
    video = await auth_client.get(f"/clips/{clip.clip_id}/video")
    assert video.content == b"video"

    assert (await auth_client.delete(f"/clips/{clip.clip_id}")).status_code == 200

    assert os.listdir(tmp_path) == []
    assert (await auth_client.get(f"/clips/{clip.clip_id}/video")).status_code == 404


async def test_a_clip_row_pointing_outside_the_folder_is_not_served(
    auth_client: AsyncClient, db: AsyncSession, clip: Clip
) -> None:
    clip.file_path = "/etc/passwd"
    await db.commit()

    assert (await auth_client.get(f"/clips/{clip.clip_id}/video")).status_code == 404


async def test_a_clip_is_saved_by_hand(
    auth_client: AsyncClient, db: AsyncSession, clip: Clip
) -> None:
    assert (await auth_client.get("/clips/create")).status_code == 200
    form = {"identifier": "by-hand", "past_minutes": "5", "future_minutes": "0"}

    saved = await auth_client.post("/clips/create", data={**form, "camera_id": "cam"})
    refused = await auth_client.post(
        "/clips/create", data={**form, "past_minutes": "999"}
    )

    assert saved.status_code == 200
    assert refused.status_code == 400
    event = (
        await db.execute(select(ClipEvent).where(ClipEvent.identifier == "by-hand"))
    ).scalar_one()
    assert event.camera_ids == ["cam"]
    assert event.api_key_id is None


async def test_a_key_is_shown_once_then_works_then_is_revoked(
    auth_client: AsyncClient, db: AsyncSession, clip: Clip
) -> None:
    assert (await auth_client.get("/system/api-keys/partials/form")).status_code == 200
    created = await auth_client.post(
        "/system/api-keys", data={"name": "Home Assistant", "camera_ids": ["cam"]}
    )
    assert created.status_code == 200
    assert created.headers["Cache-Control"] == "no-store"
    token = "luxupt_" + created.text.split("luxupt_")[1].split("<")[0]
    headers = {"Authorization": f"Bearer {token}"}
    assert (
        await auth_client.get("/api/v1/clip-events", headers=headers)
    ).status_code == 200

    for path in ("/system/api-keys", "/system/api-keys/partials/list"):
        page = await auth_client.get(path)
        assert "Home Assistant" in page.text
        assert "Front Door" in page.text
        assert token not in page.text

    row = (await db.execute(select(ApiKey))).scalar_one()
    revoked = await auth_client.delete(f"/system/api-keys/{row.id}")
    assert "Revoked" in revoked.text
    assert (
        await auth_client.get("/api/v1/clip-events", headers=headers)
    ).status_code == 401
    assert (await auth_client.delete("/system/api-keys/999")).status_code == 404


@pytest.mark.parametrize(
    "form",
    [
        {"name": " ", "all_cameras": "true"},
        {"name": "x" * 65, "all_cameras": "true"},
        {"name": "no cameras"},
        {"name": "unknown camera", "camera_ids": ["nope"]},
    ],
)
async def test_a_bad_key_form_creates_nothing(
    auth_client: AsyncClient, db: AsyncSession, form: dict[str, object]
) -> None:
    response = await auth_client.post("/system/api-keys", data=form)

    assert response.status_code == 400
    assert (await db.execute(select(ApiKey))).first() is None


async def test_a_non_admin_sees_clips_but_no_controls_or_keys(
    client: AsyncClient, db: AsyncSession, clip: Clip
) -> None:
    await user_crud.create_user(
        db, username="viewer", password=PASSWORD, is_admin=False
    )
    await db.commit()
    await client.post("/login", data={"username": "viewer", "password": PASSWORD})

    page = await client.get("/clips")

    assert page.status_code == 200
    assert "Delete" not in page.text
    assert "/clips/create" not in page.text
    for path in ("/clips/create", "/system/api-keys", "/system/api-keys/partials/form"):
        assert (await client.get(path)).status_code == 403, path


async def test_a_failed_clip_says_why_and_offers_no_video(
    auth_client: AsyncClient, db: AsyncSession, clip: Clip
) -> None:
    clip.status = ClipStatus.FAILED
    clip.error = "Protect has no <recording> for this time"
    clip.file_path = None
    clip.file_size = None
    db.add(clip)
    await db.commit()

    page = await auth_client.get("/clips/partials/list?camera_id=&status=failed")

    assert page.status_code == 200
    assert "Protect has no &lt;recording&gt; for this time" in page.text
    assert "Play clip" not in page.text


async def test_the_pages_say_what_to_expect_before_the_first_clip_and_key(
    auth_client: AsyncClient,
) -> None:
    clips = await auth_client.get("/clips")
    keys = await auth_client.get("/system/api-keys")

    assert "No clips yet" in clips.text
    assert "No API keys" in keys.text


async def test_a_key_no_one_has_used_says_so(
    auth_client: AsyncClient, clip: Clip
) -> None:
    created = await auth_client.post(
        "/system/api-keys", data={"name": "Doorbell", "camera_ids": ["cam"]}
    )
    assert created.status_code == 200

    keys = await auth_client.get("/system/api-keys/partials/list")

    assert "Doorbell" in keys.text
    assert "Never" in keys.text


def _copied(page: str) -> list[str]:
    """What each Copy button on a page copies, with the address as its path: the browser adds the rest."""
    return [
        # A tag left in a block is text the browser would drop from what is copied.
        unescape(re.sub(r"</?span[^>]*>", "", block))
        for block in re.findall(r"data-copy-source>(.*?)</code>", page, re.S)
    ]


def _documented() -> list[str]:
    """The YAML blocks of docs/clips.md, without the indent of the list they sit in."""
    text = (Path(__file__).parents[2] / "docs" / "clips.md").read_text()
    return [
        "\n".join(line.removeprefix("   ") for line in block.splitlines())
        for block in re.findall(r"   ```yaml\n(.*?)\n   ```", text, re.S)
    ]


async def test_the_home_assistant_setup_is_this_installs_and_the_documented_one(
    auth_client: AsyncClient, db: AsyncSession, clip: Clip
) -> None:
    db.add(Camera(camera_id="off", name="Old", safe_name="old", is_active=False))
    await db.commit()

    page = await auth_client.get("/system/api-keys")

    address = "/api/v1/clip-events"
    copied = _copied(page.text)
    assert f'data-path="{address}" x-text="location.origin + $el.dataset.path"' in (
        page.text
    )
    assert "      cameras:\n        - cam" in copied
    assert not any("- off" in block for block in copied)
    assert [
        block.replace(address, f"https://<your LuxUPT address>{address}")
        for block in copied[:3]
    ] == _documented()[:3]
    raw = re.findall(r"data-copy-source>(.*?)</code>", page.text, re.S)
    assert not any("<" in re.sub(r"</?span[^>]*>", "", block) for block in raw)
    assert _documented()[3].startswith("      cameras:\n        - ")


async def test_the_setup_is_laid_out_in_the_cards_the_other_pages_use(
    auth_client: AsyncClient, clip: Clip
) -> None:
    page = (await auth_client.get("/system/api-keys")).text

    setup = page[page.index('id="home-assistant"') :]
    titles = re.findall(r'<h3 class="card-title">(\d)\. ', setup)
    assert titles == ["1", "2", "3", "4", "5", "6"]
    assert "max-w-" not in setup[: setup.index("</ol>")]


async def test_the_setup_says_where_camera_ids_come_from_before_there_are_any(
    auth_client: AsyncClient,
) -> None:
    page = await auth_client.get("/system/api-keys")

    assert "No cameras yet" in page.text


async def test_a_new_key_comes_with_the_lines_that_use_it(
    auth_client: AsyncClient, clip: Clip
) -> None:
    created = await auth_client.post(
        "/system/api-keys", data={"name": "Doorbell", "camera_ids": ["cam"]}
    )

    token, secrets_line, command = _copied(created.text)
    assert token.startswith("luxupt_")
    assert secrets_line == f'luxupt_authorization: "Bearer {token}"'
    assert f'"Authorization: Bearer {token}"' in command
    assert command.endswith(" /api/v1/clip-events")


async def test_only_an_administrator_is_sent_to_the_setup(
    auth_client: AsyncClient, client: AsyncClient, db: AsyncSession, clip: Clip
) -> None:
    link = "/system/api-keys#home-assistant"
    assert link in (await auth_client.get("/clips")).text
    assert "Camera ID" in (await auth_client.get("/cameras/cam/panel")).text

    await client.post("/logout")
    await user_crud.create_user(
        db, username="looker", password=PASSWORD, is_admin=False
    )
    await db.commit()
    await client.post("/login", data={"username": "looker", "password": PASSWORD})
    page = await client.get("/clips")

    assert page.status_code == 200
    assert link not in page.text
