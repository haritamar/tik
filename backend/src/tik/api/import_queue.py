"""The import queue's worker (old#502): uploaded files are only stored and queued; this reads them.

An upload records an `imports` row (`queued`) and starts the worker (`kick`): an `import_queue`
job, one at a time (`tik.api.launch`: a thread in the API's process, which the app asks to stop
between files as it stops, or an execution of the hosted task job, `tik job run <id>`), plus a
sweep from the scheduler (`tik job scheduled-imports`) so nothing waits for ever. The worker loops
until nothing is left: it requeues the files a dead worker held, takes the oldest queued file and
stages it into its row (the same steps the upload used to take: stage, `auto_steps`, preview),
storing the preview on the row; when nothing is queued it recomputes one staged preview that is
due (an input changed, `tik.ingest.queue.mark_previews_due`). One bad file fails on its own row
and never stops the others.

Files the user approved together (`POST /imports/approve`, `tik.ingest.runs`): the worker saves
them one by one, each as `commit_import` with `batch` would, taking turns with the queued files
(one of each in turn, so a long run never holds up the uploads of other portfolios) and before it
recomputes any preview (a run's commits mark the other previews due, which are recomputed once,
after it).

With nothing else to do it looks up the address of a property that waits for it, one at a time
(`tik.marketdata.geocode`, #34): a worker of its own kind would be a job the previous release
can't read.

The page reads the rows (`GET /imports/pending`); nothing computes a preview on a read."""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from functools import partial

from fastapi import BackgroundTasks
from sqlalchemy import text as sql
from sqlalchemy.orm import Session

from tik.access import lock_portfolio, still_manages
from tik.api.errors import ApiError, FileErrorOut
from tik.api.launch import launch, mark_launch_failed
from tik.api.previews import (
    PREVIEW_BY,
    auto_steps,
    build_preview,
    failure_error,
    previewed,
    store_preview_on,
    unchecked_preview,
)
from tik.api.routes.marketdata import (
    ADVISORY_KEY,
    QUEUE_FAILED,
    _running,
    _start_lock,
    claim_job,
)
from tik.api.warming import warm
from tik.config import Settings, jobs_elsewhere, tasks_in_process
from tik.db.enums import ErrorKind, ImportStatus, JobKind, JobStatus
from tik.db.models import Import, ImportRun, Job, Portfolio, User
from tik.db.session import Database
from tik.errorlog import record_error
from tik.file_codes import FileCode
from tik.importers.base import ReportFile
from tik.ingest import added_rows, queue, runs
from tik.ingest.raw_store import raw_store
from tik.ingest.runs import not_ready
from tik.ingest.staging import (
    ImportError_,
    ImportService,
    Preview,
    PreviewChangedError,
    ReplacedError,
)
from tik.marketdata.geocode import check_next

log = logging.getLogger(__name__)

# Stop taking new work after this: the task job's timeout is 60 minutes and a running job is
# judged dead after 70 (`HOSTED_MAX_RUN`). The sweep or the next upload starts another worker.
TIME_BUDGET = timedelta(minutes=50)
IDLE_WAIT = 1.0  # seconds between looks, while the only work left is previews that must settle
MAX_ERRORS_IN_A_ROW = 3  # a worker that can't even record failures stops: something is wrong
COMMIT_ATTEMPTS = runs.COMMIT_ATTEMPTS  # in summary_json: how often a run has tried to save it
MAX_ATTEMPTS = 3  # a file a worker died reading this many times is failed, not tried again
PREVIEW_TRIES = 2  # a preview that fails this many times in a row is stored as `preview_failed`


def kick(tasks: BackgroundTasks | None, db: Database, settings: Settings) -> None:
    """Make sure a worker is running for the files just recorded: start one unless one is
    pending or running (it will find them: see `_finish`). Never fails the upload, whose files
    are safe on their rows: a rebuild running (409) or a launch that failed leaves them queued
    for the sweep. In this process the worker is always a thread the app can ask to stop between
    files (`stop_threads`), started after the response (`tasks`), or at once when `tasks` is None (a
    caller that is itself a background job: a rebuild that ended). Never the request's background
    task itself: the server waits for those before the app's shutdown runs, so a worker run as
    one would read the whole queue before a stop reached it (old#524)."""
    try:
        with db.sessions() as session:
            job, created = claim_job(session, JobKind.IMPORT_QUEUE)
            job_id = job.id
    except ApiError:  # a rebuild is running: the files wait
        return
    except Exception as e:  # type only: a message may carry data
        log.error("couldn't start the import queue (%s)", type(e).__name__)
        return
    if not created:
        return
    start = _start_thread if tasks is None else _start_after_response
    launch(tasks, db, job_id, partial(start, db, settings, job_id))


def kick_if_work(tasks: BackgroundTasks | None, db: Database, settings: Settings) -> None:
    """`kick`, when there is something for a worker to do: after a change that marks other files'
    previews due (a commit, a new account), which only a worker recomputes."""
    try:
        with db.sessions() as session:
            work = queue.has_work(session)
    except Exception as e:  # type only: the change itself is saved
        log.error("couldn't look at the import queue (%s)", type(e).__name__)
        return
    if work:
        kick(tasks, db, settings)


def run_queue(
    db: Database,
    settings: Settings,
    job_id: int,
    *,
    budget: timedelta = TIME_BUDGET,
    stop: threading.Event | None = None,
) -> None:
    """The job itself: its outcome on the row. Files are taken oldest first; the job ends when
    nothing is left (decided under the locks that `claim_job` takes, so a file queued at that
    moment is never left without a worker), after the time budget, or once `stop` is set (the
    local app stopping: checked between files, so no file is left half read)."""
    try:
        with db.sessions() as session:
            job = session.get_one(Job, job_id)
            if job.status is not JobStatus.PENDING:
                return  # given up on as interrupted before it got to start
            job.status, job.started_at = JobStatus.RUNNING, datetime.now(UTC)
            session.commit()
        # Locally nothing starts another worker after this one stops, so it never stops for time.
        # On a server another process would take it for dead (`HOSTED_MAX_RUN`).
        deadline = time.monotonic() + budget.total_seconds() if jobs_elsewhere() else float("inf")
        skipped: set[int] = set()  # previews that failed to compute in this run
        run_turn = [False]
        errors = 0
        while True:
            if time.monotonic() >= deadline or (stop is not None and stop.is_set()):
                _finish(db, job_id, idle=False)
                return
            try:
                worked = _step(db, settings, skipped, run_turn)
                errors = 0
            except Exception as e:  # type only: a message may carry data
                errors += 1
                log.error("import queue step failed (%s)", type(e).__name__)
                if errors >= MAX_ERRORS_IN_A_ROW:
                    _finish(db, job_id, idle=False, error=QUEUE_FAILED)
                    return
                continue
            if worked:
                continue
            if _finish(db, job_id, idle=True, skipped=skipped):
                return
            # Only previews that haven't settled are left.
            if stop is not None:
                stop.wait(IDLE_WAIT)
            else:
                time.sleep(IDLE_WAIT)
    except Exception:  # the job row couldn't be updated: it ends as interrupted (`is_live`)
        log.exception("couldn't record the import queue's outcome")
    finally:
        _running.discard(job_id)
        stopping = stop is not None and stop.is_set()
        if stop is not None:
            with _threads_lock:
                _stops.discard(stop)
        if not stopping:  # the job row is final; saved files moved the data version
            # (not while the app stops: it is about to close the database)
            warm(db, settings=settings)


def _step(
    db: Database, settings: Settings, skipped: set[int], run_turn: list[bool] | None = None
) -> bool:
    """One unit of work: put back what a dead worker held, then one file of a run of approved
    files or one queued file (they take turns while both wait, so a long run never holds up other
    portfolios' uploads), else one due preview, else one property's address. `run_turn`: whether
    the last step was a run's. Whether it did anything."""
    last_was_run = bool(run_turn and run_turn[0])
    with db.sessions() as session:
        queue.requeue_stale(session)
        run = runs.active_run(session)
        run_id = None if run is None else run.id
        taken = queue.claim_next(session) if run_id is None or last_was_run else None
    if taken is None and run_id is not None:
        if run_turn is not None:
            run_turn[:] = [True]
        commit_run_file(db, settings, run_id)
        return True
    if run_turn is not None:
        run_turn[:] = [False]
    if taken is not None:
        process(db, settings, taken)
        return True
    return refresh_due(db, settings, skipped) or check_next(db, settings)


def _finish(
    db: Database,
    job_id: int,
    *,
    idle: bool,
    error: str | None = None,
    skipped: frozenset[int] | set[int] = frozenset(),
) -> bool:
    """End the job, under the locks `claim_job` takes: an upload commits its row and then asks
    `claim_job` for a worker, so a worker that finishes only after looking again inside them
    either sees that row or is already finished when the upload asks (and gets a new job).
    `idle`: finish only if nothing is left to do. Whether it finished."""
    with _start_lock, db.sessions() as session:
        if session.get_bind().dialect.name == "postgresql":
            session.execute(sql("SELECT pg_advisory_xact_lock(:key)"), {"key": ADVISORY_KEY})
        if idle and queue.has_work(session, skip=skipped):
            session.rollback()
            return False
        job = session.get_one(Job, job_id)
        job.status = JobStatus.FAILED if error else JobStatus.SUCCEEDED
        job.error, job.finished_at = error, datetime.now(UTC)
        if error:
            job.result_json = {"code": error}
        session.commit()
        _running.discard(job_id)
    return True


def _take_run_file(db: Database, run_id: int) -> tuple[int, int] | None:
    """Count one attempt on the run's next file, committed before anything is tried (a queued
    file is counted only when it is put back from a dead worker): a file that kills its worker
    each time is given up on after `MAX_ATTEMPTS`, not retried for ever. Its id and attempt,
    or None if none is left."""
    with db.sessions() as session:
        run = session.get(ImportRun, run_id)
        imp = None if run is None or run.finished_at is not None else runs.next_file(session, run)
        if imp is None:
            return None
        summary = dict(imp.summary_json or {})
        attempts = int(summary.get(COMMIT_ATTEMPTS, 0)) + 1
        imp.summary_json = {**summary, COMMIT_ATTEMPTS: attempts}
        session.commit()
        return imp.id, attempts


def commit_run_file(db: Database, settings: Settings, run_id: int) -> None:
    """Handle the next file of a run: save it exactly as `commit_import` with `batch` does (one
    commit at a time in the portfolio, the live preview, nothing saved that stopped being ready
    or isn't what the user saw), with the approving user's own rights. A file that isn't saved
    is left staged and listed in the run with the reason; its live preview is kept on it. When
    none is left, the run is finished. The file's save and the run's count are one transaction:
    a worker that dies leaves it saved and counted, or neither."""
    taken = _take_run_file(db, run_id)
    with db.sessions() as session:
        run = session.get(ImportRun, run_id)
        if run is None or run.finished_at is not None:
            return
        portfolio = session.get_one(Portfolio, run.portfolio_id)
        lock_portfolio(session, portfolio)
        session.expire_all()  # what was read before the lock may have changed since
        run = session.get_one(ImportRun, run_id)
        imp = None if run.finished_at is not None else runs.next_file(session, run)
        if imp is None:
            if run.finished_at is None:
                runs.finish(session, run)
            session.commit()
            return
        if taken is None or taken[0] != imp.id:  # changed since it was counted: look again
            session.rollback()
            return
        attempts = taken[1]
        user = session.get(User, run.user_id) if run.user_id is not None else None
        if user is None or not still_manages(session, user, portfolio):
            runs.stop(session, run, runs.NOT_ALLOWED)  # not theirs to save any more
            session.commit()
            return
        if imp.status is not ImportStatus.STAGED:  # discarded meanwhile
            runs.left_file(run, imp, runs.NOT_STAGED)
            session.commit()
            return
        admin = acts_as_admin(session, settings, run.user_id, portfolio)
        service = ImportService(session, settings, portfolio.id, admin=admin)
        seen = imp.commit_seen or ""
        if attempts > MAX_ATTEMPTS:
            # Workers died saving it again and again (it is what kills them): give it up.
            _give_up(session, service, run.id, imp, user, WorkerDied("the worker died saving it"))
            return
        try:
            preview = previewed(service, imp)
            left = _unready(imp, preview, seen)
            if left is not None:
                _leave(session, service, run.id, imp.id, preview, left)
                return
            # The first file saved takes the backup that covers the run (30 are kept); a file
            # tried again after a worker died on it doesn't take another.
            service.commit(imp.id, backup=run.saved == 0 and attempts == 1, seen=seen)
        except PreviewChangedError:
            session.rollback()
            _leave(session, service, run.id, imp.id, None, "preview_changed")
            return
        except ReplacedError:
            session.rollback()  # it stays staged, for the portfolio to discard
            _leave(session, service, run.id, imp.id, None, "replaced_since_staged", keep=False)
            return
        except ImportError_:
            session.rollback()  # nothing of it is written; it stays staged
            _leave(session, service, run.id, imp.id, None, "import_blocked", keep=False)
            return
        except Exception as e:
            session.rollback()
            _give_up(session, service, run.id, imp, user, e)
            return
        runs.saved_file(session.get_one(ImportRun, run_id), session.get_one(Import, imp.id))
        session.commit()


def _give_up(
    session: Session,
    service: ImportService,
    run_id: int,
    imp: Import,
    user: User,
    exc: Exception,
) -> None:
    """The file is left staged as `commit_failed`, with the error in the log."""
    session.rollback()
    import_id = imp.id
    imp = session.get_one(Import, import_id)
    try:
        record_error(
            session,
            kind=ErrorKind.IMPORT_COMMIT,
            stage="commit",
            exc=exc,
            user_id=user.id,
            portfolio_id=imp.portfolio_id,
            institution=imp.institution.value if imp.institution else None,
            report_kind=imp.report_kind.value if imp.report_kind else None,
        )
    except Exception as e:  # the file is still left: type only
        session.rollback()
        log.error("couldn't log a failed save (%s)", type(e).__name__)
    session.rollback()
    _leave(session, service, run_id, import_id, None, runs.COMMIT_FAILED, keep=False)


def _unready(imp: Import, preview: Preview, seen: str) -> str | None:
    """Why the file is not saved with the others, as the route's checks say (code), or None."""
    if preview.blockers:
        return "import_blocked"
    if preview.diff is not None and preview.diff.warning:
        return "confirm_removals"  # approving together never confirms removals
    if (left := not_ready(imp, preview)) is not None:
        return left[0]
    if not preview.still_as_seen(seen):
        return "preview_changed"
    return None


def _leave(
    session: Session,
    service: ImportService,
    run_id: int,
    import_id: int,
    preview: Preview | None,
    code: str,
    *,
    keep: bool = True,
) -> None:
    """The file stays staged and is listed in the run with `code`. `keep`: its live preview is
    stored on it first (the page reads the stored one, which was out of date); if that fails
    the refusal is still recorded, and the preview recomputed later."""
    imp = session.get_one(Import, import_id)
    if keep:
        try:
            run = session.get_one(ImportRun, run_id)
            store_preview_on(imp, build_preview(service, imp, preview), by=run.user_id)
            runs.left_file(run, imp, code)
            session.commit()
            return
        except Exception as e:  # type only: the refusal stands
            session.rollback()
            log.error("couldn't keep the preview a refused file saw (%s)", type(e).__name__)
            imp = session.get_one(Import, import_id)
    runs.left_file(session.get_one(ImportRun, run_id), imp, code)
    session.commit()


def acts_as_admin(
    session: Session, settings: Settings, user_id: int | None, portfolio: Portfolio
) -> bool:
    """Whether work done for this user (the file's uploader, the user who approved a run) has an
    admin's rights, as a request of theirs would now (the local user always is; hosted, the
    operator's admin emails): never more than they could do themselves, so no one's file changes
    what is shared for everyone on someone else's say. Only while they still manage the
    portfolio (old#513): a member removed since has no rights in it. No user (one since gone, a
    file not uploaded) is no admin."""
    user = session.get(User, user_id) if user_id is not None else None
    if user is None or not still_manages(session, user, portfolio):
        return False
    return user.is_local or settings.auth.is_admin(user.email)


def preview_admin(session: Session, settings: Settings, imp: Import, portfolio: Portfolio) -> bool:
    """The rights the worker recomputes a staged file's preview with: those of the user whose
    rights computed the stored one (`PREVIEW_BY`: who last settled a step of it, refused a commit
    of it or uploaded it; none for a fetched file), so a recompute shows the warnings they saw,
    not those of whoever else touched it; and only while they still manage the portfolio. A row
    an older release stored has no `PREVIEW_BY`: its uploader's."""
    summary = imp.summary_json or {}
    user_id = summary.get(PREVIEW_BY, imp.uploaded_by)
    return acts_as_admin(session, settings, user_id, portfolio)


UPLOADER_LEFT = FileCode.UPLOADER_LEFT  # the file's uploader no longer manages its portfolio


def process(db: Database, settings: Settings, import_id: int) -> None:
    """Read one claimed file: stage it into its row, take the steps tik can take alone, store
    its preview, and leave it staged; or leave it failed, with the reason the upload used to
    answer. Its own transaction, holding its portfolio (staging may create an account)."""
    with db.sessions() as session:
        imp = session.get(Import, import_id)
        if imp is None or imp.status is not ImportStatus.PROCESSING:
            return
        if (imp.summary_json or {}).get(queue.ATTEMPTS, 0) >= MAX_ATTEMPTS:
            # Workers died reading it again and again (it is what kills them): stop requeueing it.
            session.rollback()
            _fail(session, settings, import_id, None, WorkerDied("the worker died reading it"))
            return
        portfolio = session.get_one(Portfolio, imp.portfolio_id)
        file: ReportFile | None = None
        try:
            lock_portfolio(session, portfolio)
            session.refresh(imp)
            if imp.status is not ImportStatus.PROCESSING:
                session.rollback()
                return
            uploader = session.get(User, imp.uploaded_by) if imp.uploaded_by is not None else None
            if uploader is None or not still_manages(session, uploader, portfolio):
                # Removed (or demoted) since the upload: the file is not theirs to read into the
                # portfolio any more, and staging it could create an account there (old#513).
                session.rollback()
                _fail(session, settings, import_id, None, None, error=_uploader_left(imp))
                return
            # The uploader's own rights, never more: whoever uploaded decides what it may change.
            # What their assistant sent never has an admin's: a connection isn't one.
            by = None if added_rows.is_sent(imp) else uploader.id
            admin = acts_as_admin(session, settings, by, portfolio)
            service = ImportService(session, settings, portfolio.id, admin=admin)
            file = ReportFile(imp.file_name, service.raw.get(imp.raw_path), imp.file_modified)
            service.stage(file, into=imp)
            auto_steps(service, imp, file)
            store_preview_on(imp, build_preview(service, imp), by=by)
            imp.ready_at, imp.processing_since = datetime.now(UTC), None
            session.commit()
        except Exception as e:  # one bad file must not stop the others
            session.rollback()
            _fail(session, settings, import_id, file, e)


def _uploader_left(imp: Import) -> FileErrorOut:
    return FileErrorOut(
        code=UPLOADER_LEFT,
        message=f"{imp.file_name}: whoever added it no longer manages this portfolio",
    )


class WorkerDied(Exception):
    """A file that took its worker down each of its attempts."""


def _fail(
    session: Session,
    settings: Settings,
    import_id: int,
    file: ReportFile | None,
    exc: Exception | None,
    *,
    error: FileErrorOut | None = None,
) -> None:
    """Leave a file failed with its reason, `error` or the one `exc` becomes (in a fresh
    transaction: what it was staging is rolled back), and let go of its raw copy if nothing else
    needs it."""
    imp = session.get_one(Import, import_id)
    name, user_id, portfolio_id = imp.file_name, imp.uploaded_by, imp.portfolio_id
    if error is None:
        assert exc is not None
        error = failure_error(session, settings, user_id, portfolio_id, name, file, exc)
    session.rollback()  # whatever the error log's work left open
    imp = session.get_one(Import, import_id)
    imp.status, imp.processing_since, imp.ready_at = ImportStatus.FAILED, None, datetime.now(UTC)
    imp.error_json = error.model_dump(mode="json")
    session.commit()
    queue.release_raw(
        session,
        raw_store(settings),
        imp,
        file.data if file is not None else None,
        errors_keep=not settings.raw_bucket,
    )
    session.commit()


def refresh_due(db: Database, settings: Settings, skipped: set[int] | None = None) -> bool:
    """Recompute one staged preview that is due, once nothing is queued: stored only if nothing
    marked it due again meanwhile (the compare-and-set on `preview_due`), so a change made
    while this was computing keeps it due. A failure is tried again once, in a fresh
    transaction (a dropped connection, a busy database), before the file is stored as
    `preview_failed`. Whether there was one."""
    with db.sessions() as session:
        found = queue.next_due(session, skip=skipped or ())
    if found is None:
        return False
    import_id, due = found
    for _ in range(PREVIEW_TRIES):
        try:
            _recompute(db, settings, import_id, due)
            return True
        except Exception as e:  # type only: a message may carry data
            log.error("couldn't recompute a preview (%s)", type(e).__name__)
    if skipped is not None:
        skipped.add(import_id)
    # Not due again until something marks it, or every sweep would start a worker for it.
    try:
        with db.sessions() as session:
            imp = session.get_one(Import, import_id)
            queue.store_preview(
                session, import_id, unchecked_preview(imp).model_dump(mode="json"), due
            )
            session.commit()
    except Exception as e:
        log.error("couldn't keep that a preview failed (%s)", type(e).__name__)
    return True


def _recompute(db: Database, settings: Settings, import_id: int, due: datetime | None) -> None:
    """Compute a file's preview and store it (if nothing marked it due meanwhile)."""
    with db.sessions() as session:
        imp = session.get_one(Import, import_id)
        portfolio = session.get_one(Portfolio, imp.portfolio_id)
        admin = preview_admin(session, settings, imp, portfolio)
        service = ImportService(session, settings, imp.portfolio_id, admin=admin)
        computed = build_preview(service, imp).model_dump(mode="json")
        session.rollback()  # the preview wrote nothing worth keeping
        queue.store_preview(session, import_id, computed, due)
        session.commit()


# The local worker threads (started at a local start, after a rebuild, after a request that
# queued work), and their stop events, which `stop_threads` sets as the app stops. Under the
# lock: a thread may start while the app stops and looks at them.
_threads: list[threading.Thread] = []
_stops: set[threading.Event] = set()
_threads_lock = threading.Lock()


def _new_stop() -> threading.Event:
    stop = threading.Event()
    with _threads_lock:
        _stops.add(stop)
    return stop


def running_threads() -> list[threading.Thread]:
    """The local worker threads still running: the app waits for them as it stops, before it
    closes the database they use."""
    with _threads_lock:
        _threads[:] = [t for t in _threads if t.is_alive()]
        return list(_threads)


def stop_threads() -> list[threading.Thread]:
    """Ask the local worker threads to stop after the file in hand (the app is stopping): a
    worker that stops this way holds no file, so the next start doesn't count one against it.
    The threads, for the caller to wait for."""
    with _threads_lock:
        for stop in _stops:
            stop.set()
    return running_threads()


def _start_thread(db: Database, settings: Settings, job_id: int) -> threading.Thread:
    stop = _new_stop()
    thread = threading.Thread(
        target=partial(run_queue, db, settings, job_id, stop=stop),
        name="import-queue",
        daemon=True,
    )
    with _threads_lock:
        _threads.append(thread)
    thread.start()
    return thread


def _start_after_response(db: Database, settings: Settings, job_id: int) -> None:
    """A request's background task: only starts the worker's thread, so it ends at once and the
    server never waits for the queue before the app's shutdown (which stops the thread).
    The response is sent, so a thread that can't start is this function's to put on the row."""
    try:
        _start_thread(db, settings, job_id)
    except Exception as e:  # type only
        log.error("couldn't start the import queue's thread (%s)", type(e).__name__)
        mark_launch_failed(db, job_id)


def resume_local(db: Database, settings: Settings) -> threading.Thread | None:
    """At the start of an app that reads the files itself: the files a worker of an earlier process
    held go back to the queue, and a worker (a thread) starts if there is anything to do. Locally
    none survives, so all of them; on a server another process may hold some (the sweep's), so
    only those held too long (and those of a worker known to be lost, `tik.api.heartbeat`, which
    also starts a worker once another instance's is over). None when there is nothing to do (or
    the database is read-only)."""
    if db.read_only or not tasks_in_process():
        return None
    with db.sessions() as session:
        queue.requeue_stale(session, everything=not jobs_elsewhere())
        if not queue.has_work(session):
            return None
        try:
            job, created = claim_job(session, JobKind.IMPORT_QUEUE)
        except ApiError:  # a rebuild is running
            return None
        job_id = job.id
    if not created:
        return None
    return _start_thread(db, settings, job_id)
