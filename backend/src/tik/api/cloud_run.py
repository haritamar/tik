"""Long tasks as executions of a Cloud Run Job (`TIK_TASK_JOB`), for an app served by Cloud Run:
there the API's CPU is throttled once a response is sent and an idle instance may be stopped, so
the API can't run them itself. The only module that knows the Cloud Run Admin API and the
credentials it takes; `tik.api.launch` chooses it."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from fastapi import BackgroundTasks

from tik.config import task_job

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


class CloudRunJobRunner:
    """Starts an execution of the job, on the app's image, with the arguments `job run <id>`: it
    runs the pending row by its kind and writes its outcome there. `local` isn't used."""

    def start(
        self, job_id: int, local: Callable[[], object], tasks: BackgroundTasks | None
    ) -> None:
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
