"""Cancelling a job and removing its record are separate requests, so repeating one is harmless.

A click can be sent twice (a slow answer, an impatient second click). A repeated cancel leaves the
cancelled job's record, and a remove meant for a finished job never ends or erases a live one.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud import job_crud
from app.models.enum_model import JobStatus
from tests.integration.test_job_cards_render import jobs_in_every_state

__all__ = ["jobs_in_every_state"]


async def _status(db: AsyncSession, job_id: str) -> str | None:
    db.expire_all()
    job = await job_crud.get_by_job_id(db, job_id)
    return job.status if job else None


@pytest.mark.parametrize("state", ["running", "pending"])
async def test_a_repeated_cancel_keeps_the_cancelled_job(
    auth_client: AsyncClient,
    db: AsyncSession,
    jobs_in_every_state: dict[str, str],
    state: str,
) -> None:
    job_id = jobs_in_every_state[state]
    for _ in range(2):
        resp = await auth_client.post(f"/timelapses/job/{job_id}/cancel")
        assert resp.status_code == 200, resp.text[:500]
        assert await _status(db, job_id) == JobStatus.CANCELLED


async def test_a_cancel_that_arrives_after_the_job_finished_changes_nothing(
    auth_client: AsyncClient, db: AsyncSession, jobs_in_every_state: dict[str, str]
) -> None:
    job_id = jobs_in_every_state["completed"]
    resp = await auth_client.post(f"/timelapses/job/{job_id}/cancel")
    assert resp.status_code == 200
    assert await _status(db, job_id) == JobStatus.COMPLETED


@pytest.mark.parametrize("state", ["running", "pending"])
async def test_a_remove_leaves_a_live_job_alone(
    auth_client: AsyncClient,
    db: AsyncSession,
    jobs_in_every_state: dict[str, str],
    state: str,
) -> None:
    job_id = jobs_in_every_state[state]
    resp = await auth_client.delete(f"/timelapses/job/{job_id}")
    assert resp.status_code == 200
    assert f'id="job-{job_id}"' in resp.text
    assert await _status(db, job_id) == state


async def test_a_remove_deletes_a_finished_job_once(
    auth_client: AsyncClient, db: AsyncSession, jobs_in_every_state: dict[str, str]
) -> None:
    job_id = jobs_in_every_state["completed"]
    resp = await auth_client.delete(f"/timelapses/job/{job_id}")
    assert resp.status_code == 200
    assert await _status(db, job_id) is None
    assert (await auth_client.delete(f"/timelapses/job/{job_id}")).status_code == 404


async def test_cancelling_an_unknown_job_is_not_found(auth_client: AsyncClient) -> None:
    resp = await auth_client.post("/timelapses/job/no-such-job/cancel")
    assert resp.status_code == 404


async def test_each_card_offers_only_its_own_action(
    auth_client: AsyncClient, jobs_in_every_state: dict[str, str]
) -> None:
    page = (await auth_client.get("/timelapses/partials/jobs")).text
    for state in ("running", "pending"):
        path = f"/timelapses/job/{jobs_in_every_state[state]}"
        assert f'data-url="{path}/cancel"' in page
        assert f'data-url="{path}"' not in page
    done = f"/timelapses/job/{jobs_in_every_state['completed']}"
    assert f'data-url="{done}"' in page
    assert f'data-url="{done}/cancel"' not in page
