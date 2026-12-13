"""Starting a long task (refresh, rebuild, fetch, the import queue's worker) that has a pending job
row.

What starts it is a `TaskRunner`, chosen by the settings (`tik.config.task_runner`):

- in the API's own process (`InProcessRunner`): always on one's own computer, and on a server whose
  CPU isn't throttled once a response is sent;
- as an execution of a Cloud Run Job (`tik.api.cloud_run`).

Whichever it is, the task writes the same `jobs` row the UI polls, and one that can't be started is
marked failed at once (`launch_failed`), so the page never waits on a job nothing runs. Nothing here
logs or stores more than the type of an exception: a message could carry an address or a token."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from fastapi import BackgroundTasks

from tik.api.cloud_run import CloudRunJobRunner
from tik.config import CLOUD_RUN_JOB, IN_PROCESS, task_runner
from tik.db.enums import JobStatus
from tik.db.models import Job
from tik.db.session import Database

log = logging.getLogger(__name__)

LAUNCH_FAILED = "launch_failed"


class TaskRunner(Protocol):
    def start(
        self, job_id: int, local: Callable[[], object], tasks: BackgroundTasks | None
    ) -> None:
        """Start the pending job `job_id` without waiting for it to end, or raise. `local` runs it
        in this process; a runner that runs it elsewhere runs `tik job run <job_id>` there
        instead. `tasks` are the request's background tasks (they run after its response); None
        when the caller is no request, and then `local` must itself return at once."""


class InProcessRunner:
    """Runs the task here, after the response."""

    def start(
        self, job_id: int, local: Callable[[], object], tasks: BackgroundTasks | None
    ) -> None:
        if tasks is None:
            local()
        else:
            tasks.add_task(local)


RUNNERS: dict[str, Callable[[], TaskRunner]] = {
    IN_PROCESS: InProcessRunner,
    CLOUD_RUN_JOB: CloudRunJobRunner,
}


def get_runner() -> TaskRunner:
    return RUNNERS[task_runner()]()


def mark_launch_failed(db: Database, job_id: int) -> None:
    from tik.api.routes.marketdata import _running  # it imports this module

    _running.discard(job_id)
    with db.sessions() as session:
        job = session.get_one(Job, job_id)
        if job.status is not JobStatus.PENDING:
            return
        job.status, job.error, job.finished_at = JobStatus.FAILED, LAUNCH_FAILED, datetime.now(UTC)
        job.result_json = {**(job.result_json or {}), "code": LAUNCH_FAILED}
        session.commit()


def launch(
    tasks: BackgroundTasks | None, db: Database, job_id: int, local: Callable[[], object]
) -> None:
    """Start the job with the configured runner, during the request, so a failure to start it is
    on the row the response shows (`TaskRunner.start` has the arguments)."""
    try:
        get_runner().start(job_id, local, tasks)
    except Exception as e:  # never its message: it may carry an address or a token
        status = getattr(getattr(e, "response", None), "status_code", None)  # 403 vs 404
        log.error("couldn't start the task job (%s, status %s)", type(e).__name__, status)
        mark_launch_failed(db, job_id)
