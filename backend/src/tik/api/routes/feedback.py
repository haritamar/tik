"""In-app feedback: any member (viewers too) sends a note about part of a screen and sees where
their own items stand. The operator reads and closes them through the CLI."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Header, Path, Request
from sqlalchemy import select

from tik import __version__, version
from tik.access import demo_ids, role_in
from tik.api.deps import (
    SessionDep,
    SettingsDep,
    UserDep,
    WritablePortfolioDep,
    WritableSessionDep,
    WritableUserDep,
    _portfolio,
)
from tik.api.errors import ApiError
from tik.api.guard import NoRebuild
from tik.api.schemas import (
    MAX_ID,
    ClientCrashIn,
    ErrorItemOut,
    FeedbackIn,
    FeedbackItemOut,
    Id,
    MyFeedbackOut,
)
from tik.db.enums import ErrorKind, FeedbackStatus
from tik.db.models import ErrorLog, Feedback
from tik.errorlog import CRASH_OPEN_CAP, enabled, record_error, release_file
from tik.feedback import FROM_DEMO, clean_params, mask_element
from tik.importers.kraken import LOCAL_TZ
from tik.ingest.raw_store import unreadable_store

router = APIRouter(tags=["feedback"])


def _closed_on(closed_at: datetime | None) -> date | None:
    return closed_at.astimezone(LOCAL_TZ).date() if closed_at is not None else None


def item_out(row: Feedback) -> FeedbackItemOut:
    return FeedbackItemOut(
        id=row.id,
        created_at=row.created_at,
        note=row.note,
        status=row.status,
        closed_on=_closed_on(row.closed_at),
        reply=row.reason if row.status is FeedbackStatus.WONT_FIX else None,
    )


@router.post("/feedback", dependencies=[NoRebuild], operation_id="createFeedback", status_code=201)
def create_feedback(
    body: FeedbackIn, session: WritableSessionDep, user: WritableUserDep
) -> FeedbackItemOut:
    if body.portfolio_id is not None and role_in(session, user, body.portfolio_id) is None:
        # Missing or not theirs: the same answer, so membership isn't revealed.
        raise ApiError(404, "portfolio_not_found", f"no portfolio {body.portfolio_id}")
    from_demo = body.portfolio_id is not None and body.portfolio_id in demo_ids(session)
    element = body.element.model_dump(exclude_none=True) if body.element else None
    row = Feedback(
        created_at=datetime.now(UTC),
        user_id=user.id,
        portfolio_id=body.portfolio_id,
        note=body.note,
        element=mask_element(element),
        route=body.route,
        params=clean_params(body.params) | ({FROM_DEMO: 1} if from_demo else {}),
        language=body.language,
        theme=body.theme,
        viewport_w=body.viewport_w,
        viewport_h=body.viewport_h,
        pointer=body.pointer,
        app_version=body.app_version,
        server_version=version.commit() or __version__,
        status=FeedbackStatus.OPEN,
    )
    session.add(row)
    session.commit()
    return item_out(row)


@router.post("/errors/client", operation_id="reportClientCrash", status_code=204)
def report_client_crash(
    body: ClientCrashIn,
    request: Request,
    session: SessionDep,
    user: UserDep,
    x_tik_portfolio: Annotated[Id | None, Header(description="the portfolio's id")] = None,
) -> None:
    """A screen failed to render: records its type, boundary path and route, nothing else. The
    portfolio is kept when the caller has it open and may see it; otherwise the row has none."""
    if not enabled():
        return
    try:
        portfolio_id: int | None = _portfolio(session, request, x_tik_portfolio, change=False).id
    except ApiError:
        portfolio_id = None
    user_id = user.id
    session.rollback()  # end this request's read, so the capture's own write isn't held up by it
    record_error(
        session, kind=ErrorKind.CLIENT_CRASH, stage="render", code=body.type, route=body.route,
        path=body.path, user_id=user_id, portfolio_id=portfolio_id, cap=CRASH_OPEN_CAP,
    )  # fmt: skip


@router.get("/feedback/mine", operation_id="listMyFeedback")
def list_my_feedback(session: SessionDep, user: UserDep) -> MyFeedbackOut:
    """The caller's own items and the errors their actions caused, newest first; never another
    user's, even in a shared portfolio."""
    feedback = session.scalars(
        select(Feedback).where(Feedback.user_id == user.id).order_by(Feedback.id.desc())
    )
    errors = session.scalars(
        select(ErrorLog).where(ErrorLog.user_id == user.id).order_by(ErrorLog.id.desc())
    )
    return MyFeedbackOut(
        feedback=[item_out(f) for f in feedback],
        errors=[
            ErrorItemOut(
                id=e.id,
                kind=e.kind,
                status=e.status,
                first_seen=e.first_seen_at,
                last_seen=e.last_seen_at,
                closed_on=_closed_on(e.closed_at),
            )
            for e in errors
        ],
    )


@router.delete(
    "/feedback/{feedback_id}",
    dependencies=[NoRebuild],
    operation_id="deleteFeedback",
    status_code=204,
)
def delete_feedback(
    feedback_id: Annotated[int, Path(ge=1, le=MAX_ID)],
    session: WritableSessionDep,
    user: WritableUserDep,
) -> None:
    """Take back one of your own items while it is open; anything else answers the same 404."""
    row = session.get(Feedback, feedback_id)
    if row is None or row.user_id != user.id or row.status is not FeedbackStatus.OPEN:
        raise ApiError(404, "feedback_not_found", f"no open feedback {feedback_id}")
    session.delete(row)
    session.commit()


@router.delete(
    "/errors/{error_id}/file",
    dependencies=[NoRebuild],
    operation_id="declineKeptFile",
    status_code=204,
)
def decline_kept_file(
    error_id: Annotated[int, Path(ge=1, le=MAX_ID)],
    session: WritableSessionDep,
    user: WritableUserDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
) -> None:
    """The user doesn't want a file tik couldn't read kept (hosted: it is held for 30 days). It
    is deleted at once and the error row keeps no reference to it. Only your own error in this
    portfolio, and only where such files are held for a limited time; anything else answers the
    same 404."""
    row = session.get(ErrorLog, error_id)
    if (
        row is None
        or row.user_id != user.id
        or row.portfolio_id != portfolio.id
        or row.kind not in (ErrorKind.IMPORT_READ, ErrorKind.IMPORT_PARSE)
        or not settings.raw_bucket
    ):
        raise ApiError(404, "error_not_found", f"no error {error_id}")
    release_file(session, unreadable_store(settings), row, forget=True)
    session.commit()
