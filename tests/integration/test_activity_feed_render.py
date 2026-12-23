"""The activity feed renders each row's icon and accent colour from the view.

The per-kind icon/colour lookup and the feed's pagination query moved out of the
template into SystemViewService (fw.no_template_logic). The route smoke requests the
feed with no rows; this test seeds rows so the per-row branch actually renders.
"""

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.crud import activity_crud
from app.models.activity_model import Activity
from app.models.enum_model import ActivityType


async def test_feed_rows_carry_their_kind_colour(
    auth_client: AsyncClient, db: AsyncSession
) -> None:
    await activity_crud.log(
        db, activity_type=ActivityType.CAPTURE_FAILED, message="feed-row-failed"
    )
    await activity_crud.log(
        db, activity_type=ActivityType.SERVICE_STARTED, message="feed-row-started"
    )

    resp = await auth_client.get("/system/partials/activity", params={"show": "all"})

    assert resp.status_code == 200
    assert "feed-row-failed" in resp.text
    assert "feed-row-started" in resp.text
    # A mapped kind gets its own accent; an unmapped one falls back to muted.
    assert "bg-danger-500/15 text-danger-400" in resp.text
    assert "bg-muted-500/15 text-muted-400" in resp.text


def test_camera_detecting_state_renders_through_the_alert_macro() -> None:
    """No route passes `detecting` today, so render the branch directly."""
    from app.web.templates import templates

    html = templates.env.get_template(
        "partials/cameras/camera_settings_result.html"
    ).render(detecting=True)

    assert "Detecting capabilities..." in html
    assert "Testing API and RTSP capture methods" in html
    assert "animate-spin" in html
    assert "border-info-500/30 bg-info-500/10" in html


async def test_activity_page_offers_all_events_first(auth_client: AsyncClient) -> None:
    resp = await auth_client.get("/system/activity")

    assert resp.status_code == 200
    assert resp.text.index("All Events") < resp.text.index("Capture success")


async def test_an_evening_event_is_listed_under_its_local_day(
    auth_client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "DISPLAY_TIMEZONE", "America/Chicago")
    for message, at in (
        ("afternoon", datetime(2026, 1, 15, 23, 0, tzinfo=UTC)),
        ("evening", datetime(2026, 1, 16, 3, 20, tzinfo=UTC)),
    ):
        db.add(
            Activity(
                activity_type=ActivityType.CAPTURE_FAILED, message=message, timestamp=at
            )
        )
    await db.commit()

    resp = await auth_client.get(
        "/system/partials/activity", params={"show": "all", "period": "all"}
    )

    assert resp.text.count("Thursday, January 15") == 1
    assert "Friday, January 16" not in resp.text
    assert "9:20 pm" in resp.text
    assert "5:00 pm" in resp.text
