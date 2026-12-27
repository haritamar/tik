"""What only an admin does (the local user is one; hosted, the operator's admin emails).

Rebuild everything from the stored files, as a background job like the refresh. While it runs,
writes that would race it answer 409 `rebuild_running` (`tik.api.guard`).

Answer the questions about securities, of every portfolio: securities are shared, so only an admin
can say the currency of one no report states it for, or whether to change what others hold too as
a report says (`tik.ingest.claims`)."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Response
from sqlalchemy import text, update
from sqlalchemy.orm import Session

from tik import suggestions
from tik.access import securities_without_currency
from tik.api.deps import (
    AdminOnly,
    NotInDemo,
    SessionDep,
    SettingsDep,
    WritablePortfolioDep,
    WritableSessionDep,
    WritableUserDep,
    database,
)
from tik.api.errors import ApiError, not_found
from tik.api.guard import NoRebuild
from tik.api.import_queue import kick_if_work
from tik.api.launch import launch
from tik.api.routes.marketdata import _progress, _running, claim_job, job_out
from tik.api.routes.securities import (
    currency_code,
    fact_out,
    links_out,
    names_out,
    portfolio_security_ids,
)
from tik.api.schemas import (
    CurrencyAnswerIn,
    CurrencyQuestionOut,
    FactOut,
    Id,
    JobOut,
    MergeOut,
    NearPriceOut,
    SecurityAnswerIn,
    SecurityQuestionOut,
    SuggestionAnswerIn,
    SuggestionQuestionOut,
)
from tik.api.warming import warm
from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import (
    ClaimField,
    ClaimStatus,
    CurrencySource,
    ErrorKind,
    JobKind,
    JobStatus,
    SecurityKind,
    SuggestionField,
    SuggestionStatus,
)
from tik.db.models import Job, Security, SecurityClaim
from tik.db.session import Database
from tik.errorlog import record_error
from tik.ingest import claims
from tik.ingest.merge_securities import MergeConflictError
from tik.ingest.rebuild import RebuildFailed, RebuildRefused, rebuild
from tik.shared_facts import Fact, Today, read
from tik.suggestions import Asked

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", tags=["admin"])


def _failed(db: Database, result: dict[str, object], exc: Exception) -> None:
    portfolio_id, user_id = result.get("portfolio_id"), result.get("user_id")
    record_error(
        db, kind=ErrorKind.REBUILD_FAILED, stage="rebuild", exc=exc,
        portfolio_id=portfolio_id if isinstance(portfolio_id, int) else None,
        user_id=user_id if isinstance(user_id, int) else None,
    )  # fmt: skip


PROGRESS_EVERY = 3.0  # seconds between two writes of a rebuild's progress
PROGRESS_RETRY = 60.0  # after one failed: the rebuild doesn't wait for a database that is slow


class ProgressRecorder:
    """Keeps how far a rebuild is where the job's readers find it, while the rebuild's own
    transaction is open: on the job's row, through another connection, at most every few seconds
    (and once more when the files are all read). On SQLite the rebuild holds the write lock, so it
    stays in this process's memory. A failure is only logged: never the rebuild's."""

    def __init__(self, db: Database, job_id: int, result: dict[str, Any]) -> None:
        self.db, self.job_id = db, job_id
        self.result = result  # what the row says besides
        self._next = 0.0
        self._finishing = False  # said that the files are all read

    def __call__(self, done: int, total: int) -> None:
        finishing = done >= total
        if self._finishing or (not finishing and time.monotonic() < self._next):
            return
        self._finishing = finishing
        wait = PROGRESS_EVERY
        try:
            self._save({"done": done, "total": total})
        except Exception as e:  # type only
            log.warning("couldn't record a rebuild's progress (%s)", type(e).__name__)
            wait = PROGRESS_RETRY
        self._next = time.monotonic() + wait

    def _save(self, progress: dict[str, int]) -> None:
        if self.db.engine.dialect.name == "sqlite":
            _progress[self.job_id] = progress
            return
        with self.db.sessions() as session:
            session.execute(text("SET LOCAL lock_timeout = '2s'"))
            session.execute(
                update(Job)
                .where(Job.id == self.job_id, Job.status == JobStatus.RUNNING)
                .values(result_json={**self.result, "progress": progress})
                .execution_options(synchronize_session=False)
            )
            session.commit()


def run_rebuild(db: Database, settings: Settings, job_id: int) -> None:
    """The job itself, after the response: its own session, its outcome on the job row."""
    try:
        with db.sessions() as session:
            job = session.get_one(Job, job_id)
            if job.status is not JobStatus.PENDING:
                return  # given up on as interrupted before it got to start
            job.status, job.started_at = JobStatus.RUNNING, datetime.now(UTC)
            result = dict(job.result_json or {})
            session.commit()
            error: str | None = None
            try:
                asking = result.get("portfolio_id")
                found = rebuild(
                    session,
                    settings,
                    ignore_job_id=job_id,
                    portfolio_id=asking if isinstance(asking, int) else None,
                    progress=ProgressRecorder(db, job_id, dict(result)),
                )
                result["rebuild"] = {
                    "imports_replayed": found.imports_replayed,
                    "answers_reapplied": found.answers_reapplied,
                    "answers_dropped": found.answers_dropped,
                    "maya_files": found.maya_files,
                    "held_kept": found.held_kept,
                    "securities_merged": found.securities_merged,
                    "corrections_left_out": found.corrections_left_out,
                }
            except RebuildRefused as e:  # nothing was written
                error, result["code"] = str(e), "rebuild_refused"
                result["problems"] = e.coded
            except RebuildFailed as e:  # rolled back
                # The rebuild replays every portfolio's files: its message (kept in the error
                # log) may name another portfolio's file or rows, so the job says the type only.
                cause = e.__cause__
                error = type(cause).__name__ if cause is not None else "the rebuild failed"
                result["code"] = "rebuild_failed"
                _failed(db, result, e)
            except Exception as e:  # recorded on the job: nobody waits on this thread
                session.rollback()
                log.exception("rebuild failed")
                _failed(db, result, e)
                error, result["code"] = "something went wrong", "rebuild_failed"
            job = session.get_one(Job, job_id)
            job.status = JobStatus.FAILED if error else JobStatus.SUCCEEDED
            job.error, job.result_json = error, result  # without the progress
            job.finished_at = datetime.now(UTC)
            session.commit()
    except Exception:  # the job row couldn't be updated: it ends as interrupted (`is_live`)
        log.exception("couldn't record the rebuild job's outcome")
    finally:
        _running.discard(job_id)
        _progress.pop(job_id, None)
    # A rebuild refuses the queue's worker and marks every preview due: start one again, before
    # the warm (which takes a while with the drill-downs, old#559), so the previews don't wait.
    kick_if_work(None, db, settings)
    # The job row is final; a rebuild rewrites rows and moves the data version.
    warm(db, settings=settings)


@router.post("/rebuild", dependencies=[AdminOnly], operation_id="startRebuild", status_code=202)
def start_rebuild(
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    user: WritableUserDep,
    settings: SettingsDep,
    db: Annotated[Database, Depends(database)],
    tasks: BackgroundTasks,
) -> JobOut:
    """Rebuild from the stored files (poll the job at `getJob`). Refused while a refresh, a
    fetch or another rebuild is running."""
    current, created = claim_job(
        session, JobKind.REBUILD, {"portfolio_id": portfolio.id, "user_id": user.id}
    )
    if not created:
        raise ApiError(409, "job_running", "a rebuild is already running")
    job_id = current.id
    launch(tasks, db, job_id, lambda: run_rebuild(db, settings, job_id))
    session.refresh(current)
    return job_out(session, current, portfolio_security_ids(session, portfolio), portfolio.id)


def currency_questions(session: Session) -> list[Security]:
    """The securities an admin is asked the currency of."""
    # One whose currency a report states, or someone suggests, is asked about as that
    # (`listSecurityQuestions`, `listSuggestionQuestions`).
    stated = {c.security_id for c in claims.open_claims(session) if c.field is ClaimField.CURRENCY}
    stated |= {
        a.security.id
        for a in suggestions.open_suggestions(session)
        if a.field is SuggestionField.CURRENCY
    }
    return [s for s in securities_without_currency(session) if s.id not in stated]


@router.get("/currency-questions", dependencies=[AdminOnly], operation_id="listCurrencyQuestions")
def list_currency_questions(session: SessionDep) -> list[CurrencyQuestionOut]:
    """Securities whose currency is unknown, in any portfolio: by name, without saying whose."""
    return [
        CurrencyQuestionOut(security_id=s.id, name=s.name, display_names=names_out(s))
        for s in currency_questions(session)
    ]


@router.post(
    "/currency-questions/{security_id}",
    dependencies=[AdminOnly, NotInDemo, NoRebuild],
    operation_id="answerCurrencyQuestion",
    status_code=204,
)
def answer_currency_question(
    security_id: Id, body: CurrencyAnswerIn, session: WritableSessionDep
) -> Response:
    """Set the currency of a security that has none, whoever holds it, or correct a pick made by
    hand (`replaces`). A currency that became another one meanwhile (a report, another admin) is
    kept and answers `currency_answered`."""
    currency = currency_code(body.currency)
    security = session.get(Security, security_id)
    if security is None or security.kind is SecurityKind.CASH:
        raise not_found("security", security_id)
    expected = (
        Security.currency.is_(None)
        if body.replaces is None
        else (Security.currency == body.replaces)
        & (Security.currency_source == CurrencySource.MANUAL)
    )
    # One statement, so a currency an import states at the same moment is never overwritten.
    changed = session.scalar(
        update(Security)
        .where(Security.id == security_id, expected)
        .values(currency=currency, currency_source=CurrencySource.MANUAL)
        .returning(Security.id)
        .execution_options(synchronize_session=False)
    )
    session.commit()
    if changed is None:
        session.refresh(security)
        if security.currency != currency:
            raise ApiError(409, "currency_answered", "the security's currency is already set")
    return Response(status_code=204)


def _question(
    session: Session, claim: SecurityClaim, beside: Asked | None = None
) -> SecurityQuestionOut:
    security = session.get_one(Security, claim.security_id)
    other = None
    if claim.status is ClaimStatus.PENDING:
        other = claims.merges_with(session, security, claim)
    also = claims.settles_kind(session, claim) or next(
        iter(claims.settled_with(session, claim)), None
    )
    merge = None
    if other is not None:
        moved = claims.moves(session, other)
        merge = MergeOut(security_id=other.id, name=other.name,
                         display_names=names_out(other),
                         tase_number=other.tase_number,
                         symbol=other.symbol, transactions=moved.transactions,
                         holdings=moved.holdings, prices=moved.prices,
                         kind=other.kind,
                         merges_as=claims.merged_kind(security, other))  # fmt: skip
    return SecurityQuestionOut(
        id=claim.id, security_id=security.id, name=security.name,
        display_names=names_out(security),
        tase_number=security.tase_number, isin=security.isin, symbol=security.symbol,
        field=claim.field, stored=claims.stored_value(security, claim.field),
        reported=claim.value, merge=merge, status=claim.status, previous=claim.replaced_value,
        settles_kind=SecurityKind(also.value) if also else None,
        links=[] if beside is None else links_out(k.url for k in beside.links),
    )  # fmt: skip


@router.get("/security-questions", dependencies=[AdminOnly], operation_id="listSecurityQuestions")
def list_security_questions(session: SessionDep) -> list[SecurityQuestionOut]:
    """What reports of any portfolio say about securities that isn't what tik has and that an admin
    decides (others hold them too, or nothing states the stored currency any more): the open
    questions, then the answers that can be changed back, the newest first."""
    waiting = claims.open_claims(session)
    beside = suggestions.beside_claims(session, waiting)
    found = [*waiting, *claims.answered(session)]
    return [_question(session, c, beside.get(c.id)) for c in found]


@router.post(
    "/security-questions/{claim_id}",
    dependencies=[AdminOnly, NotInDemo, NoRebuild],
    operation_id="answerSecurityQuestion",
    status_code=204,
)
def answer_security_question(
    claim_id: Id, body: SecurityAnswerIn, session: WritableSessionDep, settings: SettingsDep
) -> Response:
    """Accept what the report says, which changes the security (or merges the two) for everyone, or
    keep what tik has, and a report that says the same doesn't ask again. A question that closed
    meanwhile answers `question_closed`, one that isn't what was shown `question_changed`, and two
    securities one account holds on the same day `merge_conflict`: nothing is written. The same
    value that someone suggested gets the same answer."""
    if body.answer == "accept":
        backup_database(session, settings, "answer")
    claim = session.get(SecurityClaim, claim_id)
    beside = None
    if claim is not None and claim.field in suggestions.BOTH:
        claims.lock_securities(session, claim.security_id)
        beside = suggestions.beside_claims(session, [claim]).get(claim_id)
    if {k.url for k in beside.links} != set(body.links) if beside else body.links:
        raise ApiError(409, "question_changed", "the question changed: look again")
    try:
        if body.answer == "accept":
            claims.accept(
                session, claim_id, body.stored, body.merges_with,
                kind=body.settles_kind, merges_as=body.merges_as,
            )  # fmt: skip
        else:
            claims.keep(session, claim_id, body.stored, body.merges_with)
    except claims.ClaimClosedError:
        raise ApiError(409, "question_closed", "this isn't asked any more") from None
    except claims.ClaimChangedError:
        raise ApiError(409, "question_changed", "the question changed: look again") from None
    except MergeConflictError:
        raise ApiError(
            409, "merge_conflict", "an account holds both securities on the same day"
        ) from None
    if beside is not None:
        suggestions.settle_with_claim(
            session, beside.id, session.get_one(SecurityClaim, claim_id),
            body.answer == "accept", datetime.now(UTC),
        )  # fmt: skip
    session.commit()
    return Response(status_code=204)


@router.delete(
    "/security-questions/{claim_id}/answer",
    dependencies=[AdminOnly, NotInDemo, NoRebuild],
    operation_id="undoSecurityAnswer",
    status_code=204,
)
def undo_security_answer(
    claim_id: Id, session: WritableSessionDep, settings: SettingsDep
) -> Response:
    """Change an answer back: the security gets what it had, and the question returns while a
    report still says it. A merge, or a fact that changed again since, answers `cannot_undo`."""
    backup_database(session, settings, "answer")
    try:
        claims.undo(session, claim_id)
    except claims.ClaimClosedError:
        raise ApiError(409, "question_closed", "this isn't asked any more") from None
    except claims.CannotUndoError:
        raise ApiError(409, "cannot_undo", "this answer can't be changed back") from None
    suggestions.unsettle_with_claim(session, session.get_one(SecurityClaim, claim_id))
    session.commit()
    return Response(status_code=204)


def _suggestion(
    security: Security, field: SuggestionField, suggested: Fact, **rest: Any
) -> SuggestionQuestionOut:
    return SuggestionQuestionOut(
        security_id=security.id, name=security.name, display_names=names_out(security),
        tase_number=security.tase_number, isin=security.isin, symbol=security.symbol,
        field=field, suggested=fact_out(suggested), **rest,
    )  # fmt: skip


@router.get("/suggestions", dependencies=[AdminOnly], operation_id="listSuggestionQuestions")
def list_suggestion_questions(session: SessionDep) -> list[SuggestionQuestionOut]:
    """What people suggest for securities that every portfolio shares: the open ones, then the
    answers that can be changed back, the newest first. One that a report says too is asked there
    (`listSecurityQuestions`)."""
    waiting = [
        _suggestion(
            a.security, a.field, a.fact, id=a.id, seen=a.token, stored=a.now and fact_out(a.now),
            links=links_out(k.url for k in a.links),
            far_from=a.far and NearPriceOut.model_validate(a.far),
            status=SuggestionStatus.WAITING, previous=None,
        )
        for a in suggestions.open_suggestions(session)
    ]  # fmt: skip
    today, done = Today(session), []
    for s in suggestions.answered(session):
        security, fact = session.get_one(Security, s.security_id), read(s.field, s.value)
        was = s.replaced and s.replaced["was"]
        now = today.fact(security, s.field, fact.day)
        done.append(_suggestion(
            security, s.field, fact, id=s.id, seen="", links=[], far_from=None, status=s.status,
            stored=now and fact_out(now),
            previous=FactOut.model_validate(was) if was else None,
        ))  # fmt: skip
    return [*waiting, *done]


@router.post(
    "/suggestions/{suggestion_id}",
    dependencies=[AdminOnly, NotInDemo, NoRebuild],
    operation_id="answerSuggestion",
    status_code=204,
)
def answer_suggestion(
    suggestion_id: Id, body: SuggestionAnswerIn, session: WritableSessionDep, settings: SettingsDep
) -> Response:
    """Accept the value, which enters it by hand for everyone who holds the security, or decline
    it, and it isn't asked again without another source. One that closed meanwhile answers
    `question_closed`, and one that isn't what was shown `question_changed`: nothing is written."""
    accept = body.answer == "accept"
    if accept:
        backup_database(session, settings, "answer")
    try:
        suggestions.answer(session, suggestion_id, body.seen, accept, datetime.now(UTC))
    except suggestions.SuggestionClosedError:
        raise ApiError(409, "question_closed", "this isn't asked any more") from None
    except suggestions.SuggestionChangedError:
        raise ApiError(409, "question_changed", "the question changed: look again") from None
    session.commit()
    return Response(status_code=204)


@router.delete(
    "/suggestions/{suggestion_id}/answer",
    dependencies=[AdminOnly, NotInDemo, NoRebuild],
    operation_id="undoSuggestionAnswer",
    status_code=204,
)
def undo_suggestion_answer(
    suggestion_id: Id, session: WritableSessionDep, settings: SettingsDep
) -> Response:
    """Change an answer back: the security gets what it had, and the question returns. A value that
    was changed again since answers `cannot_undo`."""
    backup_database(session, settings, "answer")
    try:
        suggestions.undo(session, suggestion_id)
    except suggestions.SuggestionClosedError:
        raise ApiError(409, "cannot_undo", "this answer can't be changed back") from None
    session.commit()
    return Response(status_code=204)
