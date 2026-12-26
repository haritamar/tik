"""Fetch an account's history through its broker's API from the app: the job `tik fetch` runs. The
report is staged like an upload, then saved at once when it only adds rows to an account connected
before (`tik.ingest.fetch.save_if_ready`). Any other waits among the portfolio's staged imports
with its usual preview, and the user confirms it there; so does every report that an assistant asked
for (`tik.connector.fetching`)."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from typing import Annotated, Literal, NamedTuple

from fastapi import APIRouter, BackgroundTasks, Depends, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik import people, user_keys
from tik.access import lock_portfolio, still_manages
from tik.api.deps import (
    PortfolioDep,
    SessionDep,
    SettingsDep,
    UserDep,
    WritablePortfolioDep,
    WritableSessionDep,
    WritableUserDep,
    database,
)
from tik.api.errors import ApiError
from tik.api.guard import NoRebuild
from tik.api.import_queue import kick_if_work
from tik.api.launch import launch
from tik.api.previews import auto_steps, build_preview, store_preview_on
from tik.api.routes.marketdata import _running, claim_job, job_out
from tik.api.routes.securities import portfolio_security_ids
from tik.api.schemas import FetchSourceOut, JobOut
from tik.api.warming import warm
from tik.config import AuthConfig, Settings
from tik.db.enums import ErrorKind, ImportStatus, Institution, JobKind, JobStatus, Role
from tik.db.models import Account, Import, Job, Membership, Portfolio, User
from tik.db.session import Database
from tik.errorlog import classify_import_failure, record_error
from tik.importers.base import ParseError, ReportFile
from tik.importers.detect import UnrecognizedFormatError
from tik.importers.workbook import WorkbookError
from tik.ingest.added_rows import ASSISTANT, SENT
from tik.ingest.assign import drop_created_account
from tik.ingest.fetch import (
    KEY_NAMES,
    SOURCES,
    TOKEN_REASONS,
    FetchError,
    MissingKeysError,
    configured,
    fetch_report,
    fetchable,
    may_fetch_hosted,
    save_if_ready,
    was_fetched,
)
from tik.ingest.raw_store import unreadable_store
from tik.ingest.staging import (
    AlreadyImportedError,
    AlreadyWaitingError,
    ImportError_,
    ImportService,
)
from tik.storage import save_fetched

log = logging.getLogger(__name__)
router = APIRouter(tags=["imports"])

Source = Literal["kraken", "ibkr"]
KINDS = {"kraken": JobKind.FETCH_KRAKEN, "ibkr": JobKind.FETCH_IBKR}

BY_ASSISTANT = "by_assistant"  # in a job's result_json, with `ASSISTANT`: an assistant started it


class AskedBy(NamedTuple):
    """The assistant that asked for a fetch, by the name it gave itself."""

    assistant: str | None


def _stage(
    db: Database,
    settings: Settings,
    portfolio_id: int,
    name: str,
    data: bytes,
    source: str,
    user_id: int | None = None,
    asked_by: AskedBy | None = None,
) -> int | None:
    """Save the fetched report beside the CLI's and stage it like an upload; its import id,
    or None when it's already imported. One that an assistant asked for says so from the start, so
    that nothing ever saves it without a person."""
    save_fetched(settings, name, data, user_id)
    with db.sessions() as session:
        service = ImportService(session, settings, portfolio_id)
        for stale in service.discard_stale(datetime.now(UTC)):
            drop_created_account(session, session.get_one(Import, stale))
        file = ReportFile(name, data, datetime.now(UTC))
        try:
            imp = service.stage(file, source, user_id)
            if asked_by is not None:
                imp.summary_json = {
                    **(imp.summary_json or {}), SENT: True, ASSISTANT: asked_by.assistant,
                }  # fmt: skip
            auto_steps(service, imp, file)
            service.end_older_asked(imp)
            store_preview_on(imp, build_preview(service, imp), by=None)  # no admin's rights
            imp.ready_at = datetime.now(UTC)
            session.commit()
        except AlreadyImportedError:
            session.rollback()
            return None
        except AlreadyWaitingError as e:  # fetched before and not saved yet: that copy stays
            session.rollback()
            return e.import_id
        return imp.id


def _save(
    db: Database,
    settings: Settings,
    portfolio_id: int,
    import_id: int,
    user_id: int | None,
    keys_of: int | None,
) -> bool:
    """Save the staged report if it is ready (`save_if_ready`), for the user who started the fetch
    while they still manage the portfolio, and with no admin's rights: nobody has seen it.
    `keys_of`: hosted, whose keys fetched it. Whether it was saved; whatever stops it leaves the
    file staged and the fetch a success."""
    with db.sessions() as session:
        try:
            portfolio = session.get_one(Portfolio, portfolio_id)
            lock_portfolio(session, portfolio)
            session.expire_all()
            user = session.get(User, user_id) if user_id is not None else None
            if user is None or not still_manages(session, user, portfolio):
                session.rollback()
                return False
            service = ImportService(session, settings, portfolio_id)
            saved = save_if_ready(service, import_id, keys_of) is not None
            if saved:
                session.commit()
            else:
                session.rollback()
            return saved
        except ImportError_:  # it no longer fits, or changes more than it did: the user's to see
            session.rollback()
            return False
        except Exception as e:
            session.rollback()
            log.error("couldn't save a fetched report (%s)", type(e).__name__)  # may carry data
            imp = session.get(Import, import_id)
            record_error(
                session, kind=ErrorKind.IMPORT_COMMIT, stage="commit", exc=e,
                user_id=user_id, portfolio_id=portfolio_id,
                institution=imp.institution.value if imp and imp.institution else None,
                report_kind=imp.report_kind.value if imp and imp.report_kind else None,
            )  # fmt: skip
            return False


def run_fetch(db: Database, settings: Settings, job_id: int, source: str) -> None:
    """The job itself, after the response: its outcome (and the import) on the row."""
    saved = False
    try:
        with db.sessions() as session:
            job = session.get_one(Job, job_id)
            if job.status is not JobStatus.PENDING:
                return  # given up on as interrupted before it got to start
            job.status, job.started_at = JobStatus.RUNNING, datetime.now(UTC)
            result = dict(job.result_json or {})
            session.commit()
            lines: list[str] = []
            error: str | None = None
            fetched: ReportFile | None = None
            who, starter = result.get("portfolio_id"), result.get("user_id")
            portfolio_id = who if isinstance(who, int) else None
            user_id = starter if isinstance(starter, int) else None
            asked_by = AskedBy(result.get(ASSISTANT)) if result.get(BY_ASSISTANT) else None
            try:
                keys = None
                if result.get("stored_keys"):  # hosted: the starter's own keys, not `.env`
                    if user_id is not None:
                        keys = user_keys.load(session, settings, user_id, source)
                        session.commit()  # no transaction stays open during the broker call
                    if keys is None:
                        raise MissingKeysError(source, "add your keys in Settings", hosted=True)
                name, data = fetch_report(source, lines.append, keys=keys)
                fetched = ReportFile(name, data)
                keys_of = user_id if result.get("stored_keys") else None
                import_id = _stage(
                    db, settings, result["portfolio_id"], name, data, source, keys_of, asked_by
                )
                result["import_id"] = import_id
                if import_id is None:
                    lines.append("nothing new: this report is already imported")
                elif asked_by is not None:  # whatever the account's switch says
                    lines.append("it waits for approval: an assistant asked for it")
                elif _save(db, settings, result["portfolio_id"], import_id, user_id, keys_of):
                    saved = result["saved"] = True
                    lines.append("saved: it only adds to what was there")
            except user_keys.KeysError as e:  # the saved keys can't be read (never a key)
                error, result["code"] = str(e), "keys_unreadable"
            except MissingKeysError as e:
                error, result["code"], result["names"] = str(e), "keys_missing", list(e.names)
            except FetchError as e:
                error, result["code"] = str(e), e.reason
                if e.reason in TOKEN_REASONS.values() and not result.get("stored_keys"):
                    result["names"] = [KEY_NAMES[source][0]]  # local: the variable to replace
                record_error(
                    db, kind=ErrorKind.FETCH_FAILED, stage="fetch", exc=e, codes=e.codes,
                    portfolio_id=portfolio_id, user_id=user_id, institution=source,
                )  # fmt: skip
            except (UnrecognizedFormatError, WorkbookError, ParseError, ImportError_) as e:
                error, result["code"] = str(e), "stage_failed"
                found = classify_import_failure(e)
                if found is not None and fetched is not None:  # not an expected refusal
                    record_error(
                        db, kind=found[0], stage=found[1], exc=e,
                        portfolio_id=portfolio_id, user_id=user_id,
                        file=fetched, store=unreadable_store(settings), institution=source,
                    )  # fmt: skip
            except Exception as e:  # recorded on the job: nobody waits on this thread
                log.exception("fetch failed")
                record_error(
                    db, kind=ErrorKind.FETCH_FAILED, stage="fetch", exc=e,
                    portfolio_id=portfolio_id, user_id=user_id, institution=source,
                )  # fmt: skip
                error, result["code"] = "something went wrong", "internal_error"
            result["general"] = lines
            job = session.get_one(Job, job_id)
            job.status = JobStatus.FAILED if error else JobStatus.SUCCEEDED
            job.error, job.result_json = error, result
            job.finished_at = datetime.now(UTC)
            session.commit()
    except Exception:  # the job row couldn't be updated: it ends as interrupted (`is_live`)
        log.exception("couldn't record the fetch job's outcome")
    finally:
        _running.discard(job_id)
    if saved:  # it changed what the other staged files would do
        kick_if_work(None, db, settings)
    warm(db, settings=settings)  # the job row is final


def fetched_account(
    session: Session, portfolio_id: int, institution: Institution, user_id: int | None = None
) -> int | None:
    """The portfolio's first account of the institution that a fetched report was imported into
    (hosted, `user_id`: by this user's keys)."""
    for account in session.scalars(
        select(Account)
        .where(Account.portfolio_id == portfolio_id, Account.institution == institution)
        .order_by(Account.id)
    ):
        if fetchable(session, account.id, institution, user_id):
            return account.id
    return None


def fetch_in_thread(db: Database, settings: Settings, job_id: int, source: str) -> threading.Thread:
    """`run_fetch` for a caller with no response to run it after (a connector's tool)."""
    thread = threading.Thread(
        target=run_fetch, args=(db, settings, job_id, source), name="fetch", daemon=True
    )
    thread.start()
    return thread


def claim_fetch(
    session: Session, source: str, user: User, portfolio_id: int, asked_by: AskedBy | None = None
) -> tuple[Job, bool]:
    """The fetch job for this user and portfolio: the one already pending or running, or a new
    pending one (True). Hosted, one fetch per (source, user) at a time (the keys are the
    user's); locally one per source (one set of keys). `not_fetchable` when no account here
    has a fetched report committed and the keys can't start a first fetch; `fetch_busy` when
    the one running is for another portfolio. `asked_by`: the assistant that asks, if one does; what
    a new job brings then always waits for a person."""
    institution = Institution(source)
    hosted = user_keys.uses_stored_keys(user)
    # A first fetch ("Connect") needs keys no portfolio has fetched with; later ones, an account
    # fetched into (hosted: by this user's keys).
    if fetched_account(
        session, portfolio_id, institution, user.id if hosted else None
    ) is None and not connectable(session, source, user, portfolio_id):
        raise ApiError(
            409, "not_fetchable", f"no {source} account here has a report tik fetched imported"
        )
    current, created = claim_job(
        session,
        KINDS[source],
        {
            "portfolio_id": portfolio_id,
            "user_id": user.id,
            "stored_keys": hosted,
            **({BY_ASSISTANT: True, ASSISTANT: asked_by.assistant} if asked_by else {}),
        },
        owner=user.id if hosted else None,
    )
    if (current.result_json or {}).get("portfolio_id") != portfolio_id:
        raise ApiError(409, "fetch_busy", f"a {source} fetch is already running")
    return current, created


def scheduled_targets(session: Session, auth: AuthConfig) -> list[tuple[User, int, str]]:
    """Hosted weekly fetches: every (user, portfolio, source) where the user has saved keys for
    the source, manages the portfolio, and an account there already has a fetched report
    committed (where "Fetch now" is offered). A first connection is the
    user's own step, never scheduled. Nobody who may no longer sign in is among them; their saved
    keys stay, for when they may again."""
    targets: list[tuple[User, int, str]] = []
    for user in session.scalars(select(User).where(User.is_local.is_(False)).order_by(User.id)):
        if not people.is_allowed(session, auth, user.email):
            continue
        sources = [s for s in SOURCES if s in user_keys.stored(session, user.id)]
        if not sources:
            continue
        managed = session.scalars(
            select(Membership.portfolio_id)
            .where(Membership.user_id == user.id, Membership.role == Role.MANAGE)
            .order_by(Membership.portfolio_id)
        ).all()
        for portfolio_id in managed:
            for source in sources:
                if fetched_account(session, portfolio_id, Institution(source), user.id) is not None:
                    targets.append((user, portfolio_id, source))
    return targets


def connectable(
    session: Session, source: str, user: User | None = None, portfolio_id: int | None = None
) -> bool:
    """Whether a first fetch may start. Hosted (a signed-in user): the user has saved keys for
    the source and manages the portfolio; the keys are theirs, so no other portfolio's fetch
    matters. Locally: the machine has the source's keys and no portfolio has fetched with them
    yet. The keys belong to whoever fetched first, so nobody else's portfolio (across portfolios
    on purpose) is offered the same ledger."""
    if user is not None and user_keys.uses_stored_keys(user):
        return portfolio_id is not None and may_fetch_hosted(session, user, portfolio_id, source)
    if not configured(source):
        return False
    institution = Institution(source)
    rows = session.execute(
        select(Import.file_name, Import.summary_json, Import.status).where(
            Import.institution == institution,
            Import.status.in_((ImportStatus.COMMITTED, ImportStatus.STAGED)),
        )
    )
    # A staged fetch (not confirmed yet) holds the keys too, by its explicit flag only.
    return not any(
        was_fetched(name, summary, institution)
        if status is ImportStatus.COMMITTED
        else (summary or {}).get("fetched") == source
        for name, summary, status in rows
    )


@router.get("/imports/fetch/sources", operation_id="fetchSources")
def fetch_sources(
    session: SessionDep, portfolio: PortfolioDep, user: UserDep
) -> list[FetchSourceOut]:
    """Which sources this portfolio may connect for a first fetch, and its account fetched from
    each (never the keys, nor who else holds them). Hosted, both need the user's own keys and
    their managing the portfolio."""
    hosted = user_keys.uses_stored_keys(user)
    return [
        FetchSourceOut(
            source=source,
            connectable=connectable(session, source, user, portfolio.id),
            account_id=(
                None
                if hosted and not may_fetch_hosted(session, user, portfolio.id, source)
                else fetched_account(
                    session, portfolio.id, Institution(source), user.id if hosted else None
                )
            ),
        )
        for source in SOURCES
    ]


@router.post(
    "/imports/fetch/{source}",
    dependencies=[NoRebuild],
    operation_id="fetchReport",
    status_code=202,
    responses={200: {"model": JobOut, "description": "this fetch is already pending or running"}},
)
def start_fetch(
    source: Source,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    user: WritableUserDep,
    settings: SettingsDep,
    db: Annotated[Database, Depends(database)],
    tasks: BackgroundTasks,
    response: Response,
) -> JobOut:
    """Fetch the source's full report and stage it as an import (poll the job at `getJob`; its
    `import_id` is the import). When it only adds rows to an account connected before, whose
    `auto_save_fetches` is on, it is saved at once (`saved`); otherwise it waits to be confirmed.
    One fetch per source at a time (hosted: per user)."""
    current, created = claim_fetch(session, source, user, portfolio.id)
    if created:
        job_id = current.id
        launch(tasks, db, job_id, lambda: run_fetch(db, settings, job_id, source))
        session.refresh(current)
    else:
        response.status_code = 200
    return job_out(session, current, portfolio_security_ids(session, portfolio), portfolio.id)
