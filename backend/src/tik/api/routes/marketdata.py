"""Market data refresh as a background job: fetch what's missing (CPI, exchange rates, prices),
the only way the app reaches the network. The UI starts it and polls the job."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from functools import partial
from itertools import islice
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Response
from sqlalchemy import select, update
from sqlalchemy import text as sql
from sqlalchemy.orm import Session

from tik.api.deps import (
    AdminOnly,
    PortfolioDep,
    SessionDep,
    SettingsDep,
    UserDep,
    WritablePortfolioDep,
    WritableSessionDep,
    database,
)
from tik.api.errors import ApiError, not_found
from tik.api.guard import NoRebuild
from tik.api.launch import launch
from tik.api.routes.securities import portfolio_security_ids
from tik.api.schemas import Id, JobOut, RebuildProgressOut, RefreshResultOut
from tik.api.warming import warm
from tik.config import jobs_elsewhere, tasks_in_process
from tik.db.enums import JobKind, JobStatus
from tik.db.models import Job, Portfolio, Security, User
from tik.db.session import Database
from tik.ingest import queue
from tik.marketdata.failure import MISMATCH, reason_of_text
from tik.marketdata.refresh import (
    SEPARATE,
    _describe,
    label,
    most_without_exposure,
    newest_shared_prices,
    refresh,
    separate_note,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/marketdata", tags=["market data"])

# Jobs this process runs. A pending or running job it doesn't run is taken to have died with an
# earlier process (a restart); a second API process on this machine would be mistaken for one
# (see docs/plan/11-api.md, "Decided (Phase 8d, market data job and settings)").
_running: set[int] = set()
_claimed: set[int] = set()  # every job this process has claimed to run itself
# How far a rebuild this process runs is, on SQLite only: there no other connection can write it on
# the job's row (`admin.ProgressRecorder`).
_progress: dict[int, dict[str, int]] = {}
_start_lock = threading.Lock()  # "is one running? if not, start one" as one step
# A job its process accepted but never started (its response failed before the task ran).
NEVER_STARTED = timedelta(minutes=5)
# On a server (`jobs_elsewhere`) other processes run jobs too, so a job missing from `_running` may
# still be alive: it is judged dead by time. A pending one that nothing started after this long; a
# running one past the task job's timeout (60 minutes, set where it is deployed) plus a margin.
HOSTED_NEVER_STARTED = timedelta(minutes=10)
HOSTED_MAX_RUN = timedelta(minutes=60 + 10)
# A server's app that runs its tasks itself says so on their rows (`tik.api.heartbeat`); one that
# hasn't for this long is dead, whatever the times above say. Several beats (30 seconds apart).
LOST_AFTER = timedelta(minutes=3)
QUEUE_FAILED = "queue_failed"  # the error of an import queue worker that kept breaking
ADVISORY_KEY = 0x74696B6A  # "tikj": Postgres advisory lock that makes claim_job one at a time
DUE_AFTER = timedelta(days=1)  # the refresh at app start runs if the last success is older
RETRY_AFTER = timedelta(hours=1)


_beating = False  # whether this process writes heartbeats, so a job it claims starts with one


def set_beating(on: bool) -> None:
    global _beating
    _beating = on


def is_live(job: Job, now: datetime | None = None, by_clock: bool = False) -> bool:
    """Whether something is running a job that is pending or running. Locally: this process
    (`_running`). On a server other processes run jobs too (`jobs_elsewhere`): one that this
    process is running is alive however long it takes, one with a heartbeat while that is recent,
    and for any other the clock tells.
    `by_clock`: judge by the row's times whatever this process is (a command on someone's computer
    looking at a database whose jobs run elsewhere)."""
    if not by_clock and not jobs_elsewhere():
        return job.id in _running
    now = now or datetime.now(UTC)
    if job.started_at is None and job.created_at < now - HOSTED_NEVER_STARTED:
        return False  # accepted and never started, though its process may live on
    if not by_clock and job.id in _running:
        return True
    if job.heartbeat_at is not None:
        return job.heartbeat_at >= now - LOST_AFTER
    return job.started_at is None or job.started_at >= now - HOSTED_MAX_RUN


# What a refresh that finished with some failures stores as its error: the English fallback (the CLI
# and a build that doesn't know the code), never what the UI shows. Jobs stored before the reasons
# have only this text, so it still marks a refresh that ran to the end.
PARTIAL_REFRESH_ERROR = "some sources failed; see the lines"
# The error codes the UI words for a refresh job (`JobOut.error_code`).
REFRESH_PARTIAL = "refresh_partial"  # some sources failed, others were updated
REFRESH_FAILED = "refresh_failed"  # every source that was asked failed
REFRESH_BROKE = "refresh_broke"  # the job itself failed before it could report: tik's own error
# Results that show a price or rate source answered (a figure, even "nothing new"). CPI is left
# out: the refresh counts as failed when none of these answered and something failed.
ANSWERED = frozenset({"fx_new", "prices_new", "earlier_prices_new"})
# Notes that name a reason a source failed, and the older ones' reason from their text.
REASONED = frozenset(
    {
        "prices_failed",
        "earlier_prices_failed",
        "cpi_failed",
        "fx_failed",
        "fx_boi_failed",
        "ter_failed",
        "mix_failed",
        "house_index_failed",
        "risk_free_failed",
    }
)


def reported(job: Job) -> bool:
    """Whether a refresh job ran to the end and reported what each source did (some of them may
    have failed), as opposed to one that broke. Decided from the stored report, with the old
    text for jobs stored before it was kept in full."""
    return "results" in (job.result_json or {}) or job.error == PARTIAL_REFRESH_ERROR


def refresh_code(job: Job) -> str | None:
    """The code of a failed refresh job that reported, from its stored results (not from its
    text): `refresh_failed` when no price or rate source answered, else `refresh_partial`."""
    result = job.result_json or {}
    if "results" not in result:
        return REFRESH_PARTIAL  # stored before the results: only "some sources failed" is known
    told = [*result["results"], *result.get("scoped", [])]
    answered = any(r["code"] in ANSWERED for r in told)
    return REFRESH_PARTIAL if answered else REFRESH_FAILED


def with_reason(code: str, params: dict[str, Any], text: str, scoped: bool) -> dict[str, Any]:
    """A stored failure's parameters with its reason: notes stored before the reasons were
    kept have none, so it is read from their English text (a line that came from one portfolio's
    own rows is a mismatch with its reports)."""
    if code not in REASONED or "reason" in params:
        return params
    return {**params, "reason": MISMATCH if scoped else reason_of_text(text)}


def separate_ids(result: dict[str, Any], mine: set[int]) -> set[int]:
    """The portfolio's funds that a stored refresh says are priced separately."""
    return {r["security_id"] for r in result.get("results", []) if r["code"] in SEPARATE} & mine


def with_current_prices(
    result: dict[str, Any], mine: set[int], newest: dict[int, date]
) -> dict[str, Any]:
    """A stored refresh whose lines on funds priced separately (hosted) say what is stored now
    (`newest`): a command updates those prices without a refresh, so the day kept with it may be
    old."""
    ids = separate_ids(result, mine)
    if not ids:
        return result
    notes = {i: separate_note(newest.get(i)) for i in ids}
    old: set[tuple[int, str]] = set()  # the same lines in `securities`, known by their text
    results = []
    for r in result["results"]:
        if r["code"] in SEPARATE and r["security_id"] in notes:
            old.add((r["security_id"], r["text"]))
            note = notes[r["security_id"]]
            r = {**r, "code": note.code, "params": note.params, "text": str(note)}
        results.append(r)
    securities = [
        (i, str(notes[i]) if (i, text) in old else text) for i, text in result.get("securities", [])
    ]
    return {**result, "results": results, "securities": securities}


def job_out(session: Session, job: Job, mine: set[int], portfolio_id: int) -> JobOut:
    [out] = jobs_out(session, [job], mine, portfolio_id)
    return out


def jobs_out(
    session: Session, jobs: Sequence[Job], mine: set[int], portfolio_id: int
) -> list[JobOut]:
    """The jobs, as the portfolio sees them (`_job_out`). What their lines need is loaded once for
    all of them: the securities they name and the newest prices of funds priced separately."""
    named: set[int] = set()
    separate: set[int] = set()
    for job in jobs:
        result = job.result_json or {}
        named |= {i for i, _ in result.get("securities", []) if i in mine}
        named |= {r["security_id"] for r in result.get("results", []) if r["security_id"] in mine}
        named |= {
            r["security_id"] for r in result.get("scoped", []) if r["portfolio_id"] == portfolio_id
        }
        separate |= separate_ids(result, mine)
    securities: dict[int, Security] = {}
    if named:
        found = session.scalars(select(Security).where(Security.id.in_(named)))
        securities = {s.id: s for s in found}
    newest = newest_shared_prices(session, separate) if separate else {}
    return [_job_out(job, mine, portfolio_id, securities, newest) for job in jobs]


def _job_out(
    job: Job,
    mine: set[int],
    portfolio_id: int,
    securities: dict[int, Security],
    newest: dict[int, date],
) -> JobOut:
    """The job, with only the lines about the portfolio's securities (`mine`) and those caused by
    its own rows: a refresh covers every portfolio's, and each portfolio sees only their own."""
    result = with_current_prices(job.result_json or {}, mine, newest)
    shown: list[str] = list(result.get("general", []))
    for security_id, text in result.get("securities", []):
        security = securities.get(security_id) if security_id in mine else None
        if security is None:  # not said, not even counted: it would show others hold more
            continue
        shown.append(f"{label(security)}: {text}")
    results: list[RefreshResultOut] = []
    # (security id, code, source) of this portfolio's own lines: a bond is asked of two sources, and
    # what one of them did doesn't hide the other's.
    told: set[tuple[int, str, object]] = set()
    for found in result.get("scoped", []):
        security = securities.get(found["security_id"])
        if found["portfolio_id"] != portfolio_id or security is None:
            continue
        told.add((found["security_id"], found["code"], found["params"].get("provider")))
        shown.append(f"{label(security)}: {found['text']}")
        results.append(RefreshResultOut(
            security_id=found["security_id"], security_name=security.name,
            level=found["level"], code=found["code"], text=found["text"],
            params=with_reason(found["code"], found["params"], found["text"], True)))  # fmt: skip
    for found in result.get("results", []):
        security = None
        if found["security_id"] is not None:
            security = securities.get(found["security_id"])
            if found["security_id"] not in mine or security is None:
                continue
            if (found["security_id"], found["code"], found["params"].get("provider")) in told:
                continue  # its own line says it, with its own reason: not twice
            line = f"{label(security)}: {found['text']}"
            if line not in shown:  # a line for later holders only (`RefreshReport.for_others`)
                shown.append(line)
        results.append(RefreshResultOut(
            security_id=found["security_id"],
            security_name=None if security is None else security.name,
            level=found["level"], code=found["code"], text=found["text"],
            params=with_reason(found["code"], found["params"], found["text"],
                               False)))  # fmt: skip
    # Decided from the portfolio's own funds: counted over everyone's, it would tell of others'.
    changed = most_without_exposure(
        (r["security_id"], r["code"], r["params"])
        for r in result.get("results", [])
        if r["security_id"] in mine
    )
    if changed is not None:
        shown.append(str(changed))
        results.append(RefreshResultOut(
            security_id=None, security_name=None, level="warning", code=changed.code,
            text=str(changed), params=changed.params))  # fmt: skip
    status, error, code = job.status, job.error, result.get("code")
    if job.kind is JobKind.MARKETDATA_REFRESH and status is JobStatus.FAILED and code is None:
        if reported(job):
            code = refresh_code(job)  # decided from the results, whatever the text says
        elif error == "interrupted":
            code = "interrupted"
        elif error is not None:
            code = REFRESH_BROKE  # tik's own error, whatever the exception was
    if status in (JobStatus.PENDING, JobStatus.RUNNING) and not is_live(job):
        # Nothing here runs it: its process died (a restart cut it off).
        status, error, code = JobStatus.FAILED, "interrupted", "interrupted"
    progress = None
    if status is JobStatus.RUNNING:  # the row of one that was cut off still has its last count
        progress = _progress.get(job.id) or result.get("progress")
    return JobOut(id=job.id, kind=job.kind, status=status, created_at=job.created_at,
                  started_at=job.started_at, finished_at=job.finished_at, lines=shown,
                  results=results, error=error, import_id=result.get("import_id"),
                  saved=bool(result.get("saved")),
                  error_code=code, error_names=result.get("names", []),
                  rebuild=result.get("rebuild"),
                  rebuild_progress=progress and RebuildProgressOut.model_validate(progress),
                  problems=result.get("problems", []))  # fmt: skip


def run_refresh(
    db: Database,
    job_id: int,
    retry_failed: bool = False,
    then: Callable[[], None] | None = None,
) -> None:
    """The job itself, after the response: its own session, its outcome on the job row.
    `retry_failed`: the user started it (Data's button), so Yahoo is asked again after a failure.
    `then`: what the app does once the job is over, before the figures are warmed: start the import
    queue's worker for the previews that new rates marked due. A `tik job` command gives none: a
    worker started there would die with it, and the scheduled sweep recomputes them."""
    try:
        with db.sessions() as session:
            job = session.get_one(Job, job_id)
            if job.status is not JobStatus.PENDING:
                return  # given up on as interrupted before it got to start
            job.status, job.started_at = JobStatus.RUNNING, datetime.now(UTC)
            session.commit()
            try:
                report = refresh(session, date.today(), retry_failed=retry_failed)
            except Exception as e:  # recorded on the job: nobody waits on this thread
                session.rollback()
                log.exception("market data refresh failed")
                job = session.get_one(Job, job_id)
                job.status, job.error = JobStatus.FAILED, _describe(e)
                job.result_json = {"code": REFRESH_BROKE}
            else:
                job = session.get_one(Job, job_id)
                job.status = JobStatus.FAILED if report.failed else JobStatus.SUCCEEDED
                job.result_json = {
                    "general": report.general,
                    "securities": report.securities,
                    "scoped": [
                        {
                            "portfolio_id": pid,
                            "security_id": sid,
                            "level": level,
                            "code": n.code,
                            "params": n.params,
                            "text": str(n),
                        }
                        for pid, sid, level, n in report.scoped
                    ],
                    "results": [
                        {
                            "security_id": sid,
                            "level": level,
                            "code": n.code,
                            "params": n.params,
                            "text": str(n),
                        }
                        for sid, level, n in report.results
                    ],
                }
                if report.failed:
                    job.error = PARTIAL_REFRESH_ERROR
            job.finished_at = datetime.now(UTC)
            session.commit()
    except Exception:  # the job row couldn't be updated (a locked database): it
        log.exception(
            "couldn't record the refresh job's outcome"
        )  # ends as interrupted (`is_live`)
    finally:
        _running.discard(job_id)
    if then is not None:
        then()
    warm(db)  # the job row is final; new prices and rates moved the data version


def _lock_jobs(session: Session) -> None:
    """The API and the job containers are different processes: on Postgres, one at a time across
    them, until the transaction ends. (In this process: `_start_lock`.)"""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(sql("SELECT pg_advisory_xact_lock(:key)"), {"key": ADVISORY_KEY})


def _interrupt(session: Session, job: Job, now: datetime) -> None:
    """End a job nothing runs any more. If it is an import queue's worker that had a heartbeat, the
    files it held go back to the queue with it: only one worker runs at a time, so every file being
    read was its. (Another's are put back by their own timeout, `queue.PROCESSING_TIMEOUT`.)"""
    _running.discard(job.id)
    job.status, job.error, job.finished_at = JobStatus.FAILED, "interrupted", now
    if job.kind is JobKind.IMPORT_QUEUE and job.heartbeat_at is not None:
        queue.requeue_held(session)


def claim_job(
    session: Session,
    kind: JobKind,
    result: dict[str, Any] | None = None,
    owner: int | None = None,
) -> tuple[Job, bool]:
    """The job of this kind already pending or running, or a new pending one (True): one at a
    time. A new job is this process's (`_running`); the caller starts it. Jobs of this kind that
    an earlier process left behind are marked interrupted. `owner` (a user id, hosted only):
    one at a time per user, so another user's live job of this kind is no one's business here
    (filtered in Python over the few active jobs: JSON queries differ between the databases)."""
    with _start_lock:
        now = datetime.now(UTC)
        hosted = jobs_elsewhere()
        _lock_jobs(session)  # held until the commit below
        # A rebuild runs alone: it waits for every other job, and they wait for it.
        others = select(Job).where(
            Job.kind != kind, Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING])
        )
        for other in session.scalars(others):
            if is_live(other, now):
                if JobKind.REBUILD in (kind, other.kind):
                    raise ApiError(
                        409, "job_running", "a refresh, fetch or rebuild is already running"
                    )
            elif hosted:  # dead (never started, lost or past its timeout): would block a rebuild
                _interrupt(session, other, now)
        active = select(Job).where(
            Job.kind == kind, Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING])
        )
        current = None
        for job in session.scalars(active):
            if (
                hosted
                and owner is not None
                and (job.result_json or {}).get("user_id") != owner
                and is_live(job, now)
            ):
                continue  # another user's, running: theirs to wait for
            never_started = job.started_at is None and job.created_at < now - NEVER_STARTED
            if is_live(job, now) and (hosted or not never_started):
                current = job
            else:
                _interrupt(session, job, now)
        created = current is None
        if current is None:
            current = Job(kind=kind, status=JobStatus.PENDING, created_at=now, result_json=result)
            current.heartbeat_at = now if _beating else None
            session.add(current)
            session.flush()
            if tasks_in_process():
                _running.add(current.id)
                _claimed.add(current.id)
        session.commit()
    return current, created


def mark_interrupted(db: Database) -> int:
    """At the local app's start: no job of an earlier process is still running, so every pending or
    running one is marked failed ("interrupted"). (A second API process on this machine would be
    mistaken for an earlier one, as everywhere else here.)"""
    if db.read_only or jobs_elsewhere():
        return 0  # on a server other processes run jobs too: see `is_live` and `end_lost`
    with _start_lock, db.sessions() as session:
        now = datetime.now(UTC)
        active = select(Job).where(
            Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]), Job.id.not_in(_running)
        )
        jobs = list(session.scalars(active))
        for job in jobs:
            job.status, job.error, job.finished_at = JobStatus.FAILED, "interrupted", now
        session.commit()
    return len(jobs)


# The pending and running jobs an app process said it runs, whichever it is.
_BEATING = select(Job).where(
    Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]), Job.heartbeat_at.is_not(None)
)


def runs_jobs() -> bool:
    return bool(_running)


def beat(db: Database) -> None:
    """Say on their rows that this process still runs its jobs."""
    mine = list(_running)
    if not mine:
        return
    with db.sessions() as session:
        session.execute(
            update(Job)
            .where(Job.id.in_(mine), Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]))
            .values(heartbeat_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        session.commit()


def end_lost(db: Database) -> int:
    """End the jobs whose app process stopped saying it runs them. How many."""
    with db.sessions() as session:
        if all(is_live(job) for job in session.scalars(_BEATING)):
            return 0
    with _start_lock, db.sessions() as session:
        _lock_jobs(session)
        # Locked: a last beat or the job's own end may come in just now, and then it stands.
        found = session.scalars(_BEATING.with_for_update()).all()
        now = datetime.now(UTC)
        lost = [job for job in found if not is_live(job, now)]
        for job in lost:
            _interrupt(session, job, now)
        session.commit()
    return len(lost)


def beating_jobs(db: Database, since: datetime) -> tuple[bool, bool]:
    """Whether an app process is running a job, and whether one is over since then that may have
    left files waiting: one cut off, or another instance's. Not one this process ended itself
    (starting another each time could go on for ever; what its worker left after its time budget
    waits for the sweep or the next upload), nor a queue
    worker that gave up (`queue_failed`): another would only do the same."""
    ended = Job.heartbeat_at.is_not(None), Job.finished_at >= since
    with db.sessions() as session:
        active = session.scalars(_BEATING.limit(1)).first() is not None
        found = session.execute(select(Job.id, Job.error).where(*ended)).all()
    over = any(
        error == "interrupted" or (job_id not in _claimed and error != QUEUE_FAILED)
        for job_id, error in found
    )
    return active, over


def last_refresh(session: Session, succeeded: bool = False) -> Job | None:
    """The latest refresh job (the latest that succeeded, if asked)."""
    query = select(Job).where(Job.kind == JobKind.MARKETDATA_REFRESH)
    if succeeded:
        query = query.where(Job.status == JobStatus.SUCCEEDED)
    return session.scalars(query.order_by(Job.id.desc()).limit(1)).first()


def start_refresh_if_due(
    db: Database, now: datetime | None = None, then: Callable[[], None] | None = None
) -> bool:
    """The refresh at app start: run one (here, in the calling thread) unless the last that
    succeeded is under a day old, one is running, or one was started in the last hour (a
    refresh that failed for a missing ticker would otherwise rerun at every start). `then`: as in
    `run_refresh`."""
    if db.read_only or not tasks_in_process():
        return False  # a scheduled job starts the daily refresh (`tik job scheduled-refresh`)
    now = now or datetime.now(UTC)
    with db.sessions() as session:
        done, latest = last_refresh(session, True), last_refresh(session)
        if done is not None and done.finished_at is not None and done.finished_at > now - DUE_AFTER:
            return False
        if latest is not None and latest.created_at > now - RETRY_AFTER:
            return False
        try:
            job, created = claim_job(session, JobKind.MARKETDATA_REFRESH)
        except ApiError:  # a rebuild is running: not now
            return False
        job_id = job.id
    if created:
        run_refresh(db, job_id, then=then)
    return created


@router.post(
    "/refresh",
    dependencies=[AdminOnly, NoRebuild],
    operation_id="refreshMarketData",
    status_code=202,
    responses={200: {"model": JobOut, "description": "a refresh is already pending or running"}},
)
def start_refresh(
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    db: Annotated[Database, Depends(database)],
    settings: SettingsDep,
    tasks: BackgroundTasks,
    response: Response,
) -> JobOut:
    """Start a refresh, or return the one already pending or running: one at a time."""
    from tik.api.import_queue import kick_if_work  # it imports this module

    current, created = claim_job(session, JobKind.MARKETDATA_REFRESH)
    if created:
        job_id = current.id
        then = partial(kick_if_work, None, db, settings)
        launch(tasks, db, job_id, lambda: run_refresh(db, job_id, retry_failed=True, then=then))
        session.refresh(current)
    else:
        response.status_code = 200
    return job_out(session, current, portfolio_security_ids(session, portfolio), portfolio.id)


def visible(job: Job, portfolio: Portfolio, user: User) -> bool:
    """A refresh covers everyone's securities (job_out filters its lines); a fetch is its
    portfolio's alone; a rebuild covers every portfolio, and only an admin sees it, also
    in the portfolio it was started from."""
    if job.kind is JobKind.REBUILD:
        return user.is_admin
    return (
        job.kind is JobKind.MARKETDATA_REFRESH
        or (job.result_json or {}).get("portfolio_id") == portfolio.id
    )


@router.get("/jobs/{job_id}", operation_id="getJob")
def get_job(job_id: Id, session: SessionDep, portfolio: PortfolioDep, user: UserDep) -> JobOut:
    job = session.get(Job, job_id)
    if job is None or not visible(job, portfolio, user):
        raise not_found("job", job_id)
    return job_out(session, job, portfolio_security_ids(session, portfolio), portfolio.id)


@router.get("/jobs", operation_id="listJobs")
def list_jobs(
    session: SessionDep, portfolio: PortfolioDep, user: UserDep, kind: JobKind | None = None
) -> list[JobOut]:
    """The latest jobs (of one kind, if asked), newest first."""
    query = select(Job).order_by(Job.id.desc())
    if kind is not None:
        query = query.where(Job.kind == kind)
    mine = portfolio_security_ids(session, portfolio)
    shown = (j for j in session.scalars(query.limit(200)) if visible(j, portfolio, user))
    return jobs_out(session, list(islice(shown, 20)), mine, portfolio.id)
