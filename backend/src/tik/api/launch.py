"""Starting a long task (refresh, rebuild, fetch) that has a pending job row.

Locally the API runs it as a background task in its own process, as always. Hosted (TIK_TASK_JOB
names a Cloud Run Job), Cloud Run throttles the API's CPU once a response is sent and may stop an
idle instance, so the task runs as an execution of that job, on the same image, started through
the Cloud Run Admin API with the arguments `job run <id>`; it writes the same `jobs` row the UI
polls. If the execution can't be started the row is marked failed at once (`launch_failed`), so
the page never waits on a job nothing runs. Nothing here logs or stores more than the type of an
exception: a message could carry an address or a token."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import BackgroundTasks

from tik.config import task_job
from tik.db.enums import JobStatus
from tik.db.models import Job
from tik.db.session import Database

log = logging.getLogger(__name__)

LAUNCH_FAILED = "launch_failed"
RUN_URL = "https://run.googleapis.com/v2/projects/{project}/locations/{region}/jobs/{job}:run"
SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
TIMEOUT_SECONDS = 20

_session_factory: Callable[[], Any] | None = None


def set_session_factory(factory: Callable[[], Any] | None) -> None:
    """Replace how the authorised HTTP session is made (tests); None puts the real one back."""
    global _session_factory
    _session_factory = factory


def _session() -> Any:
    if _session_factory is not None:
        return _session_factory()
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    credentials, _project = google.auth.default(scopes=SCOPES)
    return AuthorizedSession(credentials)  # type: ignore[no-untyped-call]


def cloud_run_job(job_id: int) -> None:
    """Start an execution of the task job that runs `tik job run <job_id>`. Raises on any
    failure (the caller records it)."""
    name = task_job()
    project = os.environ.get("TIK_GCP_PROJECT", "").strip()
    region = os.environ.get("TIK_GCP_REGION", "").strip()
    if not (name and project and region):
        raise RuntimeError("the task job is not configured")
    body = {"overrides": {"containerOverrides": [{"args": ["job", "run", str(job_id)]}]}}
    response = _session().post(
        RUN_URL.format(project=project, region=region, job=name),
        json=body,
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()


def mark_launch_failed(db: Database, job_id: int) -> None:
    with db.sessions() as session:
        job = session.get_one(Job, job_id)
        if job.status is not JobStatus.PENDING:
            return
        job.status, job.error, job.finished_at = JobStatus.FAILED, LAUNCH_FAILED, datetime.now(UTC)
        job.result_json = {**(job.result_json or {}), "code": LAUNCH_FAILED}
        session.commit()


def launch(tasks: BackgroundTasks, db: Database, job_id: int, local: Callable[[], None]) -> None:
    """Run the job: `local` as a background task here, or the Cloud Run Job hosted (started
    during the request, so a failure is on the row the response shows)."""
    if task_job() is None:
        tasks.add_task(local)
        return
    try:
        cloud_run_job(job_id)
    except Exception as e:  # never its message: it may carry an address or a token
        status = getattr(getattr(e, "response", None), "status_code", None)  # 403 vs 404
        log.error("couldn't start the task job (%s, status %s)", type(e).__name__, status)
        mark_launch_failed(db, job_id)
