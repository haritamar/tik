"""A server's app that runs its own long tasks says so on their rows (#139): after a restart that
cut one off, the files are read and changes work again within minutes, while a scheduled command's
job and one of another instance are left alone."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.api import heartbeat, import_queue
from tik.api.errors import ApiError
from tik.api.guard import no_rebuild
from tik.api.heartbeat import Heartbeat
from tik.api.main import create_app
from tik.api.routes import marketdata
from tik.api.routes.marketdata import LOST_AFTER, claim_job
from tik.cli import main
from tik.config import get_settings
from tik.db.enums import ImportStatus, JobKind, JobStatus
from tik.db.models import Import, Job
from tik.db.session import Database, open_database
from tik.ingest import queue

from .api.test_routes import database

pytestmark = pytest.mark.postgres  # a server's jobs

SILENT = LOST_AFTER + timedelta(seconds=30)


@pytest.fixture
def waiting(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Database, list[int]]]:
    """Two files queued in a portfolio, and then a server that runs its tasks in the app."""
    monkeypatch.setattr("tik.api.routes.imports.kick", lambda *_args: None)
    with TestClient(create_app()) as client:
        client.post("/api/portfolios", json={"name": "Dana"})
        files = [("files", (name, data)) for name, data in (("a.csv", b"a,b\n"), ("b.csv", b"c\n"))]
        ids = [f["staged"]["id"] for f in client.post("/api/imports", files=files).json()]
        database(client)
    for name, value in {
        "TIK_MODE": "server",
        "TIK_TASK_RUNNER": "in_process",
        "TIK_AUTH": "google",
        "TIK_OAUTH_CLIENT_ID": "id",
        "TIK_OAUTH_CLIENT_SECRET": "secret",
        "TIK_SESSION_KEY": "k" * 43,
        "TIK_PUBLIC_URL": "https://tik.example",
    }.items():
        monkeypatch.setenv(name, value)
    db = open_database(get_settings())
    yield db, ids
    marketdata.set_beating(False)
    db.close()


def add(db: Database, kind: JobKind, ago: timedelta | None = None, **fields: Any) -> int:
    """A job another process has been running for 5 minutes, whose last sign of life was `ago`
    (None: it gives none, as a scheduled command)."""
    now = datetime.now(UTC)
    start = now - timedelta(minutes=5)
    fields = {"status": JobStatus.RUNNING, "created_at": start, "started_at": start, **fields}
    with db.sessions() as s:
        job = Job(kind=kind, heartbeat_at=None if ago is None else now - ago, **fields)
        s.add(job)
        s.commit()
        return job.id


def row(db: Database, job_id: int) -> Job:
    with db.sessions() as s:
        return s.get_one(Job, job_id)


def silence(db: Database, job_id: int) -> None:
    with db.sessions() as s:
        s.get_one(Job, job_id).heartbeat_at = datetime.now(UTC) - SILENT
        s.commit()


def statuses(db: Database) -> list[ImportStatus]:
    with db.sessions() as s:
        return list(s.scalars(select(Import.status).order_by(Import.id)))


def take(db: Database) -> None:
    with db.sessions() as s:
        assert queue.claim_next(s) is not None


def finish_workers() -> None:
    for thread in import_queue.running_threads():
        thread.join(timeout=60)
        assert not thread.is_alive()


READ = [ImportStatus.FAILED, ImportStatus.FAILED]  # neither is a report: read, and refused
HALF = [ImportStatus.PROCESSING, ImportStatus.QUEUED]


# ---- whether a job lives ----


def test_a_heartbeat_tells_whether_a_job_lives(waiting: tuple[Database, list[int]]) -> None:
    now = datetime.now(UTC)

    def live(**fields: Any) -> bool:
        job = Job(**{"id": 987003, "kind": JobKind.REBUILD, "created_at": now, **fields})
        return marketdata.is_live(job, now)

    old = now - timedelta(hours=3)
    assert live(created_at=old, started_at=old, heartbeat_at=now - timedelta(minutes=1))
    assert not live(started_at=now, heartbeat_at=now - SILENT)
    assert not live(heartbeat_at=now - SILENT)  # cut off before it started
    assert not live(created_at=now - timedelta(minutes=11), heartbeat_at=now)  # never started
    assert live(started_at=now - timedelta(minutes=69))  # none: the clock
    marketdata._running.add(987003)  # this process's: its own beats may have failed
    mine = Job(id=987003, kind=JobKind.REBUILD, created_at=old, started_at=old)
    mine.heartbeat_at = now - SILENT
    assert marketdata.is_live(mine, now)
    assert not marketdata.is_live(mine, now, by_clock=True)
    mine.heartbeat_at = now
    assert marketdata.is_live(mine, now, by_clock=True)  # what a command on a computer sees


def test_only_a_process_that_beats_gives_its_jobs_a_heartbeat(
    waiting: tuple[Database, list[int]],
) -> None:
    db, _ = waiting
    with db.sessions() as s:  # as `tik job scheduled-refresh` does
        command, _ = claim_job(s, JobKind.MARKETDATA_REFRESH)
    marketdata._running.clear()
    beat = Heartbeat(db, get_settings())
    beat.start()
    try:
        with db.sessions() as s:
            mine, _ = claim_job(s, JobKind.IMPORT_QUEUE)
    finally:
        beat.stop(5)
    assert command.heartbeat_at is None and mine.heartbeat_at is not None
    other = add(db, JobKind.FETCH_KRAKEN, SILENT)
    silence(db, mine.id)
    marketdata.beat(db)
    for job_id, beats in ((mine.id, True), (other, False)):
        at = row(db, job_id).heartbeat_at
        assert at is not None and (at > datetime.now(UTC) - LOST_AFTER) is beats
    assert row(db, command.id).heartbeat_at is None


@pytest.mark.parametrize(
    ("mode", "runner", "read_only", "expected"),
    [
        ("server", "in_process", False, True),
        ("server", "in_process", True, False),
        ("server", "cloud_run_job", False, False),
        ("local", "in_process", False, False),
    ],
)
def test_only_a_server_that_runs_its_own_tasks_beats(
    waiting: tuple[Database, list[int]], monkeypatch: pytest.MonkeyPatch,
    mode: str, runner: str, read_only: bool, expected: bool,
) -> None:  # fmt: skip
    db, _ = waiting
    monkeypatch.setenv("TIK_MODE", mode)
    monkeypatch.setenv("TIK_TASK_RUNNER", runner)
    if runner == "cloud_run_job":
        for name in ("TIK_TASK_JOB", "TIK_GCP_PROJECT", "TIK_GCP_REGION"):
            monkeypatch.setenv(name, "x")
    monkeypatch.setattr(db, "read_only", read_only)
    assert heartbeat.needed(db) is expected


# ---- after a restart ----


def test_after_a_restart_the_cut_off_workers_files_are_read(
    waiting: tuple[Database, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Right after the restart nobody can tell the worker from another instance's; once it has been
    silent for long enough the app itself ends it and reads every file, the held one too."""
    db, _ = waiting
    cut = add(db, JobKind.IMPORT_QUEUE, timedelta(seconds=5))
    take(db)
    app = create_app()
    with TestClient(app):
        assert app.state.queue_thread is None
        app.state.heartbeat.tick()
        assert (statuses(db), row(db, cut).status) == (HALF, JobStatus.RUNNING)
        silence(db, cut)
        app.state.heartbeat.tick()
        finish_workers()
        assert statuses(db) == READ
        assert (row(db, cut).status, row(db, cut).error) == (JobStatus.FAILED, "interrupted")
    assert not app.state.heartbeat.thread.is_alive()
    assert not marketdata._beating


def test_a_start_long_after_the_crash_reads_the_files_at_once(
    waiting: tuple[Database, list[int]],
) -> None:
    db, _ = waiting
    add(db, JobKind.IMPORT_QUEUE, SILENT)
    take(db)
    with TestClient(create_app()):
        finish_workers()
        assert statuses(db) == READ


def test_the_thread_itself_beats(
    waiting: tuple[Database, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _ = waiting
    monkeypatch.setattr(heartbeat, "BEAT_EVERY", timedelta(seconds=0.01))
    ticked = threading.Event()
    monkeypatch.setattr(Heartbeat, "tick", lambda _self: ticked.set())
    beat = Heartbeat(db, get_settings())
    beat.start()
    assert ticked.wait(30)
    beat.stop(30)
    assert not beat.thread.is_alive()


def test_a_cut_off_rebuild_stops_refusing_changes(waiting: tuple[Database, list[int]]) -> None:
    db, _ = waiting
    beat = Heartbeat(db, get_settings())
    cut = add(db, JobKind.REBUILD, timedelta(seconds=5))
    beat._look()
    with db.sessions() as s, pytest.raises(ApiError, match="rebuilding"):
        no_rebuild(s)
    silence(db, cut)
    with db.sessions() as s:
        no_rebuild(s)
    beat.tick()
    finish_workers()
    assert row(db, cut).error == "interrupted"
    assert statuses(db) == READ  # the files that waited for it


def test_an_upload_takes_over_from_a_lost_worker(waiting: tuple[Database, list[int]]) -> None:
    """What claims a job before the next beat ends the lost one the same way."""
    db, _ = waiting
    cut = add(db, JobKind.IMPORT_QUEUE, SILENT)
    take(db)
    import_queue.kick(None, db, get_settings())
    finish_workers()
    assert (statuses(db), row(db, cut).error) == (READ, "interrupted")


# ---- what is left alone ----


def test_a_scheduled_commands_job_is_left_alone(waiting: tuple[Database, list[int]]) -> None:
    db, _ = waiting
    sweep = add(db, JobKind.IMPORT_QUEUE)
    take(db)
    with TestClient(create_app()) as client:
        client.app.state.heartbeat.tick()  # type: ignore[attr-defined]
        finish_workers()
    assert (statuses(db), row(db, sweep).status) == (HALF, JobStatus.RUNNING)
    with db.sessions() as s:  # the clock ends it; its file waits for its own timeout
        s.get_one(Job, sweep).started_at = datetime.now(UTC) - timedelta(minutes=71)
        s.commit()
        _, created = claim_job(s, JobKind.IMPORT_QUEUE)
    assert created and statuses(db) == HALF


def test_an_overlapping_instances_worker_is_left_alone_and_followed(
    waiting: tuple[Database, list[int]],
) -> None:
    """A deploy overlaps two instances: the old one's worker keeps its file, and when it stops with
    files still waiting (it stops between two), the new one goes on."""
    db, _ = waiting
    old = add(db, JobKind.IMPORT_QUEUE, timedelta(seconds=20), status=JobStatus.RUNNING)
    take(db)
    beat = Heartbeat(db, get_settings())
    beat._look()
    beat.tick()
    finish_workers()
    assert (statuses(db), row(db, old).status) == (HALF, JobStatus.RUNNING)
    with db.sessions() as s:
        ended = s.get_one(Job, old)
        ended.status, ended.finished_at = JobStatus.SUCCEEDED, datetime.now(UTC)
        first = s.scalars(select(Import).order_by(Import.id)).first()
        assert first is not None
        first.status = ImportStatus.FAILED
        s.commit()
    beat.tick()
    finish_workers()
    assert statuses(db) == READ


def test_a_scheduled_command_leaves_the_apps_long_job_alone(
    waiting: tuple[Database, list[int]], capsys: pytest.CaptureFixture[str]
) -> None:
    """However long it runs: it says it is alive."""
    db, _ = waiting
    start = datetime.now(UTC) - timedelta(hours=2)
    mine = add(db, JobKind.IMPORT_QUEUE, timedelta(0), created_at=start, started_at=start)
    assert main(["job", "scheduled-imports"]) == 0
    assert "already being worked on" in capsys.readouterr().out
    assert row(db, mine).status is JobStatus.RUNNING


def test_a_worker_that_came_and_went_between_two_looks_is_followed(
    waiting: tuple[Database, list[int]],
) -> None:
    """An upload reached the old instance just before it stopped."""
    db, _ = waiting
    beat = Heartbeat(db, get_settings())
    beat._look()
    now = datetime.now(UTC)
    add(db, JobKind.IMPORT_QUEUE, timedelta(0), status=JobStatus.SUCCEEDED, finished_at=now)
    beat.tick()
    finish_workers()
    assert statuses(db) == READ


def test_files_are_read_after_another_kind_of_job_ended_the_lost_worker(
    waiting: tuple[Database, list[int]],
) -> None:
    db, _ = waiting
    beat = Heartbeat(db, get_settings())
    cut = add(db, JobKind.IMPORT_QUEUE, SILENT)
    take(db)
    with db.sessions() as s:
        claim_job(s, JobKind.MARKETDATA_REFRESH)
    assert row(db, cut).error == "interrupted"
    assert statuses(db) == [ImportStatus.QUEUED, ImportStatus.QUEUED]
    beat.tick()
    finish_workers()
    assert statuses(db) == READ


def test_a_worker_that_gave_up_is_not_started_again(waiting: tuple[Database, list[int]]) -> None:
    db, _ = waiting
    beat = Heartbeat(db, get_settings())
    add(db, JobKind.IMPORT_QUEUE, timedelta(0), status=JobStatus.FAILED,
        error=marketdata.QUEUE_FAILED, finished_at=datetime.now(UTC))  # fmt: skip
    beat.tick()
    finish_workers()
    assert statuses(db) == [ImportStatus.QUEUED, ImportStatus.QUEUED]


def test_an_idle_app_leaves_the_database_alone(
    waiting: tuple[Database, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _ = waiting
    looks: list[int] = []
    monkeypatch.setattr(marketdata, "end_lost", lambda _db: looks.append(1))
    beat = Heartbeat(db, get_settings())
    beat.tick()
    assert len(looks) == 1
    beat._quiet_since -= heartbeat.WATCH_FOR.total_seconds() + 1
    beat.tick()
    assert len(looks) == 1
    with db.sessions() as s:  # a job of its own: it watches again
        claim_job(s, JobKind.MARKETDATA_REFRESH)
    beat.tick()
    marketdata._running.clear()
    beat.tick()
    assert len(looks) == 3


def test_the_apps_own_worker_is_not_started_again_and_again(
    waiting: tuple[Database, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that ends with work left, or whose thread can't start, isn't retried at each beat."""
    db, _ = waiting
    beat = Heartbeat(db, get_settings())

    def broken(*_args: object) -> None:
        raise RuntimeError("can't start new thread")

    marketdata.set_beating(True)
    with monkeypatch.context() as m:
        m.setattr(import_queue, "_start_thread", broken)
        import_queue.kick(None, db, get_settings())
    assert not marketdata.runs_jobs()
    with db.sessions() as s:
        done, _ = claim_job(s, JobKind.IMPORT_QUEUE)
        done.status, done.finished_at = JobStatus.SUCCEEDED, datetime.now(UTC)
        s.commit()
    marketdata._running.clear()
    beat.tick()
    finish_workers()
    assert statuses(db) == [ImportStatus.QUEUED, ImportStatus.QUEUED]


# ---- when something fails ----


def test_an_outage_does_not_end_the_watch(
    waiting: tuple[Database, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _ = waiting
    add(db, JobKind.IMPORT_QUEUE, SILENT)
    take(db)
    beat = Heartbeat(db, get_settings())
    beat._quiet_since -= heartbeat.WATCH_FOR.total_seconds() - 5

    def broken(_db: Database) -> None:
        raise RuntimeError("no database")

    with monkeypatch.context() as m:
        m.setattr(marketdata, "end_lost", broken)
        beat.tick()
    beat._quiet_since -= 10  # past the 15 minutes, had the failed look not counted
    beat.tick()
    finish_workers()
    assert statuses(db) == READ


def test_without_the_thread_the_clock_judges_the_apps_jobs(
    waiting: tuple[Database, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _ = waiting
    beat = Heartbeat(db, get_settings())

    def broken() -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(beat.thread, "start", broken)
    with pytest.raises(RuntimeError):
        beat.start()
    with db.sessions() as s:
        job, _ = claim_job(s, JobKind.MARKETDATA_REFRESH)
    assert job.heartbeat_at is None


def test_a_job_claimed_while_the_app_stops_is_not_left_to_the_clock(
    waiting: tuple[Database, list[int]],
) -> None:
    db, _ = waiting
    beat = Heartbeat(db, get_settings())
    beat.start()
    beat.stop(30)
    with db.sessions() as s:
        job, _ = claim_job(s, JobKind.MARKETDATA_REFRESH)
    assert job.heartbeat_at is not None


def test_a_database_that_fails_is_asked_again(
    waiting: tuple[Database, list[int]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db, _ = waiting
    beat = Heartbeat(db, get_settings())

    def broken(_db: Database) -> None:
        raise RuntimeError("secret-looking")

    with monkeypatch.context() as m:
        m.setattr(marketdata, "beat", broken)
        m.setattr(marketdata, "end_lost", broken)
        beat.tick()
    assert "RuntimeError" in caplog.text and "secret-looking" not in caplog.text
    beat.tick()
    finish_workers()
    assert statuses(db) == [ImportStatus.QUEUED, ImportStatus.QUEUED]  # nothing was over


def test_an_app_whose_heartbeat_cannot_start_still_starts(
    waiting: tuple[Database, list[int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_db: Database) -> bool:
        raise RuntimeError("no")

    monkeypatch.setattr("tik.api.main.needed", broken)
    with TestClient(create_app()) as client:
        assert client.get("/api/health").status_code == 200
        assert client.app.state.heartbeat is None  # type: ignore[attr-defined]


@pytest.mark.postgres_only
def test_a_file_whose_row_is_locked_holds_up_no_job(waiting: tuple[Database, list[int]]) -> None:
    """The lost worker's connection may not be dropped yet (its host vanished), or it lives after
    all: its file is left to its own timeout, and the other one is read."""
    db, [first, second] = waiting
    cut = add(db, JobKind.IMPORT_QUEUE, SILENT)
    take(db)
    with db.sessions() as holder:
        holder.get_one(Import, first, with_for_update=True)
        assert marketdata.end_lost(db) == 1
        assert statuses(db) == HALF
        holder.rollback()
    assert row(db, cut).error == "interrupted"
    with db.sessions() as s:
        assert queue.claim_next(s) == second
