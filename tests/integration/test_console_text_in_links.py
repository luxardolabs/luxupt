"""Text from the Protect console in this app's own links.

A camera's id and name are the console's. An administrator session can point LuxUPT at a console of its
own, and the rows it leaves stay after the session ends: a link built from one must open that camera's
page and no other. An honest owner's `Garage #2` must work too.
"""

import html
import re
from datetime import UTC, datetime
from urllib.parse import unquote, urljoin

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.camera_manager import Camera as ApiCamera
from app.crud import camera_crud
from app.models.capture_model import Capture
from app.models.enum_model import CaptureStatus
from app.utils.timezones import business_day

PLAIN_ID = "66f0a1b2c3d4e5f6a7b8c9d0"
STEERING_ID = "..\\images\\file\\front\\60\\1767225600?"


async def _store(db: AsyncSession, camera_id: str, name: str) -> None:
    await camera_crud.upsert_from_dict(
        db,
        data={
            "camera_id": camera_id,
            "name": name,
            "safe_name": name.replace(" ", "_"),
            "state": "CONNECTED",
            "is_connected": True,
            "is_active": True,
            "enabled_intervals": [60],
        },
    )


def _asked(link: str) -> str:
    """The path a browser asks for: in an https URL it reads a backslash as a slash."""
    url = urljoin("https://test/cameras", html.unescape(link).replace("\\", "/"))
    return httpx.URL(url).raw_path.decode()


@pytest.mark.parametrize(
    "camera_id", ["", STEERING_ID, "a/b", "a?b", "a#b", "..", "a b", "a\nb", "<b>"]
)
def test_a_camera_whose_id_is_no_plain_name_is_not_taken_from_the_console(
    camera_id: str,
) -> None:
    assert ApiCamera.from_api_response({"id": camera_id, "name": "Yard"}) is None
    assert ApiCamera.from_api_response({"id": PLAIN_ID, "name": "Yard"}) is not None


@pytest.mark.parametrize("camera_id", [PLAIN_ID, STEERING_ID, "a?b", "a#b", "a/b"])
async def test_a_stored_cameras_card_opens_its_own_settings(
    auth_client: AsyncClient, db: AsyncSession, camera_id: str
) -> None:
    await _store(db, camera_id, "Yard")

    page = await auth_client.get("/cameras")

    assert page.status_code == 200
    found = re.search(
        r'id="camera-card-.*?hx-get="([^"]*)"', page.text, flags=re.DOTALL
    )
    assert found is not None
    asked = _asked(found.group(1))
    before, value, after = asked.split("/")[1:]
    assert (before, unquote(value), after) == ("cameras", camera_id, "settings")


@pytest.mark.parametrize("name", ["Garage 2", "Garage #2", "Who is it?", "50% Off"])
async def test_a_cards_picture_is_asked_for_by_the_cameras_whole_name(
    auth_client: AsyncClient, db: AsyncSession, name: str
) -> None:
    await _store(db, PLAIN_ID, name)
    now = datetime.now(UTC)
    db.add(
        Capture(
            camera_id=PLAIN_ID,
            camera_safe_name=name.replace(" ", "_"),
            timestamp=int(now.timestamp()),
            capture_datetime=now,
            capture_date=business_day(now),
            interval=60,
            status=CaptureStatus.SUCCESS,
            file_path="/nonexistent/x.jpg",
        )
    )
    await db.flush()

    page = await auth_client.get("/cameras/partials/list")

    found = re.search(r'<img src="([^"]*)"', page.text)
    assert found is not None
    assert unquote(_asked(found.group(1)).split("/")[3]) == name.replace(" ", "_")


@pytest.mark.parametrize(
    ("name", "folder"),
    [("..", "__"), (".", "_"), ("Front Door", "Front_Door"), ("G4.Pro", "G4.Pro")],
)
def test_a_cameras_folder_is_never_the_one_above(name: str, folder: str) -> None:
    camera = ApiCamera.from_api_response({"id": PLAIN_ID, "name": name})

    assert camera is not None
    assert camera.safe_name == folder
