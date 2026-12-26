"""The clip API: who may call it, and what a trigger, a repeat trigger and a cancel do."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config
from app.models.api_key_model import ApiKey
from app.models.camera_model import Camera
from app.models.clip_model import Clip, ClipEvent
from app.models.enum_model import ClipEventStatus, ClipStatus
from app.schemas.clip_schema import ClipTrigger
from app.services.core.api_key_core_service import ApiKeyCoreService
from app.services.core.clip_core_service import ClipCoreService, TooManyEventsError
from app.web.main import app

URL = "/api/v1/clip-events"
DOOR = "cam-door"
YARD = "cam-yard"


@pytest.fixture
async def cameras(db: AsyncSession) -> None:
    for camera_id in (DOOR, YARD):
        db.add(Camera(camera_id=camera_id, name=camera_id, safe_name=camera_id))
    await db.commit()


async def _key(
    db: AsyncSession, *camera_ids: str, name: str = "caller"
) -> dict[str, str]:
    """A key's request headers. No cameras named: the key covers every camera."""
    _, token = await ApiKeyCoreService(db).issue(
        name=name, all_cameras=not camera_ids, camera_ids=list(camera_ids)
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


def _api_routes() -> list[tuple[str, str]]:
    return [
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        if path.startswith("/api/")
        for method in methods
    ]


def test_the_walk_sees_the_api_routes() -> None:
    assert len(_api_routes()) == 3


@pytest.mark.parametrize(("method", "path"), _api_routes())
@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Bearer",
        "Bearer x",
        "Bearer luxupt_abc_def",
        "Basic luxupt_a_b",
        "Bearer " + "a" * 5000,
    ],
)
async def test_every_api_route_refuses_a_caller_without_a_valid_key(
    client: AsyncClient, method: str, path: str, authorization: str | None
) -> None:
    headers = {} if authorization is None else {"Authorization": authorization}

    response = await client.request(
        method, path, headers=headers, json={"identifier": "x"}
    )

    assert response.status_code == 401
    assert response.json()["error"] == "UNAUTHORIZED"


async def test_a_signed_in_browser_session_is_not_a_key(
    auth_client: AsyncClient,
) -> None:
    response = await auth_client.post(URL, json={"identifier": "door"})

    assert response.status_code == 401


async def test_a_right_prefix_with_a_wrong_secret_is_refused(
    client: AsyncClient, db: AsyncSession
) -> None:
    headers = await _key(db)
    forged = headers["Authorization"][:-1] + (
        "A" if headers["Authorization"][-1] != "A" else "B"
    )

    response = await client.get(URL, headers={"Authorization": forged})

    assert response.status_code == 401


async def test_a_revoked_key_stops_at_once(
    client: AsyncClient, db: AsyncSession
) -> None:
    headers = await _key(db)
    assert (await client.get(URL, headers=headers)).status_code == 200
    row = (await db.execute(select(ApiKey))).scalar_one()
    await ApiKeyCoreService(db).revoke(row.id)
    await db.commit()

    assert (await client.get(URL, headers=headers)).status_code == 401


async def test_the_secret_is_not_stored(db: AsyncSession) -> None:
    headers = await _key(db)
    row = (await db.execute(select(ApiKey))).scalar_one()

    secret = headers["Authorization"].split("_", 2)[2]
    assert secret not in (row.key_hash, row.key_prefix, row.name)


async def test_guessing_keys_is_rate_limited_across_routes(client: AsyncClient) -> None:
    for i in range(config.API_KEY_RATE_LIMIT):
        url = URL if i % 2 else f"{URL}/cancel"
        guess = {"Authorization": f"Bearer luxupt_{i:012x}_guess"}
        response = await client.post(url, headers=guess, json={"identifier": "x"})
        assert response.status_code == 401

    refused = await client.post(URL, headers=guess, json={"identifier": "x"})

    assert refused.status_code == 429
    assert refused.json()["error"] == "TOO_MANY_REQUESTS"


async def test_a_repeat_trigger_extends_the_same_event(
    client: AsyncClient, db: AsyncSession, cameras: None
) -> None:
    headers = await _key(db)
    body = {
        "identifier": "door",
        "past_minutes": 5,
        "future_minutes": 5,
        "cameras": [DOOR],
    }

    first = (await client.post(URL, headers=headers, json=body)).json()["data"]
    second = (await client.post(URL, headers=headers, json=body)).json()["data"]

    assert second["event_id"] == first["event_id"]
    assert second["start_at"] == first["start_at"]
    assert second["end_at"] > first["end_at"]
    assert second["trigger_count"] == 2
    assert 290 <= second["remaining_seconds"] <= 300


async def test_susie_pressing_the_button_keeps_one_clip_going(
    db: AsyncSession, cameras: None
) -> None:
    service = ClipCoreService(db)
    two = datetime(2026, 12, 23, 20, 0, tzinfo=UTC)
    press = ClipTrigger(
        identifier="button", past_minutes=5, future_minutes=5, cameras=[DOOR]
    )

    events = [
        await service.trigger(None, press, now=two + timedelta(minutes=m))
        for m in (0, 1, 4)
    ]
    later = await service.trigger(None, press, now=two + timedelta(minutes=15))

    assert len({e.event_id for e in events}) == 1
    assert events[-1].start_at == two - timedelta(minutes=5)
    assert events[-1].end_at == two + timedelta(minutes=9)
    assert later.event_id != events[-1].event_id
    assert later.start_at == two + timedelta(minutes=10)
    # The first event was handed to export rather than lost when the second one opened.
    clips = list((await db.execute(select(Clip))).scalars())
    assert [c.event_id for c in clips] == [events[-1].event_id]


async def test_a_shorter_repeat_never_shortens_the_event(
    db: AsyncSession, cameras: None
) -> None:
    service = ClipCoreService(db)
    first = await service.trigger(None, ClipTrigger(identifier="x", future_minutes=20))
    second = await service.trigger(None, ClipTrigger(identifier="x", future_minutes=1))

    assert second.end_at == first.end_at


async def test_a_stuck_button_cannot_run_all_day(
    db: AsyncSession, cameras: None
) -> None:
    service = ClipCoreService(db)
    start = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    press = ClipTrigger(identifier="stuck", past_minutes=5, future_minutes=5)
    for minute in range(24 * 60):
        try:
            await service.trigger(None, press, now=start + timedelta(minutes=minute))
        except TooManyEventsError:
            continue

    events = list((await db.execute(select(ClipEvent))).scalars())
    longest = max(e.end_at - e.start_at for e in events)
    assert longest <= timedelta(minutes=config.CLIP_MAX_MINUTES)
    total = sum(((e.end_at - e.start_at) for e in events), timedelta())
    # The last event may pass the limit by its own length.
    allowed = config.CLIP_MAX_WAITING_MINUTES + config.CLIP_MAX_MINUTES
    assert total <= timedelta(minutes=allowed)


async def test_a_repeat_without_cameras_keeps_the_original_ones(
    client: AsyncClient, db: AsyncSession, cameras: None
) -> None:
    headers = await _key(db)
    await client.post(
        URL, headers=headers, json={"identifier": "door", "cameras": [DOOR]}
    )

    for cameras_sent in ({}, {"cameras": []}, {"cameras": [""]}, {"cameras": None}):
        answer = await client.post(
            URL, headers=headers, json={"identifier": "door", **cameras_sent}
        )
        assert answer.json()["data"]["cameras"] == [DOOR]


async def test_a_repeat_with_another_camera_adds_it(
    client: AsyncClient, db: AsyncSession, cameras: None
) -> None:
    headers = await _key(db)
    await client.post(
        URL, headers=headers, json={"identifier": "door", "cameras": [DOOR]}
    )

    answer = await client.post(
        URL, headers=headers, json={"identifier": "door", "cameras": [YARD]}
    )

    assert answer.json()["data"]["cameras"] == [DOOR, YARD]


async def test_a_key_reaches_only_its_own_cameras(
    client: AsyncClient, db: AsyncSession, cameras: None
) -> None:
    headers = await _key(db, DOOR)

    refused = await client.post(
        URL, headers=headers, json={"identifier": "a", "cameras": [DOOR, YARD]}
    )
    unknown = await client.post(
        URL, headers=headers, json={"identifier": "a", "cameras": ["no-such-camera"]}
    )
    asked_for_all = await client.post(
        URL, headers=headers, json={"identifier": "a", "cameras": "all"}
    )
    extended = await client.post(
        URL, headers=headers, json={"identifier": "a", "cameras": [YARD]}
    )

    assert refused.status_code == 403
    # The same answer as for a real camera: it does not tell the caller which ones exist.
    assert unknown.status_code == 403
    assert asked_for_all.json()["data"]["cameras"] == [DOOR]
    assert extended.status_code == 403


async def test_an_unknown_camera_is_refused_not_ignored(
    client: AsyncClient, db: AsyncSession, cameras: None
) -> None:
    headers = await _key(db)

    response = await client.post(
        URL, headers=headers, json={"identifier": "a", "cameras": ["no-such-camera"]}
    )

    assert response.status_code == 400


async def test_one_key_cannot_see_extend_or_cancel_anothers_event(
    client: AsyncClient, db: AsyncSession, cameras: None
) -> None:
    home = await _key(db, name="home")
    store = await _key(db, name="store")
    mine = (await client.post(URL, headers=home, json={"identifier": "door"})).json()[
        "data"
    ]

    listed = await client.get(URL, headers=store)
    cancelled = await client.post(
        f"{URL}/cancel", headers=store, json={"identifier": "door"}
    )
    theirs = (
        await client.post(URL, headers=store, json={"identifier": "door"})
    ).json()["data"]

    assert listed.json()["data"]["events"] == []
    assert cancelled.status_code == 404
    assert theirs["event_id"] != mine["event_id"]


async def test_cancel_saves_nothing(
    client: AsyncClient, db: AsyncSession, cameras: None
) -> None:
    headers = await _key(db)
    await client.post(URL, headers=headers, json={"identifier": "door"})

    cancelled = await client.post(
        f"{URL}/cancel", headers=headers, json={"identifier": "door"}
    )
    await ClipCoreService(db).close_due(datetime.now(UTC) + timedelta(days=1))

    assert cancelled.json()["data"]["status"] == ClipEventStatus.CANCELLED
    assert (await db.execute(select(Clip))).first() is None


async def test_a_key_is_held_to_its_open_event_limit(
    client: AsyncClient, db: AsyncSession, cameras: None
) -> None:
    headers = await _key(db)
    for i in range(config.CLIP_MAX_OPEN_EVENTS):
        opened = await client.post(URL, headers=headers, json={"identifier": f"e{i}"})
        assert opened.status_code == 200

    refused = await client.post(URL, headers=headers, json={"identifier": "one-more"})
    repeat = await client.post(URL, headers=headers, json={"identifier": "e0"})

    assert refused.status_code == 409
    assert repeat.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"identifier": ""},
        {"identifier": "x" * 65},
        {"identifier": "a\nb"},
        {"identifier": "a\x00b"},
        {"identifier": "a", "past_minutes": -1},
        {"identifier": "a", "future_minutes": 61},
        {"identifier": "a", "future_minutes": 10**30},
        {"identifier": "a", "cameras": "some"},
        {"identifier": "a", "cameras": [1]},
        {"identifier": "a", "cameras": ["c"] * 201},
    ],
)
async def test_a_malformed_trigger_is_a_422(
    client: AsyncClient, db: AsyncSession, body: dict[str, object]
) -> None:
    response = await client.post(URL, headers=await _key(db), json=body)

    assert response.status_code == 422


async def test_a_trigger_for_no_time_at_all_is_refused(
    client: AsyncClient, db: AsyncSession
) -> None:
    response = await client.post(
        URL,
        headers=await _key(db),
        json={"identifier": "a", "past_minutes": 0, "future_minutes": 0},
    )

    assert response.status_code == 400


async def test_repeat_presses_for_a_long_future_do_not_make_tiny_clips(
    db: AsyncSession, cameras: None
) -> None:
    service = ClipCoreService(db)
    start = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    press = ClipTrigger(identifier="long", past_minutes=0, future_minutes=60)
    for second in range(30):
        await service.trigger(None, press, now=start + timedelta(seconds=second))
    await service.close_due(start + timedelta(hours=5))

    clips = [
        c for c in (await db.execute(select(Clip))).scalars() if c.camera_id == DOOR
    ]
    assert len(clips) == 2
    assert clips[0].end_at == clips[1].start_at
    assert clips[1].end_at == start + timedelta(minutes=60, seconds=29)


async def test_a_long_event_keeps_its_cameras_when_it_continues(
    db: AsyncSession, cameras: None
) -> None:
    service = ClipCoreService(db)
    start = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    for minute in range(0, 90, 4):
        press = ClipTrigger(identifier="d", cameras=[DOOR] if minute == 0 else None)
        await service.trigger(None, press, now=start + timedelta(minutes=minute))
    await service.close_due(start + timedelta(hours=5))

    clips = list((await db.execute(select(Clip).order_by(Clip.id))).scalars())
    assert {c.camera_id for c in clips} == {DOOR}
    assert clips[0].start_at == start - timedelta(minutes=5)
    assert clips[-1].end_at == start + timedelta(minutes=93)
    for before, after in zip(clips, clips[1:], strict=False):
        assert before.end_at == after.start_at


async def test_a_day_of_footage_is_the_most_one_key_saves(
    db: AsyncSession, cameras: None
) -> None:
    service = ClipCoreService(db)
    now = datetime.now(UTC)
    whole_hour = ClipTrigger(identifier="x", past_minutes=60, future_minutes=0)
    refused = 0
    for _ in range(60):
        try:
            await service.trigger(None, whole_hour, now=now)
        except TooManyEventsError:
            refused += 1
        await service.close_due(now)
        for clip in (await db.execute(select(Clip))).scalars():
            clip.status = ClipStatus.COMPLETED
        await db.flush()

    # The trigger that finds the day exactly full is the last one taken.
    assert refused == 60 - (config.CLIP_MAX_DAILY_MINUTES // 60 + 1)


async def test_each_event_answers_with_its_own_clips(
    client: AsyncClient, db: AsyncSession, cameras: None
) -> None:
    headers = await _key(db)
    wanted = {"front": [DOOR, YARD], "back": [YARD], "side": []}
    for identifier in wanted:
        opened = await client.post(
            URL, headers=headers, json={"identifier": identifier}
        )
        assert opened.status_code in (200, 201), opened.text
    events = {e.identifier: e for e in (await db.execute(select(ClipEvent))).scalars()}
    # Out of step with the events, so neither the first event nor the last gets them all by luck
    for identifier, camera_id in (("back", YARD), ("front", DOOR), ("front", YARD)):
        event = events[identifier]
        db.add(
            Clip(
                event_id=event.event_id,
                identifier=identifier,
                camera_id=camera_id,
                camera_name=camera_id,
                camera_safe_name=camera_id,
                start_at=event.start_at,
                end_at=event.end_at,
                next_attempt_at=event.end_at,
            )
        )
    await db.commit()

    answered = (await client.get(URL, headers=headers)).json()["data"]["events"]

    assert {
        e["identifier"]: [c["camera_id"] for c in e["clips"]] for e in answered
    } == wanted
