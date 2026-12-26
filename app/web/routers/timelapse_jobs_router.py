"""Timelapse job routes — the JobProcessor lifecycle (list, progress, cancel, cleanup).

Split out of timelapses_router.py by domain: the jobs concern is backed by the JobProcessor /
JobCoreService, distinct from the timelapse-artifact browsing/serving routes. Mounted under the
same /timelapses prefix. Safe alongside the artifact router's int-typed /{timelapse_id} catch-all
(the /jobs and /job/{job_id} paths are non-numeric / multi-segment, so they never collide).
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from app.web.auth import get_current_user, require_admin_locked
from app.web.deps import TemplatesDep, TimelapsesViewDep

router = APIRouter(tags=["timelapses"])


@router.get(
    "/jobs", name="timelapse_jobs.timelapses_jobs_page", response_class=HTMLResponse
)
async def timelapses_jobs_page(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render the timelapse jobs page."""
    # Get stats and jobs context
    stats_context = await view_service.get_stats_context()
    jobs_context = await view_service.get_jobs_context()

    return templates.TemplateResponse(
        request,
        "pages/timelapses_jobs.html",
        {"user": user, **stats_context, **jobs_context},
    )


@router.get(
    "/partials/jobs", name="timelapse_jobs.jobs_partial", response_class=HTMLResponse
)
async def jobs_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render jobs panel partial for HTMX polling."""
    context = await view_service.get_jobs_context()

    return templates.TemplateResponse(
        request,
        "partials/timelapses/job_list.html",
        {**context},
    )


@router.get(
    "/partials/completed",
    name="timelapse_jobs.completed_jobs_partial",
    response_class=HTMLResponse,
)
async def completed_jobs_partial(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render recently completed jobs partial for HTMX polling."""
    context = await view_service.get_recently_completed_context()

    return templates.TemplateResponse(
        request,
        "partials/timelapses/recently_completed.html",
        {**context},
    )


@router.get(
    "/partials/job/{job_id}",
    name="timelapse_jobs.job_progress_partial",
    response_class=HTMLResponse,
)
async def job_progress_partial(
    job_id: str,
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(get_current_user),
) -> Response:
    """Render single job progress partial for HTMX polling."""
    context = await view_service.get_job_context(job_id)

    if not context["job"]:
        return templates.TemplateResponse(
            request,
            "partials/timelapses/job_not_found.html",
            {"job_id": job_id},
        )

    response = templates.TemplateResponse(
        request,
        "partials/timelapses/job_progress.html",
        {**context},
    )

    # Trigger parent refresh when job completes or fails
    job = context["job"]
    if job.status in ["completed", "failed"]:
        response.headers["HX-Trigger"] = "job-finished"

    return response


# The answer to a cancel or a remove is the whole job list: the counts and the next job move with it.
_REFRESH_JOB_LIST = {
    "HX-Reswap": "morph:innerHTML",
    "HX-Retarget": "#active-jobs",
    "HX-Trigger": "job-finished",
}


@router.post(
    "/job/{job_id}/cancel",
    name="timelapse_jobs.cancel_job",
    response_class=HTMLResponse,
)
async def cancel_job(
    job_id: str,
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(require_admin_locked),
) -> Response:
    """Cancel a running or pending job. Its record stays, however often this is sent."""
    context = await view_service.cancel_job_and_build_context(job_id)
    if context is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return templates.TemplateResponse(
        request,
        "partials/timelapses/job_list.html",
        {**context},
        headers=_REFRESH_JOB_LIST,
    )


@router.delete(
    "/job/{job_id}", name="timelapse_jobs.delete_job", response_class=HTMLResponse
)
async def delete_job(
    job_id: str,
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(require_admin_locked),
) -> Response:
    """Remove a finished job's record. A live job is left as it is."""
    context = await view_service.remove_finished_job_and_build_context(job_id)
    if context is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return templates.TemplateResponse(
        request,
        "partials/timelapses/job_list.html",
        {**context},
        headers=_REFRESH_JOB_LIST,
    )


@router.post(
    "/jobs/cleanup-stale",
    name="timelapse_jobs.cleanup_stale_jobs",
    response_class=HTMLResponse,
)
async def cleanup_stale_jobs(
    request: Request,
    templates: TemplatesDep,
    view_service: TimelapsesViewDep,
    user: str = Depends(require_admin_locked),
) -> Response:
    """Mark all stale running/pending jobs as failed."""
    context = await view_service.cleanup_stale_jobs_and_build_context()
    return templates.TemplateResponse(
        request,
        "partials/timelapses/job_list.html",
        {**context},
    )
