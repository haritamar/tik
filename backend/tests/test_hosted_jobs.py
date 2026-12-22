"""Long tasks as Cloud Run Jobs (old#146): the launcher, hosted job liveness, `tik job ...` and
`tik backup`. No network: the Cloud Run Admin API call and Cloud Storage are fakes."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from tik import backup, objects
from tik.api import cloud_run, import_queue
from tik.api import launch as launcher
from tik.api.errors import ApiError
from tik.api.main import create_app
from tik.api.routes import marketdata
from tik.cli import main
from tik.config import ConfigError, get_settings, jobs_elsewhere, task_runner, tasks_in_process
from tik.db.enums import JobKind, JobStatus
from tik.db.models import Job
from tik.db.session import Database, open_database
from tik.marketdata.refresh import RefreshReport

from .api.test_routes import database, error
from .fake_storage import FakeBuckets

pytestmark = pytest.mark.postgres  # a server's jobs

START_AFTER_RESPONSE = import_queue._start_after_response  # conftest replaces it in each test


def utcnow() -> datetime:
    """The time when the test runs, never when the module was imported (old#554)."""
    return datetime.now(UTC)


@pytest.fixture
def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_TASK_JOB", "tik-task")
    monkeypatch.setenv("TIK_GCP_PROJECT", "proj")
    monkeypatch.setenv("TIK_GCP_REGION", "region-1")


class FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError("secret-looking message https://u:pw@host")


class FakeSession:
    def __init__(self, status: int = 200) -> None:
        self.status, self.calls = status, []  # type: int, list[tuple[str, Any, Any]]

    def post(self, url: str, json: Any, timeout: Any) -> FakeResponse:
        self.calls.append((url, json, timeout))
        return FakeResponse(self.status)


@pytest.fixture
def cloud(hosted: None) -> Iterator[FakeSession]:
    fake = FakeSession()
    cloud_run.set_session_factory(lambda: fake)
    yield fake
    cloud_run.set_session_factory(None)


@pytest.fixture
def db() -> Iterator[Database]:
    assert main(["migrate"]) == 0
    d = open_database(get_settings())
    yield d
    d.close()


def add_job(db: Database, kind: JobKind = JobKind.MARKETDATA_REFRESH, **fields: Any) -> int:
    with db.sessions() as s:
        job = Job(kind=kind, created_at=fields.pop("created_at", utcnow()), **fields)
        job.status = fields.pop("status", JobStatus.PENDING) if "status" in fields else job.status
        s.add(job)
        s.commit()
        return job.id


def row(db: Database, job_id: int) -> Job:
    with db.sessions() as s:
        job = s.get_one(Job, job_id)
        s.expunge(job)
        return job


def fake_refresh(report: RefreshReport | Exception) -> Any:
    """The fake `refresh`; `.retry_failed` lists the flag of each call (old#494)."""

    def refresh(session: Any, today: date, retry_failed: bool = False) -> RefreshReport:
        refresh.retry_failed.append(retry_failed)  # type: ignore[attr-defined]
        if isinstance(report, Exception):
            raise report
        return report

    refresh.retry_failed = list[bool]()  # type: ignore[attr-defined]
    return refresh


# ---- the launcher ----


def test_local_launch_is_a_background_task(db: Database) -> None:
    tasks, ran = BackgroundTasks(), []
    launcher.launch(tasks, db, 7, lambda: ran.append(7))
    assert len(tasks.tasks) == 1
    tasks.tasks[0].func()
    assert ran == [7]


def test_hosted_launch_calls_the_run_api(db: Database, cloud: FakeSession) -> None:
    tasks = BackgroundTasks()
    jid = add_job(db)
    launcher.launch(tasks, db, jid, lambda: pytest.fail("ran in process"))
    assert not tasks.tasks
    [(url, body, timeout)] = cloud.calls
    assert url == (
        "https://run.googleapis.com/v2/projects/proj/locations/region-1/jobs/tik-task:run"
    )
    assert body == {"overrides": {"containerOverrides": [{"args": ["job", "run", str(jid)]}]}}
    assert timeout == cloud_run.TIMEOUT_SECONDS
    assert row(db, jid).status is JobStatus.PENDING


def test_failed_launch_marks_the_job_failed_without_the_message(
    db: Database, cloud: FakeSession, caplog: pytest.LogCaptureFixture
) -> None:
    cloud.status = 500
    jid = add_job(db, result_json={"portfolio_id": 1})
    launcher.launch(BackgroundTasks(), db, jid, lambda: None)
    job = row(db, jid)
    assert (job.status, job.error) == (JobStatus.FAILED, "launch_failed")
    assert job.result_json == {"portfolio_id": 1, "code": "launch_failed"}
    assert job.finished_at is not None
    assert "secret-looking" not in caplog.text and "RuntimeError" in caplog.text


def test_launch_without_project_fails_the_job(
    db: Database, hosted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TIK_GCP_PROJECT")
    jid = add_job(db)
    launcher.launch(BackgroundTasks(), db, jid, lambda: None)
    assert row(db, jid).error == "launch_failed"


def test_mark_launch_failed_leaves_a_started_job(db: Database) -> None:
    jid = add_job(db, status=JobStatus.RUNNING)
    launcher.mark_launch_failed(db, jid)
    assert row(db, jid).status is JobStatus.RUNNING


def test_the_real_session_uses_default_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    import google.auth
    import google.auth.transport.requests as transport

    made: list[Any] = []
    monkeypatch.setattr(google.auth, "default", lambda scopes: ("creds", "p"))
    monkeypatch.setattr(transport, "AuthorizedSession", lambda c: made.append(c) or "session")
    assert cloud_run._session() == "session"
    assert made == ["creds"]


def test_api_hosted_start_refresh_launches_and_failure_shows(
    cloud: FakeSession,
) -> None:
    with TestClient(create_app()) as client:
        client.post("/api/portfolios", json={"name": "Dana"})
        resp = client.post("/api/marketdata/refresh")
        assert resp.status_code == 202 and resp.json()["status"] == "pending"
        assert len(cloud.calls) == 1
        again = client.post("/api/marketdata/refresh")  # one at a time, across processes
        assert again.status_code == 200 and again.json()["id"] == resp.json()["id"]
        assert len(cloud.calls) == 1
        # A rebuild is refused while that (not in this process's memory) refresh runs.
        busy = client.post("/api/admin/rebuild")
        error(busy, 409, "job_running")
        cloud.status = 500
        with database(client).sessions() as s:
            s.execute(text("DELETE FROM jobs"))
            s.commit()
        failed = client.post("/api/marketdata/refresh")
        assert (failed.json()["status"], failed.json()["error"]) == ("failed", "launch_failed")
        assert failed.json()["error_code"] == "launch_failed"
        # nothing is left pending: the next press starts a new one
        cloud.status = 200
        assert client.post("/api/marketdata/refresh").status_code == 202


# ---- choosing the runner ----


@pytest.mark.parametrize(
    ("env", "runner", "elsewhere"),
    [
        ({}, "in_process", False),
        ({"TIK_TASK_JOB": "tik-task"}, "cloud_run_job", True),
        ({"TIK_TASK_JOB": " "}, "in_process", False),
        ({"TIK_TASK_JOB": "tik-task", "TIK_TASK_RUNNER": ""}, "cloud_run_job", True),
        ({"TIK_TASK_JOB": "t", "TIK_TASK_RUNNER": "cloud_run_job"}, "cloud_run_job", True),
        ({"TIK_TASK_RUNNER": " In_Process "}, "in_process", False),
        # On a server the scheduled commands run jobs too, whatever runs the app's own.
        ({"TIK_TASK_RUNNER": "in_process", "TIK_MODE": "server"}, "in_process", True),
        ({"TIK_MODE": "server"}, "in_process", True),
        ({"TIK_MODE": "server", "TIK_TASK_JOB": "tik-task"}, "cloud_run_job", True),
    ],
)
def test_the_settings_choose_the_runner(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], runner: str, elsewhere: bool
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert (task_runner(), jobs_elsewhere()) == (runner, elsewhere)
    assert tasks_in_process() is (runner == "in_process")
    kind = {
        "in_process": launcher.InProcessRunner,
        "cloud_run_job": cloud_run.CloudRunJobRunner,
    }
    assert type(launcher.get_runner()) is kind[runner]


@pytest.mark.parametrize(
    "env",
    [
        {"TIK_TASK_RUNNER": "celery"},
        {"TIK_TASK_RUNNER": "cloud_run_job"},
        {"TIK_TASK_RUNNER": "in_process", "TIK_TASK_JOB": "tik-task"},
    ],
)
def test_contradicting_runner_settings_refuse_to_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str],
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match="TIK_TASK_RUNNER"):
        create_app()
    assert main(["serve", "--dist", str(tmp_path), "--no-open"]) == 1
    assert "TIK_TASK_RUNNER" in capsys.readouterr().out


@pytest.mark.parametrize("request_tasks", [True, False])
def test_any_runner_that_cant_start_a_job_fails_its_row(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    request_tasks: bool,
) -> None:
    class Broken:
        def start(self, job_id: int, local: Any, tasks: Any) -> None:
            raise OSError("secret-looking message")

    monkeypatch.setitem(launcher.RUNNERS, "in_process", Broken)
    jid = add_job(db, result_json={"portfolio_id": 1})
    launcher.launch(BackgroundTasks() if request_tasks else None, db, jid, lambda: None)
    job = row(db, jid)
    assert (job.status, job.error) == (JobStatus.FAILED, "launch_failed")
    assert job.result_json == {"portfolio_id": 1, "code": "launch_failed"}
    assert "secret-looking" not in caplog.text and "OSError" in caplog.text


def test_with_no_request_the_in_process_runner_starts_it_at_once(db: Database) -> None:
    ran: list[int] = []
    launcher.launch(None, db, 7, lambda: ran.append(7))
    assert ran == [7]


def test_the_queue_starts_through_the_run_api_with_no_request(
    db: Database, cloud: FakeSession
) -> None:
    import_queue.kick(None, db, get_settings())  # a rebuild that ended, in a job container
    [(_, body, _)] = cloud.calls
    with db.sessions() as s:
        job = s.query(Job).one()
        assert (job.kind, job.status) == (JobKind.IMPORT_QUEUE, JobStatus.PENDING)
        args = ["job", "run", str(job.id)]
    assert body == {"overrides": {"containerOverrides": [{"args": args}]}}


def test_a_queue_thread_that_cant_start_after_the_response_fails_its_row(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_a: Any) -> None:
        raise RuntimeError("secret-looking message")

    monkeypatch.setattr(import_queue, "_start_thread", broken)
    jid = add_job(db, JobKind.IMPORT_QUEUE)
    START_AFTER_RESPONSE(db, get_settings(), jid)
    assert row(db, jid).error == "launch_failed"
    assert "secret-looking" not in caplog.text


def test_only_the_cloud_run_runner_knows_its_api() -> None:
    source = Path(launcher.__file__).parents[1]
    found = {p.name for p in source.rglob("*.py") if "run.googleapis" in p.read_text("utf-8")}
    assert found == {"cloud_run.py"}


# ---- in process, on a server ----


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that runs long tasks in the app's process. (The app itself starts there only with
    sign-in set up; of the `tik job ...` commands only `scheduled-fetches` looks at that.)"""
    monkeypatch.setenv("TIK_MODE", "server")
    monkeypatch.setenv("TIK_TASK_RUNNER", "in_process")


def test_on_a_server_another_processs_job_is_left_alone(db: Database, server: None) -> None:
    """A scheduled command's refresh is live to the app, and the app's start doesn't end it."""
    other = add_job(db, status=JobStatus.RUNNING, started_at=utcnow() - timedelta(minutes=5))
    assert marketdata.mark_interrupted(db) == 0
    with db.sessions() as s:
        job, created = marketdata.claim_job(s, JobKind.MARKETDATA_REFRESH)
        assert (job.id, created) == (other, False)
        with pytest.raises(ApiError, match="already running"):
            marketdata.claim_job(s, JobKind.REBUILD)
        s.rollback()
        s.get_one(Job, other).started_at = utcnow() - timedelta(minutes=71)
        s.commit()
        job, created = marketdata.claim_job(s, JobKind.MARKETDATA_REFRESH)
    assert created and job.id in marketdata._running  # this process's own
    assert row(db, other).error == "interrupted"


def test_on_a_server_a_job_this_process_runs_is_alive_however_long(server: None) -> None:
    now = utcnow()
    job = Job(id=987002, kind=JobKind.REBUILD, created_at=now - timedelta(hours=3))
    marketdata._running.add(job.id)
    try:
        assert not marketdata.is_live(job, now)  # accepted, and never started
        job.started_at = now - timedelta(hours=3)
        assert marketdata.is_live(job, now)
        assert not marketdata.is_live(job, now, by_clock=True)
    finally:
        marketdata._running.discard(job.id)
    assert not marketdata.is_live(job, now)


def test_an_in_process_server_warns_unless_the_runner_is_said(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for name, value in {
        "TIK_MODE": "server",
        "TIK_AUTH": "google",
        "TIK_OAUTH_CLIENT_ID": "id",
        "TIK_OAUTH_CLIENT_SECRET": "secret",
        "TIK_SESSION_KEY": "k" * 43,
        "TIK_PUBLIC_URL": "https://tik.example",
    }.items():
        monkeypatch.setenv(name, value)
    with TestClient(create_app()):
        pass
    assert "TIK_TASK_RUNNER=in_process" in caplog.text
    caplog.clear()
    monkeypatch.setenv("TIK_TASK_RUNNER", "in_process")
    with TestClient(create_app()):
        pass
    assert "TIK_TASK_RUNNER" not in caplog.text


def test_an_in_process_server_serves_from_one_process_and_runs_scheduled_fetches(
    db: Database,
    server: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["serve", "--dist", str(tmp_path), "--no-open", "--workers", "2"]) == 1
    assert "more than one worker" in capsys.readouterr().out
    monkeypatch.setenv("TIK_AUTH", "google")
    assert main(["job", "scheduled-fetches"]) == 0  # nobody has keys: nothing to fetch


# ---- liveness, hosted ----


def test_hosted_liveness_is_by_time(hosted: None) -> None:
    now = utcnow()

    def job(**kw: Any) -> Job:
        return Job(id=1, kind=JobKind.REBUILD, **{"created_at": now, **kw})

    assert marketdata.is_live(job(), now)
    assert not marketdata.is_live(job(created_at=now - timedelta(minutes=11)), now)
    assert marketdata.is_live(job(started_at=now - timedelta(minutes=69)), now)
    assert not marketdata.is_live(job(started_at=now - timedelta(minutes=71)), now)


def test_local_liveness_is_this_process() -> None:
    j = Job(id=987001, kind=JobKind.REBUILD, created_at=utcnow())
    assert not marketdata.is_live(j)
    marketdata._running.add(j.id)
    try:
        assert marketdata.is_live(j)
    finally:
        marketdata._running.discard(j.id)


def test_hosted_claim_judges_a_dead_job_by_time_and_keeps_a_live_one(
    db: Database, hosted: None
) -> None:
    live = add_job(db, status=JobStatus.RUNNING, started_at=utcnow() - timedelta(minutes=5))
    with db.sessions() as s:
        job, created = marketdata.claim_job(s, JobKind.MARKETDATA_REFRESH)
    assert (job.id, created) == (live, False)
    assert marketdata._running == set() or live not in marketdata._running
    with db.sessions() as s:
        s.get_one(Job, live).started_at = utcnow() - timedelta(minutes=90)
        s.commit()
        job, created = marketdata.claim_job(s, JobKind.MARKETDATA_REFRESH)
    assert created and job.id != live
    assert (row(db, live).status, row(db, live).error) == (JobStatus.FAILED, "interrupted")
    assert job.id not in marketdata._running  # hosted: not this process's


def test_hosted_claim_clears_a_dead_job_of_another_kind_and_refuses_a_live_one(
    db: Database, hosted: None
) -> None:
    dead = add_job(db, JobKind.FETCH_KRAKEN, created_at=utcnow() - timedelta(hours=1))
    with db.sessions() as s:
        _, created = marketdata.claim_job(s, JobKind.REBUILD)
    assert created
    assert row(db, dead).error == "interrupted"
    with db.sessions() as s, pytest.raises(ApiError) as e:
        marketdata.claim_job(s, JobKind.MARKETDATA_REFRESH)
    assert e.value.code == "job_running"


def test_hosted_start_does_not_interrupt_or_refresh(db: Database, hosted: None) -> None:
    jid = add_job(db, status=JobStatus.RUNNING, started_at=utcnow())
    assert marketdata.mark_interrupted(db) == 0
    assert row(db, jid).status is JobStatus.RUNNING
    assert marketdata.start_refresh_if_due(db) is False


def test_hosted_job_out_reports_a_dead_job_as_interrupted(hosted: None) -> None:
    with TestClient(create_app()) as client:
        client.post("/api/portfolios", json={"name": "Dana"})
        d = database(client)
        now = utcnow()
        stale = add_job(d, created_at=now - timedelta(minutes=30))
        fresh = add_job(d, JobKind.FETCH_IBKR, created_at=now, result_json={"portfolio_id": 1})
        got = client.get(f"/api/marketdata/jobs/{stale}").json()
        assert (got["status"], got["error"]) == ("failed", "interrupted")
        assert client.get(f"/api/marketdata/jobs/{fresh}").json()["status"] == "pending"


@pytest.mark.postgres_only
def test_postgres_claim_takes_an_advisory_lock(db: Database) -> None:
    with db.sessions() as s:
        job, created = marketdata.claim_job(s, JobKind.MARKETDATA_REFRESH)
        assert created
        again, created = marketdata.claim_job(s, JobKind.MARKETDATA_REFRESH)
        assert not created and again.id == job.id
    marketdata._running.clear()


# ---- tik job run / scheduled-refresh ----


def test_job_run_refresh(
    db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = fake_refresh(RefreshReport())
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake)
    jid = add_job(db)
    assert main(["job", "run", str(jid)]) == 0
    assert fake.retry_failed == [True]  # a job the user started asks again after a failure
    job = row(db, jid)
    assert job.status is JobStatus.SUCCEEDED and job.started_at and job.finished_at
    assert "succeeded" in capsys.readouterr().out


def test_job_run_failure_is_non_zero(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(ValueError("x")))
    jid = add_job(db)
    assert main(["job", "run", str(jid)]) == 1
    assert row(db, jid).status is JobStatus.FAILED


def test_job_run_partial_refresh_exits_zero_and_a_broken_one_does_not(
    db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Some sources failing is on the row and Data (no alert): decided from the stored report,
    not from its text. A refresh that broke before reporting still alerts."""
    from tik.notes import Note

    report = RefreshReport(failed=True)
    report.say(Note("cpi_failed", "CPI: failed", reason="timeout"), "failure")
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(report))
    jid = add_job(db)
    assert main(["job", "run", str(jid)]) == 0
    assert "failed, shown to the user" in capsys.readouterr().out
    assert row(db, jid).status is JobStatus.FAILED
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(OSError("down")))
    broken = add_job(db)
    assert main(["job", "run", str(broken)]) == 1
    assert row(db, broken).result_json == {"code": "refresh_broke"}  # tik's own error: no reason


def test_a_partial_refresh_stored_by_an_earlier_release_still_exits_zero(db: Database) -> None:
    from tik.cli import _job_outcome

    jid = add_job(db, status=JobStatus.FAILED, error="some sources failed; see the lines")
    assert _job_outcome(db, jid) == 0
    other = add_job(db, status=JobStatus.FAILED, error="OperationalError: locked")
    assert _job_outcome(db, other) == 1


def test_a_fetch_the_broker_refused_raises_no_alert() -> None:
    from tik.cli import USER_LEVEL_CODES
    from tik.ingest.fetch import REASONS

    assert {*REASONS.values(), "fetch_failed"} <= USER_LEVEL_CODES


def test_job_run_refuses_unknown_and_not_pending(db: Database) -> None:
    assert main(["job", "run", "424242"]) == 1
    for status in (JobStatus.RUNNING, JobStatus.SUCCEEDED, JobStatus.FAILED):
        jid = add_job(db, status=status, error="kept")
        assert main(["job", "run", str(jid)]) == 1
        job = row(db, jid)
        assert (job.status, job.error, job.started_at) == (status, "kept", None)


def test_job_run_dispatches_by_kind(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def done(*names: str) -> Any:
        def run(*args: Any) -> None:
            calls.append((*names, *[a for a in args if isinstance(a, (int, str))]))
            with db.sessions() as s:
                s.get_one(
                    Job, args[-2] if names == ("fetch",) else args[-1]
                ).status = JobStatus.SUCCEEDED
                s.commit()

        return run

    monkeypatch.setattr("tik.api.routes.admin.run_rebuild", done("rebuild"))
    monkeypatch.setattr("tik.api.routes.fetches.run_fetch", done("fetch"))
    ids = {k: add_job(db, k) for k in (JobKind.REBUILD, JobKind.FETCH_KRAKEN, JobKind.FETCH_IBKR)}
    for jid in ids.values():
        assert main(["job", "run", str(jid)]) == 0
    assert calls == [
        ("rebuild", ids[JobKind.REBUILD]),
        ("fetch", ids[JobKind.FETCH_KRAKEN], "kraken"),
        ("fetch", ids[JobKind.FETCH_IBKR], "ibkr"),
    ]


@pytest.mark.parametrize(
    ("code", "exit_code"),
    [("keys_missing", 0), ("fetch_failed", 0), ("stage_failed", 0), ("internal_error", 1)],
)
def test_job_run_user_level_failures_exit_zero(
    db: Database, monkeypatch: pytest.MonkeyPatch, code: str, exit_code: int
) -> None:
    """A failure the user sees and fixes on their page doesn't fail the execution (no alert)."""

    def fail(_db: Any, _settings: Any, job_id: int, _source: str) -> None:
        with db.sessions() as s:
            job = s.get_one(Job, job_id)
            job.status, job.error, job.result_json = JobStatus.FAILED, "x", {"code": code}
            s.commit()

    monkeypatch.setattr("tik.api.routes.fetches.run_fetch", fail)
    jid = add_job(db, JobKind.FETCH_KRAKEN)
    assert main(["job", "run", str(jid)]) == exit_code


def test_scheduled_refresh_runs_one(
    db: Database, monkeypatch: pytest.MonkeyPatch, hosted: None
) -> None:
    fake = fake_refresh(RefreshReport())
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake)
    assert main(["job", "scheduled-refresh"]) == 0
    assert fake.retry_failed == [False]  # the scheduled one never repeats a failed request
    with db.sessions() as s:
        jobs = list(s.query(Job))
    assert [j.status for j in jobs] == [JobStatus.SUCCEEDED]


def test_scheduled_refresh_failure_is_non_zero(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake_refresh(OSError("x")))
    assert main(["job", "scheduled-refresh"]) == 1


def test_scheduled_refresh_partly_failed_is_zero(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some sources failed: on the row (failed), but no failed execution, so no daily alert."""
    monkeypatch.setattr(
        "tik.api.routes.marketdata.refresh", fake_refresh(RefreshReport(failed=True))
    )
    assert main(["job", "scheduled-refresh"]) == 0
    with db.sessions() as s:
        jobs = list(s.query(Job))
    assert [j.status for j in jobs] == [JobStatus.FAILED]


def test_scheduled_refresh_skips_when_busy(
    db: Database, monkeypatch: pytest.MonkeyPatch, hosted: None
) -> None:
    monkeypatch.setattr(
        "tik.api.routes.marketdata.refresh", fake_refresh(AssertionError("must not run"))
    )
    running = add_job(db, status=JobStatus.RUNNING, started_at=utcnow())
    assert main(["job", "scheduled-refresh"]) == 0  # one is running: nothing to do
    assert row(db, running).status is JobStatus.RUNNING
    with db.sessions() as s:
        s.get_one(Job, running).status = JobStatus.SUCCEEDED
        s.commit()
    add_job(db, JobKind.REBUILD, status=JobStatus.RUNNING, started_at=utcnow())
    assert main(["job", "scheduled-refresh"]) == 0  # a rebuild runs: not now
    with db.sessions() as s:
        assert s.query(Job).count() == 2


# ---- tik backup ----


@pytest.fixture
def buckets() -> Iterator[FakeBuckets]:
    fake = FakeBuckets()
    objects.set_bucket_opener(fake.open)
    yield fake
    objects.set_bucket_opener(None)


SECRET_URL = "postgresql://owner:hunter2@db.example/tik"


def fake_pg_dump(content: bytes = b"PGDMP", code: int = 0) -> Any:
    seen: dict[str, Any] = {}

    def run(cmd: list[str], **kw: Any) -> None:
        seen["cmd"], seen["kw"] = cmd, kw
        if code:
            raise subprocess.CalledProcessError(code, cmd)
        for arg in cmd:
            if arg.startswith("--file="):
                Path(arg.removeprefix("--file=")).write_bytes(content)

    run.seen = seen  # type: ignore[attr-defined]
    return run


def test_backup_uploads_a_dated_dump(
    buckets: FakeBuckets, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TIK_BACKUP_DB_URL", SECRET_URL)
    monkeypatch.setenv("TIK_BACKUP_BUCKET", "backups")
    run = fake_pg_dump()
    monkeypatch.setattr(subprocess, "run", run)
    when = datetime(2026, 12, 6, 1, 2, 3, tzinfo=UTC)
    assert backup.run_backup(when) == "tik-20261206-010203.dump"
    assert run.seen["cmd"][:2] == ["pg_dump", "--format=custom"]
    assert buckets.bucket("backups").objects["tik-20261206-010203.dump"].data == b"PGDMP"
    assert main(["backup"]) == 0
    out = capsys.readouterr().out
    assert "hunter2" not in out and "saved tik-" in out


def test_backup_does_not_overwrite(buckets: FakeBuckets, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_BACKUP_DB_URL", SECRET_URL)
    monkeypatch.setenv("TIK_BACKUP_BUCKET", "backups")
    monkeypatch.setattr(subprocess, "run", fake_pg_dump())
    when = datetime(2026, 12, 6, tzinfo=UTC)
    backup.run_backup(when)
    with pytest.raises(backup.BackupError, match="AlreadyExistsError"):
        backup.run_backup(when)


@pytest.mark.parametrize(
    ("runner", "message"),
    [
        (fake_pg_dump(code=2), "pg_dump failed (exit 2)"),
        (fake_pg_dump(content=b""), "wrote nothing"),
    ],
)
def test_backup_failures_are_loud_and_leave_nothing(
    buckets: FakeBuckets,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    runner: Any,
    message: str,
) -> None:
    monkeypatch.setenv("TIK_BACKUP_DB_URL", SECRET_URL)
    monkeypatch.setenv("TIK_BACKUP_BUCKET", "backups")
    monkeypatch.setattr(subprocess, "run", runner)
    assert main(["backup"]) == 1
    out = capsys.readouterr().out
    assert message in out and "hunter2" not in out
    assert buckets.bucket("backups").objects == {}


def test_backup_missing_tool_timeout_and_config(
    buckets: FakeBuckets, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(backup.BackupError, match="must be set"):
        backup.run_backup()
    monkeypatch.setenv("TIK_BACKUP_DB_URL", SECRET_URL)
    monkeypatch.setenv("TIK_BACKUP_BUCKET", "backups")

    def missing(cmd: list[str], **kw: Any) -> None:
        raise FileNotFoundError("pg_dump")

    def slow(cmd: list[str], **kw: Any) -> None:
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(backup.BackupError, match="not installed"):
        backup.run_backup()
    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(backup.BackupError, match="timed out"):
        backup.run_backup()


def pg_client_problem(server_major: int) -> str | None:
    """Why this machine can't dump and restore a database of that server, or None."""
    for tool in ("pg_dump", "pg_restore"):
        try:
            done = subprocess.run([tool, "--version"], capture_output=True, text=True)
        except FileNotFoundError:
            return f"{tool} is not installed"
        found = re.search(r"\(PostgreSQL\) (\d+)", done.stdout)
        if found is None:
            return f"{tool} --version failed (exit {done.returncode}): {done.stderr.strip()}"
        if int(found[1]) != server_major:
            return f"{tool} is version {found[1]}, and the server {server_major}"
    return None


@pytest.mark.postgres_only
def test_backup_restores_on_postgres(
    buckets: FakeBuckets, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import uuid

    from sqlalchemy.engine import make_url

    assert main(["migrate"]) == 0
    db = open_database(get_settings())
    add_job(db)
    with db.engine.connect() as conn:
        server = conn.execute(text("SHOW server_version_num")).scalar_one()
    db.close()
    if problem := pg_client_problem(int(server) // 10000):
        # CI's `postgres` job has the client: there a skip would hide that backups went untested.
        if os.environ.get("CI"):
            pytest.fail(problem)
        pytest.skip(problem)
    url = make_url(get_settings().db_url)

    def libpq(database: str | None) -> str:  # as pg_dump takes it: without SQLAlchemy's driver
        plain = url.set(drivername="postgresql", database=database)
        return plain.render_as_string(hide_password=False)

    monkeypatch.setenv("TIK_BACKUP_DB_URL", libpq(url.database))
    monkeypatch.setenv("TIK_BACKUP_BUCKET", "backups")
    name = backup.run_backup()
    dump = tmp_path / name
    dump.write_bytes(buckets.bucket("backups").objects[name].data)
    target = f"tik_restore_{uuid.uuid4().hex[:8]}"
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{target}"'))
    try:
        subprocess.run(
            ["pg_restore", "--no-owner", f"--dbname={libpq(target)}", str(dump)], check=True
        )
        engine = create_engine(url.set(database=target))
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM jobs")).scalar() == 1
        engine.dispose()
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{target}" WITH (FORCE)'))
        admin.dispose()


# ---- the import queue's job and sweep (old#502) ----


def queued_file(db: Database, name: str = "a.csv", data: bytes = b"a,b\n1,2\n") -> int:
    """A file an upload queued, with its raw copy."""
    from tik.db.enums import ImportStatus
    from tik.db.models import Import, Portfolio
    from tik.ingest.raw_store import raw_store, sha256_hex

    now = utcnow()
    with db.sessions() as s:
        portfolio = Portfolio(name="P")
        s.add(portfolio)
        s.flush()
        imp = Import(
            portfolio_id=portfolio.id,
            file_name=name,
            file_sha256=sha256_hex(data),
            raw_path=raw_store(get_settings()).put(data, ".csv"),
            imported_at=now,
            queued_at=now,
            status=ImportStatus.QUEUED,
        )
        s.add(imp)
        s.commit()
        return imp.id


def test_job_run_reads_the_import_queue(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    from tik.db.enums import ImportStatus
    from tik.db.models import Import

    queued = queued_file(db)
    jid = add_job(db, JobKind.IMPORT_QUEUE)
    assert main(["job", "run", str(jid)]) == 0
    assert "succeeded" in capsys.readouterr().out
    assert row(db, jid).status is JobStatus.SUCCEEDED
    with db.sessions() as s:
        assert s.get_one(Import, queued).status is ImportStatus.FAILED  # not a report


def test_the_import_sweep_runs_a_worker_only_when_there_is_work(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    from tik.db.enums import ImportStatus
    from tik.db.models import Import

    assert main(["job", "scheduled-imports"]) == 0  # nothing to do: quiet, no job
    assert capsys.readouterr().out == ""
    with db.sessions() as s:
        assert s.query(Job).count() == 0
    queued = queued_file(db)
    assert main(["job", "scheduled-imports"]) == 0
    assert "succeeded" in capsys.readouterr().out
    with db.sessions() as s:
        assert s.get_one(Import, queued).status is ImportStatus.FAILED
        (job,) = s.query(Job).all()
        assert job.kind is JobKind.IMPORT_QUEUE and job.status is JobStatus.SUCCEEDED


def test_the_import_sweep_leaves_a_live_worker_and_a_rebuild_alone(
    db: Database, hosted: None, capsys: pytest.CaptureFixture[str]
) -> None:
    queued_file(db)
    running = add_job(db, JobKind.IMPORT_QUEUE, status=JobStatus.RUNNING, started_at=utcnow())
    assert main(["job", "scheduled-imports"]) == 0
    assert "already being worked on" in capsys.readouterr().out
    assert row(db, running).status is JobStatus.RUNNING
    with db.sessions() as s:
        s.get_one(Job, running).status = JobStatus.SUCCEEDED
        s.commit()
    add_job(db, JobKind.REBUILD, status=JobStatus.RUNNING, started_at=utcnow())
    assert main(["job", "scheduled-imports"]) == 0
    assert "rebuild is running" in capsys.readouterr().out


def test_the_import_sweep_puts_back_a_dead_workers_file(db: Database) -> None:
    from tik.db.enums import ImportStatus
    from tik.db.models import Import

    queued = queued_file(db)
    with db.sessions() as s:
        imp = s.get_one(Import, queued)
        imp.status, imp.processing_since = ImportStatus.PROCESSING, utcnow() - timedelta(minutes=30)
        s.commit()
    assert main(["job", "scheduled-imports"]) == 0
    with db.sessions() as s:
        assert s.get_one(Import, queued).status is ImportStatus.FAILED  # read again, not a report


def test_a_broken_import_worker_exits_non_zero(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued_file(db)

    def boom(*_a: object, **_k: object) -> bool:
        raise RuntimeError("x")

    monkeypatch.setattr("tik.api.import_queue._step", boom)
    assert main(["job", "scheduled-imports"]) == 1
