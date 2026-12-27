"""Original files that an assistant sends (`tik.sent_files`; docs/plan/21, "An original file").

The assistant's own tools send the bytes to a one-time address that `send_file` gave: that route
reads no cookie and no token, as the address itself says for whom the file is. What it takes is
handled as an upload on Data is. The other routes are the person's, for the kinds that make no
import: they wait here until a manager saves or discards them."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Annotated, Literal, NamedTuple

from fastapi import APIRouter, BackgroundTasks, Depends, Path, Request, Response
from fastapi.responses import JSONResponse
from pydantic import Field
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from starlette.requests import ClientDisconnect

from tik import sent_files
from tik.access import lock_portfolio
from tik.api.deps import (
    DatabaseDep,
    PortfolioDep,
    SessionDep,
    SettingsDep,
    WritablePortfolioDep,
    WritableSessionDep,
)
from tik.api.errors import ApiError, FileApiError, not_found
from tik.api.guard import NoRebuild, no_rebuild, rebuild_active
from tik.api.import_queue import kick
from tik.api.routes.connector import NO_STORE, AssistantDep
from tik.api.routes.imports import stage_sent
from tik.api.schemas import Id, Out
from tik.api.upload_schemas import StagedFileOut
from tik.config import AuthConfig, Settings
from tik.connections import lock_user
from tik.connector import FILES_PATH, oauth
from tik.connector.permissions import Permission, parse
from tik.db.enums import Role, SentKind, SentStatus
from tik.db.models import ConnectorFile, Portfolio, User
from tik.file_codes import FileCode
from tik.ingest.raw_store import raw_store
from tik.marketdata import price_files

router = APIRouter(tags=["imports"])
MB = 1024 * 1024


class Arriving(NamedTuple):
    id: int
    limit: int


def _not_open() -> ApiError:
    """The same for an address that was never given, was used, or whose time ended."""
    return ApiError(
        404, "address_not_open",
        "This address takes no file: it was used already, its time ended, or the person's "
        "permission did. Nothing was kept. Call send_file again for a new one.",
    )  # fmt: skip


def _too_large(limit: int) -> ApiError:
    return FileApiError(
        413, FileCode.FILE_TOO_LARGE,
        f"The file is larger than {limit // MB} MB, the most tik takes this way. Nothing was kept. "
        "Ask the person to add it on Data in tik.",
    )  # fmt: skip


def _may_send(session: Session, auth: AuthConfig, sent: ConnectorFile) -> User | None:
    """Whom the file is for, if the connection that asked for the address could ask for it now."""
    behind = None
    if sent.connection_id is not None:
        behind = oauth.usable(session, auth, sent.connection_id)
    if behind is None:
        return None
    user, connection, portfolio_id, role = behind
    allowed = role is Role.MANAGE and Permission.PREPARE in parse(connection.allowed)
    return user if allowed and portfolio_id == sent.portfolio_id else None


Secret = Annotated[str, Path(min_length=1, max_length=100)]


def _claim(
    secret: Secret, request: Request, auth: AssistantDep, settings: SettingsDep,
    session: WritableSessionDep,
) -> Arriving:  # fmt: skip
    """Use the address up, before anything of the file is read. One that says it is too large is
    refused first, so that its address still takes another."""
    # Not the `NoRebuild` dependency: its session would keep a database connection while the file
    # arrives, and a few slow ones would leave none for anyone else.
    no_rebuild(session)
    limit = sent_files.most_bytes(settings)
    now = datetime.now(UTC)
    sent = sent_files.at_address(session, secret, now)
    if sent is None or _may_send(session, auth, sent) is None:
        raise _not_open()
    said = request.headers.get("content-length", "")
    if said.isascii() and said.isdigit() and int(said) > limit:
        raise _too_large(limit)
    if not sent_files.use(session, sent, now):
        raise _not_open()
    arriving = Arriving(sent.id, limit)
    session.commit()  # and reads nothing after it: the connection goes back
    return arriving


async def _body(request: Request, arriving: Annotated[Arriving, Depends(_claim)]) -> bytes:
    """The file, which has as long to arrive as an address lasts: its place is kept no longer."""
    body = bytearray()
    try:
        async with asyncio.timeout(sent_files.LASTS.total_seconds()):
            async for part in request.stream():
                body += part
                if len(body) > arriving.limit:
                    raise _too_large(arriving.limit)
    except TimeoutError:
        raise _not_open() from None
    except ClientDisconnect:  # nobody is there to answer, and it is no error of tik's
        raise ApiError(400, "upload_cut", "The file didn't arrive whole.") from None
    return bytes(body)


# Never the error's own words, which are the person's to read: they can say what tik has.
ASK = "Ask the person to add it on Data in tik, which says more."
REFUSED: dict[str, str] = {
    FileCode.MAYA_UNKNOWN_FUND: "It has the prices of a fund this portfolio doesn't hold.",
    FileCode.MAYA_ASSUMED_CURRENCY: "The currency of its fund must be corrected in tik first.",
    FileCode.TASE_NO_BOND: "It has the prices of a bond this portfolio doesn't hold.",
    FileCode.SALES_NO_PROPERTY: "It has sales of homes in Israel, where this portfolio has no "
    "property: that must be added first.",
}


def _refused(code: str, why: str) -> ApiError:
    return ApiError(422, code, f"tik didn't take the file. {why} Nothing of it was kept.")


def _rebuild_began(session: Session, sent_id: int) -> ApiError:
    """A rebuild started while the file was on its way. The address was used up, so the file needs
    a new one, and this one's place is given back now."""
    try:
        sent_files.give_back(session.get_one(ConnectorFile, sent_id), datetime.now(UTC))
        session.commit()
    except OperationalError:  # SQLite: the rebuild holds the write lock. The place ends by its time
        session.rollback()
    return ApiError(
        409, "rebuild_running",
        "tik began to rebuild from its files while this one was on its way. Nothing of it was "
        "kept, and this address is used up. Once the rebuild is done, in a few minutes, call "
        "send_file again for a new address.",
    )  # fmt: skip


@router.post(FILES_PATH.removeprefix("/api") + "/{secret}", include_in_schema=False)
def receive(
    arriving: Annotated[Arriving, Depends(_claim)],
    data: Annotated[bytes, Depends(_body)],
    session: WritableSessionDep,
    auth: AssistantDep,
    settings: SettingsDep,
    db: DatabaseDep,
    tasks: BackgroundTasks,
) -> JSONResponse:
    """The file itself. Everything is checked again under the locks that ending the connection or
    the person's role takes. The answer is for the assistant: it says nothing of what the
    portfolio has, but that a file fits nothing in it."""
    if rebuild_active(session):
        raise _rebuild_began(session, arriving.id)
    sent = session.get_one(ConnectorFile, arriving.id)
    lock_portfolio(session, session.get_one(Portfolio, sent.portfolio_id))
    if sent.user_id is not None:
        lock_user(session, sent.user_id)
    session.expire_all()
    user = _may_send(session, auth, sent)
    if user is None or sent.until <= datetime.now(UTC):
        raise _not_open()
    session.commit()  # its place is kept; reading the file takes locks of its own
    portfolio = session.get_one(Portfolio, sent.portfolio_id)
    try:
        if not data:
            raise _refused("empty_file", "The file is empty.")
        kind = _take(session, settings, portfolio, user, sent, data)
    except ApiError:
        session.rollback()
        sent_files.refuse(session.get_one(ConnectorFile, arriving.id), datetime.now(UTC))
        session.commit()
        raise
    if kind is SentKind.REPORT:
        kick(tasks, db, settings)
        next_ = "tik is reading it: call list_prepared for what it is and what tik asks about it."
    else:
        next_ = "list_prepared says when the person saved or discarded it."
    where = f"{auth.public_url}/#/data?portfolio={portfolio.id}"
    return JSONResponse(
        {
            "id": sent_files.file_id(sent),
            "message": f"tik has the file. {next_} Nothing of it is saved before the person "
            f"approves it at {where}",
        },
        201,
        NO_STORE,
    )


def _take(
    session: Session, settings: Settings, portfolio: Portfolio, user: User, sent: ConnectorFile,
    data: bytes,
) -> SentKind:  # fmt: skip
    """The file becomes what it would on Data; what Data would refuse at once is refused."""
    if price_files.looks_like_price_file(data) and not settings.auth.is_admin(user.email):
        raise _refused(
            "admin_file",
            "Prices are shared by everyone, so only tik's admin saves such a file. The person "
            "can give it to them.",
        )
    found = stage_sent(session, settings, portfolio, user, sent, data)
    if found is None:
        raise _refused(
            "admin_file", "A pension track file is for tik's admin to add, on Data in tik."
        )
    if found.error is not None:
        code = found.error.code
        raise _refused(code, REFUSED.get(code, f"tik couldn't read it. {ASK}"))
    if found.kind == "report":
        return SentKind.REPORT
    sent = session.get_one(ConnectorFile, sent.id)
    sent.kind = SentKind(found.kind)
    sent.raw_path = raw_store(settings).put(data, sent_files.SUFFIXES[sent.kind])
    sent.status = SentStatus.WAITING
    session.commit()
    return sent.kind


# ---------------------------------------------------------------------------------------------
# The person, on Data.


class SentFileOut(Out):
    """A price file or a list of homes sold that an assistant sent, and that waits."""

    id: int
    kind: Literal["prices", "sales"]
    file_name: str
    assistant: str | None = Field(description="what it calls itself")
    sent_at: datetime


def _waiting(session: Session, portfolio: Portfolio, file_id: int) -> ConnectorFile:
    found = next((s for s in sent_files.waits_here(session, portfolio.id) if s.id == file_id), None)
    if found is None:
        raise not_found("sent_file", file_id)
    return found


@router.get("/imports/sent", operation_id="listSentFiles")
def list_sent_files(session: SessionDep, portfolio: PortfolioDep) -> list[SentFileOut]:
    """The price files and lists of homes sold that assistants sent and that wait, newest first.
    A report that one sent is an import like any other, with `sent_by`."""
    return [
        SentFileOut(
            id=s.id, kind="prices" if s.kind is SentKind.PRICES else "sales",
            file_name=s.file_name, assistant=s.assistant, sent_at=s.used_at or s.created_at,
        )
        for s in sent_files.waits_here(session, portfolio.id)
    ]  # fmt: skip


@router.get("/imports/sent/{file_id}", operation_id="readSentFile")
def read_sent_file(
    file_id: Id, session: WritableSessionDep, portfolio: WritablePortfolioDep, settings: SettingsDep
) -> StagedFileOut:
    """One of them, read again now: what an upload of the same file answers."""
    sent = _waiting(session, portfolio, file_id)
    assert sent.raw_path is not None
    try:
        data = raw_store(settings).get(sent.raw_path)
    except FileNotFoundError:
        raise not_found("sent_file", file_id) from None
    found = stage_sent(session, settings, portfolio, None, sent, data)
    assert found is not None
    return found


@router.delete(
    "/imports/sent/{file_id}", dependencies=[NoRebuild], operation_id="discardSentFile",
    status_code=204,
)  # fmt: skip
def discard_sent_file(
    file_id: Id, session: WritableSessionDep, portfolio: WritablePortfolioDep, settings: SettingsDep
) -> Response:
    sent = _waiting(session, portfolio, file_id)
    sent_files.settle(
        session, raw_store(settings), [sent], SentStatus.DECLINED, datetime.now(UTC)
    )  # fmt: skip
    return Response(status_code=204)
