"""The import flow: upload files, settle what tik couldn't decide alone, review the diff, commit.

Uploading only stores each file and queues it (old#502). The worker (`tik.api.import_queue`) then
stages it and takes every step tik can take without asking (the same decisions as `tik import`,
`tik.ingest.assign`): a confident account match is used, a file nothing else could hold gets a
new account, a holdings report gets its own date. What's left is in the stored preview's
`account_question`, `unknown_actions` and `blockers`; `GET /imports/pending` lists it all.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Collection
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn

from fastapi import APIRouter, BackgroundTasks, File, Form, Query, Response, UploadFile
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik import proposals, sent_files, storage
from tik.access import lock_portfolio
from tik.api import previews
from tik.api.deps import (
    AdminOnly,
    DatabaseDep,
    PortfolioDep,
    SessionDep,
    SettingsDep,
    UserDep,
    WritablePortfolioDep,
    WritableSessionDep,
    WritableUserDep,
)
from tik.api.errors import ApiError, FileApiError, FileErrorOut, not_found
from tik.api.guard import NoRebuild
from tik.api.import_queue import kick, kick_if_work, preview_admin
from tik.api.previews import (
    build_preview,
    create_account,
    file_failed,
    import_out,
    previewed,
    run_out,
    store_preview_on,
)
from tik.api.property_schemas import SalesFileOut
from tik.api.schemas import (
    AddedPatch,
    ApproveIn,
    CommitIn,
    FromStagingIn,
    Id,
    ImportOut,
    ImportPatch,
    ImportRunOut,
    LeftElsewhereOut,
    NeedsPeriodOut,
    PendingImportsOut,
    PriceFileChoiceOut,
    PriceFileOut,
    PriceFileSecurityOut,
    PriceMismatchOut,
    QueueCountsOut,
    RemovalOut,
    RemoveRowsIn,
    SavedBatchOut,
    SavedPriceFileOut,
    TrackFileOut,
    UploadUrlIn,
    UploadUrlOut,
    note_out,
)
from tik.api.upload_schemas import StagedFileOut
from tik.config import Settings
from tik.db.enums import (
    ErrorKind,
    ImportStatus,
    PriceSource,
    ReportKind,
    SentKind,
    SentStatus,
    TransactionType,
)
from tik.db.models import (
    Account,
    ConnectorFile,
    Import,
    Portfolio,
    Proposal,
    StagedTransaction,
    User,
)
from tik.errorlog import mark_logged, record_error
from tik.file_codes import FileCode
from tik.importers import tax_sales
from tik.importers.added import VERSION as ADDED_VERSION
from tik.importers.added_sales import VERSION as SALES_VERSION
from tik.importers.base import ParseError, ReportFile
from tik.ingest import added_answers, runs
from tik.ingest.added_rows import ASSISTANT, FILE_VERSIONS, SENT, is_sent
from tik.ingest.assign import drop_created_account
from tik.ingest.raw_store import raw_store, sha256_hex
from tik.ingest.runs import not_ready
from tik.ingest.sales_file import matches, read_sales
from tik.ingest.staging import (
    CREATED_ACCOUNT,
    RAW_RESTORED,
    ImportError_,
    ImportService,
    Preview,
    PreviewChangedError,
    ReplacedError,
)
from tik.marketdata import maya, pension_tracks, price_files, tase_history
from tik.reconcile.price_gaps import price_gaps
from tik.reconcile.track_estimate import DERIVED_PARSERS, derive_all_track_estimates
from tik.text import clean_file_name
from tik.waiting import FileAsks

log = logging.getLogger(__name__)
router = APIRouter(tags=["imports"])

MAX_FILE_BYTES = sent_files.MOST_BYTES
MAX_TRACK_FILE_BYTES = pension_tracks.MAX_TRACK_FILE_BYTES  # Gemel-net's biggest is about 53 MB
SHOWN_ROWS = 50
LISTED_IMPORTS = 200


_IN_RUN: dict[int | str, dict[str, Any]] = {
    409: {"description": "`import_in_run`: the file waits in a run of approved files"}
}


def _service(
    session: Session, settings: Settings, portfolio: Portfolio, user: User
) -> ImportService:
    return ImportService(session, settings, portfolio.id, admin=user.is_admin)


def _staged(session: Session, portfolio: Portfolio, import_id: int) -> Import:
    imp = session.get(Import, import_id)
    if imp is None or imp.portfolio_id != portfolio.id:
        raise not_found("import", import_id)
    if imp.status is not ImportStatus.STAGED:
        raise ApiError(409, "import_not_staged", f"import {import_id} is {imp.status.value}")
    _not_in_run(imp)
    return imp


def _not_in_run(imp: Import) -> None:
    """Nothing changes under the worker: a file waiting in a run of approved files is only read."""
    if imp.commit_run_id is not None:
        raise ApiError(
            409, "import_in_run", f"import {imp.id} is waiting to be saved with the files approved"
        )


def _discard(service: ImportService, imp: Import) -> None:
    try:
        service.discard(imp.id)
    except ImportError_:  # saved just now by the worker
        service.session.rollback()
        raise ApiError(409, "import_not_staged", f"import {imp.id} is no longer staged") from None
    drop_created_account(service.session, imp)


def _price_file_out(
    found: maya.PricePreview, replaced: int | None = None, left: int | None = None,
    possible: list[tase_history.Candidate] | None = None,
) -> PriceFileOut:  # fmt: skip
    first = found.mismatches[0] if found.mismatches else None
    source = found.source
    assert source is PriceSource.MAYA_FILE or source is PriceSource.TASE_FILE
    return PriceFileOut(
        key=found.sha256,
        source=source,
        title=found.title,
        security_id=found.security_id,
        name=found.name,
        tase_number=found.tase_number,
        first=found.first,
        last=found.last,
        rows=found.rows,
        new_days=found.new_days,
        already_stored=found.already_stored,
        agreeing_days=found.agreeing_days,
        mismatches=len(found.mismatches),
        estimated_replaced=replaced,
        estimated_left=left,
        warnings=[note_out(w) for w in found.warnings],
        possible_securities=_securities_out(possible or []),
        first_mismatch=None
        if first is None
        else PriceMismatchOut(day=first.day, file_price=first.file_price,
                              stored_price=first.stored_price, stored_unit=first.stored_unit,
                              source=first.source),
    )  # fmt: skip


def _securities_out(candidates: list[tase_history.Candidate]) -> list[PriceFileSecurityOut]:
    return [PriceFileSecurityOut(security_id=c.security_id, name=c.name, tase_number=c.tase_number)
            for c in candidates]  # fmt: skip


def _price_file(
    session: Session, settings: Settings, portfolio: Portfolio, name: str, data: bytes,
    user: User | None = None, sent: bool = False,
) -> StagedFileOut:  # fmt: skip
    """A price file from Maya or TASE's site: check it against the stored prices (nothing is written
    to the DB) and keep it in the raw store, so its preview can be committed by key. `sent`: an
    assistant sent it, so one tik can't read isn't kept with its error: nobody can say no."""
    try:
        found = price_files.preview(session, data, portfolio.id)
    except tase_history.WhichBond as e:
        raw_store(settings).put(data, maya.RAW_SUFFIX)
        return StagedFileOut(file_name=name, kind="prices", staged=None, error=None,
                             price_choice=_price_choice_out(e, data))  # fmt: skip
    except maya.RefusedFile as e:
        code = _price_file_code(e)
        if code in (FileCode.MAYA_INVALID, FileCode.TASE_INVALID):  # the rest: to add or correct
            record_error(
                session, kind=ErrorKind.PRICE_FILE_FAILED, stage="price_file", exc=e,
                user_id=user.id if user else None, portfolio_id=portfolio.id,
                file=None if sent else ReportFile(name, data),
            )  # fmt: skip
        error = FileErrorOut(code=code, message=str(e), details={"reason": e.reason, **e.params})
        return StagedFileOut(file_name=name, kind="prices", staged=None, error=error)
    possible = _possible(session, data, portfolio, found)
    if not found.mismatches or possible:  # a refused file isn't kept, unless another bond's
        raw_store(settings).put(data, maya.RAW_SUFFIX)
    return StagedFileOut(file_name=name, kind="prices", staged=None, error=None,
                         prices=_price_file_out(found, possible=possible))  # fmt: skip


def _possible(
    session: Session, data: bytes, portfolio: Portfolio, found: maya.PricePreview
) -> list[tase_history.Candidate]:
    """The bonds the file could be for, if tik took it for the wrong one (a fund's says its own)."""
    if found.source is not PriceSource.TASE_FILE:
        return []
    return tase_history.possible_securities(session, data, portfolio.id, found)


def _price_file_code(e: maya.RefusedFile) -> FileCode:
    if isinstance(e, maya.UnknownFund):
        return FileCode.MAYA_UNKNOWN_FUND
    if isinstance(e, maya.AssumedCurrency):
        return FileCode.MAYA_ASSUMED_CURRENCY
    if isinstance(e, tase_history.NoBond):
        return FileCode.TASE_NO_BOND
    return (
        FileCode.TASE_INVALID
        if isinstance(e, tase_history.TaseFileError)
        else FileCode.MAYA_INVALID
    )


def _price_choice_out(e: tase_history.WhichBond, data: bytes) -> PriceFileChoiceOut:
    days = sorted(e.file.prices)
    return PriceFileChoiceOut(
        key=sha256_hex(data), title=e.file.name, first=days[0], last=days[-1], rows=len(days),
        securities=_securities_out(e.candidates),
    )  # fmt: skip


def _kept_price_file(settings: Settings, key: str) -> bytes:
    """A price file uploaded earlier, by the key of its preview."""
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise not_found("price_file", key)
    try:
        data = raw_store(settings).get(key + maya.RAW_SUFFIX)
    except FileNotFoundError:
        raise not_found("price_file", key) from None
    if not price_files.looks_like_price_file(data):  # another kind of file with that suffix
        raise not_found("price_file", key)
    return data


def _estimated_days(session: Session, portfolio: Portfolio, security_id: int) -> int:
    """Days the portfolio held the security that are priced by an estimate, or not at all."""
    accounts = list(session.scalars(select(Account).where(Account.portfolio_id == portfolio.id)))
    found = price_gaps(session, portfolio.id, accounts, only=security_id)
    return found[0].days if found else 0


SecurityChoice = Annotated[
    int | None,
    Query(description="the security the person says it is for (`price_choice`), one of its bonds"),
]


@router.get("/imports/prices", operation_id="listPriceFiles")
def list_price_files(session: SessionDep, portfolio: PortfolioDep) -> list[SavedPriceFileOut]:
    """The bonds' price files from TASE's site that this portfolio saved, newest first."""
    return [
        SavedPriceFileOut(key=f.sha256, security_id=f.security.id, name=f.security.name,
                          tase_number=f.security.tase_number, saved_at=f.saved_at)
        for f in price_files.saved_files(session, portfolio.id)
    ]  # fmt: skip


@router.delete(
    "/imports/prices/{key}", dependencies=[NoRebuild], operation_id="takeBackPriceFile",
    status_code=204,
)  # fmt: skip
def take_back_price_file(
    key: str,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    admin: Annotated[User, AdminOnly],
) -> None:
    """Take back a bond's price file that this portfolio saved, say for the wrong bond: its days are
    deleted, except those another saved file also has, and the file can be saved for another bond.
    Prices are shared by every portfolio, so only an admin may (403 `admin_only`). 409
    `price_file_unreadable` when this file, or another saved for the bond, can't be read."""
    try:
        price_files.take_back(session, settings, key, portfolio.id)
        session.commit()
    except price_files.NotSavedError:
        session.rollback()
        raise not_found("price_file", key) from None
    except price_files.PriceFileError:  # its words may be about another portfolio's file
        session.rollback()
        raise ApiError(
            409, "price_file_unreadable", "a saved price file of this bond can't be read"
        ) from None


@router.get("/imports/prices/{key}", operation_id="previewPriceFile")
def preview_price_file(
    key: str,
    session: SessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    security_id: SecurityChoice = None,
) -> PriceFileOut:
    """The preview of a price file uploaded earlier, for the security the person says it is for."""
    data = _kept_price_file(settings, key)
    try:
        found = price_files.preview(session, data, portfolio.id, security_id)
        return _price_file_out(found, possible=_possible(session, data, portfolio, found))
    except (maya.UnknownFund, tase_history.UnknownChoice):
        raise not_found("price_file", key) from None
    except maya.RefusedFile as e:
        details = {"reason": e.reason, **e.params}
        raise ApiError(409, "price_file_refused", str(e), details) from None


@router.post(
    "/imports/prices/{key}/commit", dependencies=[NoRebuild], operation_id="commitPriceFile"
)
def commit_price_file(
    key: str,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    admin: Annotated[User, AdminOnly],
    security_id: SecurityChoice = None,
) -> PriceFileOut:
    """Store the new days of a price file uploaded earlier (by the `key` of its preview).
    Prices are shared by every portfolio, so only an admin may (403 `admin_only`).
    The file is read again from the raw store and checked again, for this portfolio. Committing the
    same file twice at once stores it once."""
    data = _kept_price_file(settings, key)
    for attempt in (1, 2):
        try:
            of = price_files.preview(session, data, portfolio.id, security_id).security_id
            before = _estimated_days(session, portfolio, of)
            found = price_files.commit(session, settings, data, portfolio.id, security_id)
            session.flush()
            left = _estimated_days(session, portfolio, of)
            session.commit()
            sent_files.prices_saved(
                session, raw_store(settings), portfolio.id, key + maya.RAW_SUFFIX, datetime.now(UTC)
            )
            return _price_file_out(found, max(before - left, 0), left)
        # As unknown as for an upload: whether the security exists stays private.
        except (maya.UnknownFund, tase_history.UnknownChoice):
            session.rollback()
            raise not_found("price_file", key) from None
        except maya.RefusedFile as e:
            session.rollback()
            details = {"reason": e.reason, **e.params}  # an earlier day, which no preview shows
            raise ApiError(409, "price_file_refused", str(e), details) from None
        except IntegrityError:  # another request stored the same days first: look again
            session.rollback()
            if attempt == 2:
                raise ApiError(
                    409, "price_file_conflict", "another request is saving this file"
                ) from None
    raise AssertionError("unreachable")  # pragma: no cover


def _track_file_out(found: pension_tracks.TrackPreview) -> TrackFileOut:
    track, month = found.first_differing or (None, None)
    return TrackFileOut(
        key=found.sha256,
        dataset=found.dataset.value,
        file_type=found.file_type,
        first_month=found.first_month,
        last_month=found.last_month,
        months=found.months,
        tracks=found.tracks,
        new_tracks=found.new_tracks,
        rows=found.rows,
        new=found.new,
        equal=found.equal,
        differing=found.differing,
        updated_tracks=found.updated_tracks,
        first_differing_track=track,
        first_differing_month=month,
        first_differing_name=found.first_differing_name,
    )


def _guarded(
    session: Session,
    name: str,
    kind: Literal["prices", "tracks", "sales"],
    build: Callable[[], StagedFileOut],
    user: User | None = None,
    portfolio: Portfolio | None = None,
) -> StagedFileOut:
    """A price, track or sales file's result; one that crashes is reported as that file's error and
    doesn't fail the others in the upload."""
    try:
        return build()
    except Exception as e:
        session.rollback()
        log.exception("unexpected error reading an uploaded %s file", kind)
        record_error(
            session,
            kind=ErrorKind.PRICE_FILE_FAILED if kind == "prices" else ErrorKind.SERVER_ERROR,
            stage="price_file" if kind == "prices" else "request",
            exc=e,
            user_id=user.id if user else None,
            portfolio_id=portfolio.id if portfolio else None,
        )
        error = FileErrorOut(code=FileCode.INTERNAL_ERROR, message=f"{name}: something went wrong")
        return StagedFileOut(file_name=name, kind=kind, staged=None, error=error)


def _track_error(e: pension_tracks.TrackError) -> FileErrorOut:
    return FileErrorOut(
        code=FileCode.TRACK_INVALID, message=str(e), details={"reason": e.reason, **e.params}
    )


def _track_file(session: Session, settings: Settings, name: str, data: bytes) -> StagedFileOut:
    """A pension track file: read all of it and compare it with what's stored (nothing is
    written to the DB), and, when it has something to save, keep it until it's committed or a
    day passes."""
    try:
        found = pension_tracks.preview(session, data)
    except pension_tracks.TrackError as e:
        return StagedFileOut(file_name=name, kind="tracks", staged=None, error=_track_error(e))
    if found.changes:  # nothing to save: nothing to keep
        pension_tracks.stage(settings, data)
    return StagedFileOut(file_name=name, kind="tracks", staged=None, error=None,
                         tracks=_track_file_out(found))  # fmt: skip


def _sales_file(session: Session, portfolio: Portfolio, name: str, data: bytes) -> StagedFileOut:
    """The Tax Authority's deals export: its sales, and the properties it can be for. Nothing of it
    is kept: the form of the property that the user chooses takes the sales from here."""
    try:
        read = read_sales(data)
    except tax_sales.SalesFileError as e:
        error = FileErrorOut(
            code=FileCode.SALES_INVALID, message=str(e), details={"reason": e.reason, **e.params}
        )
        return StagedFileOut(file_name=name, kind="sales", staged=None, error=error)
    found, suggested = matches(session, portfolio.id, read)
    if not found:
        error = FileErrorOut(
            code=FileCode.SALES_NO_PROPERTY,
            message=f"{name}: sales of homes in Israel, where this portfolio has no property",
        )
        return StagedFileOut(file_name=name, kind="sales", staged=None, error=error)
    return StagedFileOut(file_name=name, kind="sales", staged=None, error=None,
                         sales=SalesFileOut.of(read, found, suggested))  # fmt: skip


@router.post(
    "/imports/tracks/{key}/commit", dependencies=[NoRebuild], operation_id="commitTrackFile"
)
def commit_track_file(
    key: str,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    admin: Annotated[User, AdminOnly],
) -> TrackFileOut:
    """Store a pension track file uploaded earlier (by the `key` of its preview): new months are
    added and months that differ from what's stored are replaced (their old values are kept, with
    who and when, so `tik shared-history restore` can put them back). Track data is shared by
    every portfolio, so only an admin may (403 `admin_only`). The file is read again and checked
    again. Saving the same file twice at once stores it once."""
    del portfolio  # the preview is per portfolio; the data isn't
    try:
        data = pension_tracks.staged(settings, key)
    except FileNotFoundError:
        raise not_found("track_file", key) from None
    for attempt in (1, 2):
        try:
            found = pension_tracks.commit(session, settings, data, user_id=admin.id)
            derive_all_track_estimates(session)  # new months extend the estimated stretches
            session.commit()
            pension_tracks.unstage(settings, key)
            return _track_file_out(found)
        except pension_tracks.TrackError as e:
            session.rollback()
            raise ApiError(409, "track_file_refused", str(e), _track_error(e).details) from None
        except IntegrityError:  # another request stored the same months first: look again
            session.rollback()
            if attempt == 2:
                raise ApiError(
                    409, "track_file_conflict", "another request is saving this file"
                ) from None
    raise AssertionError("unreachable")  # pragma: no cover


def _read_upload(upload_: UploadFile) -> bytes:
    """A file's bytes, up to one more than its limit (a track file may be bigger than a report,
    which only its content tells)."""
    data = upload_.file.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES and pension_tracks.looks_like_track_file(data):
        data += upload_.file.read(MAX_TRACK_FILE_BYTES + 1 - len(data))
    return data


def _stage_file(
    session: Session,
    settings: Settings,
    portfolio: Portfolio,
    user: User,
    name: str,
    data: bytes,
    modified_ms: int | None,
    sent: ConnectorFile | None = None,
) -> StagedFileOut:
    """What one uploaded file becomes: a queued import, a price file or a track file preview, or
    its error. The same for a file sent in the request, one read from the bucket and one that an
    assistant sent (`sent`: what a report's import then names)."""
    track_file = pension_tracks.looks_like_track_file(data)
    if len(data) > (MAX_TRACK_FILE_BYTES if track_file else MAX_FILE_BYTES):
        limit = 100 if track_file else 50
        error = FileErrorOut(
            code=FileCode.TRACK_FILE_TOO_LARGE if track_file else FileCode.FILE_TOO_LARGE,
            message=f"{name}: larger than {limit} MB",
        )
        return StagedFileOut(file_name=name, staged=None, error=error)
    if track_file:
        return _guarded(
            session, name, "tracks", partial(_track_file, session, settings, name, data), user,
            portfolio,
        )  # fmt: skip
    if tax_sales.looks_like_sales(data):
        return _guarded(
            session, name, "sales", partial(_sales_file, session, portfolio, name, data), user,
            portfolio,
        )  # fmt: skip
    if price_files.looks_like_price_file(data):
        return _guarded(
            session, name, "prices",
            partial(_price_file, session, settings, portfolio, name, data, user, sent is not None),
            user, portfolio,
        )  # fmt: skip
    return _queue_file(session, settings, portfolio, user, name, data, modified_ms, sent)


def stage_sent(
    session: Session, settings: Settings, portfolio: Portfolio, user: User | None,
    sent: ConnectorFile, data: bytes,
) -> StagedFileOut | None:  # fmt: skip
    """The same for a file an assistant sent; None for a pension track file, which only an admin
    adds. `user`: whom it is for; None to read again a price file or a list of sales that waits."""
    if pension_tracks.looks_like_track_file(data):
        return None
    name = sent.file_name
    if user is not None:
        _discard_stale(session, _service(session, settings, portfolio, user))
        return _stage_file(session, settings, portfolio, user, name, data, None, sent)
    if sent.kind is SentKind.SALES:
        return _guarded(
            session, name, "sales", partial(_sales_file, session, portfolio, name, data)
        )  # fmt: skip
    return _guarded(
        session, name, "prices",
        partial(_price_file, session, settings, portfolio, name, data, sent=True),
    )  # fmt: skip


def _queue_file(
    session: Session,
    settings: Settings,
    portfolio: Portfolio,
    user: User,
    name: str,
    data: bytes,
    modified_ms: int | None,
    sent: ConnectorFile | None = None,
) -> StagedFileOut:
    """A report file: kept in the raw store and recorded as a queued import, nothing read. The
    worker stages it (`tik.api.import_queue`)."""
    try:
        now = datetime.now(UTC)
        modified = None if modified_ms is None else datetime.fromtimestamp(modified_ms / 1000, UTC)
        sha, store = sha256_hex(data), raw_store(settings)
        # A file already imported whose raw copy is missing: putting it back here is what
        # `stage` would do, and it says so in its answer (`already_imported_restored`).
        done = session.scalar(
            select(Import.raw_path)
            .where(
                Import.portfolio_id == portfolio.id,
                Import.file_sha256 == sha,
                Import.status == ImportStatus.COMMITTED,
            )
            .limit(1)
        )
        imp = Import(
            portfolio_id=portfolio.id,
            file_name=name,
            file_sha256=sha,
            raw_path="",
            imported_at=now,
            status=ImportStatus.QUEUED,
            queued_at=now,
            uploaded_by=user.id,
            file_modified=modified,
            summary_json={RAW_RESTORED: True} if done is not None and not store.has(done) else None,
        )
        imp.raw_path = store.put(data, Path(name).suffix)
        session.add(imp)
        if sent is not None:
            imp.connection_id = sent.connection_id
            imp.summary_json = {**(imp.summary_json or {}), SENT: True, ASSISTANT: sent.assistant}
            session.flush()
            sent.import_id, sent.kind = imp.id, SentKind.REPORT
            sent.status = SentStatus.WAITING
        session.commit()
        # A failing upload of the same bytes may have deleted the copy between the put and the
        # commit (it didn't see this row yet, old#512): now that the row keeps it, put it back.
        try:
            if not store.has(imp.raw_path):
                store.put(data, Path(name).suffix)
        except Exception as e:  # the row is recorded: the worker says what is missing
            log.error("couldn't check an uploaded file's raw copy (%s)", type(e).__name__)
        return StagedFileOut(file_name=name, staged=import_out(imp), error=None)
    except Exception as e:  # one bad file must not stop the others
        session.rollback()
        log.error("couldn't queue an uploaded file (%s)", type(e).__name__)
        error = FileErrorOut(code=FileCode.INTERNAL_ERROR, message=f"{name}: something went wrong")
        return StagedFileOut(file_name=name, staged=None, error=error)


def _discard_stale(session: Session, service: ImportService) -> None:
    now = datetime.now(UTC)
    for stale in service.discard_stale(now):
        drop_created_account(session, session.get_one(Import, stale))
    session.commit()
    sent_files.end_stale(session, service.raw, service.portfolio_id, now)


@router.post("/imports", dependencies=[NoRebuild], operation_id="uploadImports", status_code=201)
def upload(
    files: Annotated[list[UploadFile], File(description="report files, any order")],
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    user: WritableUserDep,
    db: DatabaseDep,
    tasks: BackgroundTasks,
    modified: Annotated[
        list[int] | None,
        Form(description="each file's last-modified time (ms since the epoch), in file order"),
    ] = None,
) -> list[StagedFileOut]:
    """Each file is stored on its own and answered at once: a report is queued (`staged.status`
    is `queued`, no preview: the worker reads it, see `GET /imports/pending`); a price file
    (Maya, TASE) or a pension track file is checked here, as before, and so is the Tax
    Authority's deals export. Hosted, a file over `direct_upload_max_bytes` (see `/me`) is refused
    here: it goes through `/imports/upload-url` and `/imports/from-staging`."""
    if modified is not None and len(modified) != len(files):
        raise ApiError(422, "modified_mismatch", "give one modified time per file, or none")
    service = _service(session, settings, portfolio, user)
    _discard_stale(session, service)
    cap = settings.direct_upload_max_bytes
    out: list[StagedFileOut] = []
    for i, upload_ in enumerate(files):
        name = clean_file_name(upload_.filename or "upload")
        data = _read_upload(upload_)
        if cap is not None and len(data) > cap:
            error = FileErrorOut(
                code=FileCode.DIRECT_UPLOAD_TOO_LARGE,
                message=f"{name}: too big to send in one request",
            )
            out.append(StagedFileOut(file_name=name, staged=None, error=error))
            continue
        out.append(
            _stage_file(
                session, settings, portfolio, user, name, data, modified[i] if modified else None
            )
        )
    if any(f.staged is not None for f in out):
        kick(tasks, db, settings)
    return out


def _hosted_bucket(settings: Settings) -> None:
    if not settings.raw_bucket:
        raise FileApiError(
            409, FileCode.UPLOADS_DIRECT, "files are sent in the upload request itself here"
        )


@router.post("/imports/upload-url", dependencies=[NoRebuild], operation_id="createUploadUrl")
def create_upload_url(
    body: UploadUrlIn, portfolio: WritablePortfolioDep, settings: SettingsDep, user: WritableUserDep
) -> UploadUrlOut:
    """Hosted: a signed URL to PUT a file too big for a request to (15 minutes, one fresh object
    in the user's own staging prefix); then `/imports/from-staging` reads it. A file over the
    biggest limit (a track file's) is refused here; the real limit per kind is applied after
    reading."""
    del portfolio  # only a user who may write to a portfolio uploads
    _hosted_bucket(settings)
    if body.size > MAX_TRACK_FILE_BYTES:
        raise FileApiError(
            413, FileCode.TRACK_FILE_TOO_LARGE, f"{body.file_name}: larger than 100 MB"
        )
    name, upload = storage.signed_upload_url(settings, user.id, MAX_TRACK_FILE_BYTES)
    return UploadUrlOut(
        object=name,
        url=upload.url,
        content_type=upload.content_type,
        headers=upload.headers,
        expires_in_seconds=storage.SIGNED_URL_MINUTES * 60,
    )


@router.post(
    "/imports/from-staging",
    dependencies=[NoRebuild],
    operation_id="stageFromBucket",
    status_code=201,
)
def stage_from_bucket(
    body: FromStagingIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    user: WritableUserDep,
    db: DatabaseDep,
    tasks: BackgroundTasks,
) -> StagedFileOut:
    """Read a file uploaded to a signed URL (the user's own staging object, deleted here) and
    handle it exactly as `/imports` does a file sent in the request."""
    _hosted_bucket(settings)
    try:
        data = storage.take_user_upload(settings, user.id, body.object, MAX_TRACK_FILE_BYTES)
    except FileNotFoundError:
        raise not_found("upload", body.object) from None
    service = _service(session, settings, portfolio, user)
    _discard_stale(session, service)
    out = _stage_file(
        session, settings, portfolio, user, clean_file_name(body.file_name), data, body.modified
    )
    if out.staged is not None:
        kick(tasks, db, settings)
    return out


def _not_derived() -> Any:
    """Files the user uploaded, not what tik derives itself (`DERIVED_PARSERS`). A queued or
    failed file has no parser yet, and `NULL NOT IN (...)` is NULL in SQL: say so."""
    return or_(Import.parser_version.is_(None), Import.parser_version.not_in(DERIVED_PARSERS))


@router.get("/imports", operation_id="listImports")
def list_imports(
    session: SessionDep,
    portfolio: PortfolioDep,
    settings: SettingsDep,
    user: UserDep,
    status: ImportStatus | None = None,
) -> list[ImportOut]:
    """Newest first, without previews: the latest 200, or every staged one (each waits for the
    user, so none may drop off the list). Imports tik derives itself (an arrival, an unreported
    period, a track estimate) are not files the user uploaded and are left out: they are
    re-derived with a new id on every commit and would float to the top. Without `status`, files
    still queued, being read or failed are left out too: with their previews and the counts they
    are `GET /imports/pending`."""
    query = select(Import).where(Import.portfolio_id == portfolio.id, _not_derived())
    if status is not None:
        query = query.where(Import.status == status)
    else:  # the files the worker holds or failed are `GET /imports/pending`'s
        query = query.where(
            Import.status.in_((ImportStatus.STAGED, ImportStatus.COMMITTED, ImportStatus.DISCARDED))
        )
    limit = None if status is ImportStatus.STAGED else LISTED_IMPORTS
    imports = session.scalars(query.order_by(Import.id.desc()).limit(limit))
    return [import_out(imp, with_preview=False) for imp in imports]


@router.get("/imports/added", operation_id="listAddedBatches")
def list_added_batches(
    session: SessionDep, portfolio: PortfolioDep, _user: UserDep
) -> list[SavedBatchOut]:
    """The saved batches of rows that assistants prepared, newest first, while any of their rows is
    still there (an official report may have replaced them)."""
    return [
        SavedBatchOut(
            id=b.imp.id,
            account_id=b.account.id,
            account_name=b.account.display_name,
            source=b.source,
            assistant=(b.imp.summary_json or {}).get(ASSISTANT),
            sent_at=b.imp.imported_at,
            rows=b.rows,
            first=b.first,
            last=b.last,
            mortgage=b.mortgage,
        )
        for b in added_answers.saved_batches(session, portfolio.id)
    ]


@router.get("/imports/pending", operation_id="listPendingImports")
def list_pending_imports(
    session: SessionDep, portfolio: PortfolioDep, user: UserDep
) -> PendingImportsOut:
    """Everything the Data page shows of the portfolio's unfinished files, in one request:
    the queued, processing, failed and staged files, newest first, each staged one with the
    preview stored on it (read, never computed here) but without its diff's rows (each card
    shows the counts; `GET /imports/{id}` has the rows), and the counts. A staged file whose
    preview is being recomputed or isn't stored yet counts as `updating`, not `ready` or
    `needs_answer`; one waiting in a run of approved files counts as `saving`. `run` is the
    latest run of approved files: its progress is read here, so it survives the tab."""
    rows = list(
        session.scalars(
            select(Import)
            .where(
                Import.portfolio_id == portfolio.id,
                Import.status.in_(
                    (
                        ImportStatus.QUEUED,
                        ImportStatus.PROCESSING,
                        ImportStatus.FAILED,
                        ImportStatus.STAGED,
                    )
                ),
                _not_derived(),
            )
            .order_by(Import.id.desc())
        )
    )
    counts = {
        "queued": 0,
        "processing": 0,
        "ready": 0,
        "needs_answer": 0,
        "updating": 0,
        "failed": 0,
        "saving": 0,
    }
    out = []
    for imp in rows:
        item = import_out(imp, rows=False)
        out.append(item)
        if imp.status is ImportStatus.STAGED:
            if item.in_run:
                counts["saving"] += 1
            elif item.preview is None or item.preview_outdated:
                counts["updating"] += 1
            else:
                counts["ready" if item.preview.ready else "needs_answer"] += 1
        else:
            counts[imp.status.value] += 1
    latest = runs.latest_run(session, portfolio.id)
    return PendingImportsOut(
        counts=QueueCountsOut(**counts),
        run=None if latest is None else run_out(latest),
        imports=out,
    )


@router.post(
    "/imports/approve",
    dependencies=[NoRebuild],
    operation_id="approveImports",
    status_code=201,
    responses={409: {"description": "`approve_running`: a run of this portfolio is not finished"}},
)
def approve_imports(
    body: ApproveIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    user: WritableUserDep,
    db: DatabaseDep,
    tasks: BackgroundTasks,
) -> ImportRunOut:
    """Save the staged files the user approved, all of them, on the server: the answer is the run
    recorded, and the worker saves its files one by one, in the order a person would (transactions
    before holdings, older periods first), whether or not the page stays open. Each file is saved
    as `POST /imports/{id}/commit` with `batch` would: only if it is still ready (nothing left to
    ask, nothing already saved removed or rewritten) and does what the preview whose token
    (`seen`) the user approved said. A file that isn't is left staged and listed in the run's
    `not_saved` with the reason; so is one that isn't a staged file of the portfolio. Progress is
    `run` in `GET /imports/pending`. One run at a time per portfolio: 409 `approve_running`."""
    lock_portfolio(session, portfolio)
    session.expire_all()
    if runs.active_run(session, portfolio.id) is not None:
        raise ApiError(409, "approve_running", "the files approved before are still being saved")
    run = runs.start_run(session, portfolio.id, user.id, [(f.id, f.seen) for f in body.files])
    session.commit()
    kick(tasks, db, settings)
    return run_out(run)


@router.get("/imports/{import_id}", operation_id="getImport")
def get_import(
    import_id: Id,
    session: SessionDep,
    portfolio: PortfolioDep,
    settings: SettingsDep,
    user: UserDep,
) -> ImportOut:
    """One file: for a staged one, the stored preview (`preview_outdated` while it is being
    recomputed). What an assistant prepared or sent is previewed with the rights of whoever
    opens it: the one stored was made without an admin's, or with another person's. Similar sales
    are compared again, as their estimate is of today."""
    imp = session.get(Import, import_id)
    if imp is None or imp.portfolio_id != portfolio.id:
        raise not_found("import", import_id)
    if imp.status is ImportStatus.STAGED and (
        imp.parser_version == SALES_VERSION
        or (
            (imp.parser_version == ADDED_VERSION or is_sent(imp))
            and preview_admin(session, settings, imp, portfolio) is not user.is_admin
        )
    ):
        try:
            service = _service(session, settings, portfolio, user)
            return import_out(imp, preview=build_preview(service, imp))
        except Exception as e:  # the stored one stands
            log.error("couldn't preview a batch for who opened it (%s)", type(e).__name__)
        finally:
            session.rollback()
    return import_out(imp)


def _batch(session: Session, portfolio: Portfolio, import_id: int) -> Import:
    """A saved batch of rows that an assistant prepared."""
    imp = session.get(Import, import_id)
    if imp is None or imp.portfolio_id != portfolio.id:
        raise not_found("import", import_id)
    if (
        imp.status is not ImportStatus.COMMITTED
        or imp.parser_version not in added_answers.REMOVABLE
    ):
        raise ApiError(409, "no_rows_to_remove", f"import {import_id} isn't a saved batch")
    return imp


def _end_row_proposals(
    session: Session, imp: Import, rows: Collection[int], how: added_answers.Answer,
    other: str | None, but: Proposal | None = None,
) -> None:  # fmt: skip
    """What was proposed about a manual file's row ends with an answer about it: one that leaves it
    out answers for all it looks like. An answer that is taken back ends nothing."""
    if imp.parser_version not in FILE_VERSIONS or how is added_answers.Answer.RESET:
        return
    pair = other if how is added_answers.Answer.DIFFERENT else None
    for number in rows:
        proposals.row_answered(session, imp.portfolio_id, imp.id, number, pair, but)


@router.patch(
    "/imports/{import_id}/added",
    dependencies=[NoRebuild],
    operation_id="answerAddedRows",
    responses=_IN_RUN,
)
def answer_added_rows(
    import_id: Id,
    body: AddedPatch,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    user: WritableUserDep,
    db: DatabaseDep,
    tasks: BackgroundTasks,
) -> ImportOut:
    """Settle what a batch that an assistant prepared asks: rows, a property's values or
    similar sales to leave out, whether a row is a movement tik has, totals that don't agree, what
    is asked about the sales. And of a manual file, whether a row is one that a batch added.
    Returns the new preview.
    409 `preview_changed` when what the answer is about isn't there any more."""
    lock_portfolio(session, portfolio)
    session.expire_all()
    imp = _staged(session, portfolio, import_id)
    service = _service(session, settings, portfolio, user)
    try:
        for said in body.answers:
            how = added_answers.Answer(said.answer)
            added_answers.answer(service, imp, said.rows, how, said.other)
            _end_row_proposals(session, imp, said.rows, how, said.other)
        if body.confirm_totals is not None:
            added_answers.confirm_totals(service, imp, body.confirm_totals)
        if body.agree is not None:
            added_answers.agree(service, imp, body.agree.of, body.agree.keys)
    except PreviewChangedError as e:
        session.rollback()
        _refuse(session, service, user.id, imp, None, "preview_changed", str(e))
    except ImportError_ as e:
        session.rollback()
        raise FileApiError(422, FileCode.IMPORT_ERROR, str(e)) from None
    preview = build_preview(service, imp)
    store_preview_on(imp, preview, by=user.id)
    session.commit()
    kick_if_work(tasks, db, settings)  # the account's later batches
    return import_out(imp, preview=preview)


@router.get("/imports/{import_id}/removal", operation_id="previewRowRemoval")
def preview_row_removal(
    import_id: Id,
    session: SessionDep,
    portfolio: PortfolioDep,
    settings: SettingsDep,
    user: UserDep,
) -> RemovalOut:
    """What removing the rows of a saved batch does, to be shown before it is done."""
    imp = _batch(session, portfolio, import_id)
    service = _service(session, settings, portfolio, user)
    try:
        found = added_answers.removal(service, imp)
    except ImportError_ as e:
        raise ApiError(409, "no_rows_to_remove", str(e)) from None
    period = found.period or (None, None)
    return RemovalOut(
        rows=found.rows,
        first=found.first,
        last=found.last,
        period_from=period[0],
        period_to=period[1],
        needed_by=[
            NeedsPeriodOut(import_id=n.import_id, source=n.source, rows=n.rows)
            for n in found.needed_by
        ],
        left_elsewhere=[
            LeftElsewhereOut(
                import_id=r.import_id, source=r.source, number=r.number, day=r.day,
                action=r.action, currency=r.currency, amount=r.amount, same_as=r.same_as,
                may_add=r.may_add,
            )
            for r in found.left_elsewhere
        ],
        token=found.token,
    )  # fmt: skip


@router.post(
    "/imports/{import_id}/remove-rows",
    dependencies=[NoRebuild],
    operation_id="removeAddedRows",
    status_code=204,
)
def remove_added_rows(
    import_id: Id,
    body: RemoveRowsIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    user: WritableUserDep,
    db: DatabaseDep,
    tasks: BackgroundTasks,
) -> Response:
    """Delete the rows of a saved batch, after a backup of the database. 409 `preview_changed` when
    what that does isn't what was shown."""
    lock_portfolio(session, portfolio)
    session.expire_all()
    imp = _batch(session, portfolio, import_id)
    service = _service(session, settings, portfolio, user)
    try:
        added_answers.remove(
            service, imp, body.seen, {(row.import_id, row.number) for row in body.add_back}
        )
    except PreviewChangedError as e:
        session.rollback()
        raise ApiError(409, "preview_changed", str(e)) from None
    except ImportError_ as e:
        session.rollback()
        raise ApiError(409, "no_rows_to_remove", str(e)) from None
    session.commit()
    kick_if_work(tasks, db, settings)
    return Response(status_code=204)


def check_period(session: Session, imp: Import, end: date) -> None:
    if imp.report_kind is not ReportKind.TRANSACTIONS:
        raise ApiError(422, "not_for_this_report", "only a transactions file has a period")
    # Not in the future, unless the file itself has later rows (a trade settling in two
    # days, say): the suggested period reaches its last row.
    last_row = session.scalar(
        select(func.max(StagedTransaction.value_date)).where(StagedTransaction.import_id == imp.id)
    )
    if end > max(previews.today(), last_row or date.min):
        raise ApiError(422, "future_date", "the period ends after today and the file")


def check_as_of(imp: Import, day: date) -> None:
    if imp.report_kind is not ReportKind.HOLDINGS:
        raise ApiError(422, "not_for_this_report", "only a holdings file has a date")
    if day > previews.today():
        raise ApiError(422, "future_date", "the holdings date is in the future")


def _apply(
    session: Session, service: ImportService, portfolio: Portfolio, imp: Import, body: ImportPatch
) -> None:
    """The answers about a file: what `update_import` and an approved proposal record."""
    if body.mappings:
        service.update(imp.id, mappings=[(m.raw_action, m.description, m.type)
                                         for m in body.mappings])  # fmt: skip
    if body.account_id is not None:
        chosen = session.get(Account, body.account_id)
        if chosen is None or chosen.portfolio_id != portfolio.id:
            raise not_found("account", body.account_id)
        service.update(imp.id, account_id=chosen.id)
        # An account made for this file and no longer its own goes, as on discard.
        created = (imp.summary_json or {}).get(CREATED_ACCOUNT)
        if created is not None and created != chosen.id:
            drop_created_account(session, imp)
            summary = dict(imp.summary_json or {})
            summary.pop(CREATED_ACCOUNT)
            imp.summary_json = summary
    if body.new_account is not None:
        if imp.account_id is not None:
            raise ApiError(409, "account_set", "the import already has an account")
        new = body.new_account
        create_account(service, imp, new.display_name, new.account_kind, new.account_number)
    if body.period is not None:
        check_period(session, imp, body.period.end)
        service.update(imp.id, period=(body.period.start, body.period.end))
    if body.as_of is not None:
        check_as_of(imp, body.as_of)
        service.update(imp.id, as_of=body.as_of)
        imp.summary_json = {**(imp.summary_json or {}), "as_of_source": "user"}
    if body.row_dates:
        service.update(imp.id, row_dates={r.file_row_index: r.date for r in body.row_dates})


def _end_proposals(session: Session, imp: Import, body: ImportPatch) -> None:
    """The person answered themselves: what was proposed for the same questions ends."""
    settled = [proposals.actions_subject(imp.id)] if body.mappings else []
    for asks, given in {
        FileAsks.ACCOUNT: body.account_id is not None or body.new_account is not None,
        FileAsks.PERIOD: body.period is not None,
        FileAsks.DATE: body.as_of is not None,
        FileAsks.ROW_DATES: bool(body.row_dates),
    }.items():
        if given:
            settled.append(proposals.file_subject(imp.id, asks))
    for subject in settled:
        proposals.answered(session, imp.portfolio_id, subject)


@router.patch(
    "/imports/{import_id}",
    dependencies=[NoRebuild],
    operation_id="updateImport",
    responses=_IN_RUN,
)
def update_import(
    import_id: Id,
    body: ImportPatch,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    user: WritableUserDep,
    db: DatabaseDep,
    tasks: BackgroundTasks,
) -> ImportOut:
    """Settle what's left: map unknown actions, choose or create the account, set the period,
    the holdings date or the dates of estimated rows. Returns the new preview."""
    lock_portfolio(session, portfolio)  # the worker saves under it: what is checked stays so
    session.expire_all()
    imp = _staged(session, portfolio, import_id)
    if body.account_id is not None and body.new_account is not None:
        raise ApiError(422, "account_conflict", "give account_id or new_account, not both")
    service = _service(session, settings, portfolio, user)
    try:
        _apply(session, service, portfolio, imp, body)
        _end_proposals(session, imp, body)
    except ImportError_ as e:
        session.rollback()
        raise FileApiError(422, FileCode.IMPORT_ERROR, str(e)) from None
    except ParseError as e:  # the file, re-read with the new mappings, breaks a check
        session.rollback()
        try:
            again = ReportFile(imp.file_name, service.raw.get(imp.raw_path))
        except Exception:  # the raw file is gone: the location and the codes still count
            record_error(session, kind=ErrorKind.IMPORT_PARSE, stage="reread", exc=e,
                         user_id=user.id, portfolio_id=portfolio.id)  # fmt: skip
        else:
            file_failed(session, settings, user.id, portfolio.id, again, e, keep=False,
                        stage="reread", imp=imp)  # fmt: skip
        raise FileApiError(422, FileCode.PARSE_ERROR, str(e)) from None
    except ApiError:
        session.rollback()
        raise
    preview = build_preview(service, imp)  # the answer's own preview, stored with it
    store_preview_on(imp, preview, by=user.id)
    session.commit()
    kick_if_work(tasks, db, settings)  # a new account or mapping changes other files' previews
    return import_out(imp, preview=preview)


def answer_actions(
    session: Session, settings: Settings, portfolio: Portfolio, user: User, import_id: int,
    types: list[tuple[str, str | None, TransactionType]],
) -> None:  # fmt: skip
    """What `update_import` does with an answer about a file's unknown actions, for one that an
    assistant proposed and a manager approved. Doesn't commit; the caller holds the portfolio."""
    imp = _staged(session, portfolio, import_id)
    service = _service(session, settings, portfolio, user)
    service.update(imp.id, mappings=types)
    store_preview_on(imp, build_preview(service, imp), by=user.id)


def answer_file(
    session: Session, settings: Settings, portfolio: Portfolio, user: User, import_id: int,
    answer: ImportPatch,
) -> None:  # fmt: skip
    """The same for its account, its period, its day and its rows' dates."""
    imp = _staged(session, portfolio, import_id)
    service = _service(session, settings, portfolio, user)
    _apply(session, service, portfolio, imp, answer)
    store_preview_on(imp, build_preview(service, imp), by=user.id)


def answer_file_row(
    session: Session, settings: Settings, portfolio: Portfolio, user: User, import_id: int,
    number: int, other: str, p: Proposal,
) -> None:  # fmt: skip
    """The same for whether a manual file's row is the added row `other`, as `p` says."""
    imp = _staged(session, portfolio, import_id)
    service = _service(session, settings, portfolio, user)
    how = added_answers.Answer(p.answer["answer"])
    added_answers.answer(service, imp, [number], how, other)
    _end_row_proposals(session, imp, [number], how, other, but=p)
    store_preview_on(imp, build_preview(service, imp), by=user.id)


def _refuse(
    session: Session,
    service: ImportService,
    user_id: int | None,
    imp: Import,
    preview: Preview | None,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> NoReturn:
    """Refuse a commit because of what the live preview says: first keep that preview on the file
    (the page reads the stored one, which was out of date, and would otherwise get the same
    refusal every time), then answer 409."""
    try:
        store_preview_on(imp, build_preview(service, imp, preview), by=user_id)
        session.commit()
    except Exception as e:  # the refusal stands: type only, the preview is recomputed later
        session.rollback()
        log.error("couldn't keep the preview a refused commit saw (%s)", type(e).__name__)
    raise ApiError(409, code, message, details)


@router.post(
    "/imports/{import_id}/commit",
    dependencies=[NoRebuild],
    operation_id="commitImport",
    responses=_IN_RUN,
)
def commit_import(
    import_id: Id,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    user: WritableUserDep,
    db: DatabaseDep,
    tasks: BackgroundTasks,
    body: CommitIn | None = None,
) -> ImportOut:
    """Apply the import (window replacement, after a backup of the database). It is previewed
    again here, whatever is stored on it, and with `batch` saved only if still ready and as
    approved: files saved just before it may have changed what it does. Committing marks the
    previews of the account's other staged files (and of those with no account) due: the
    worker recomputes them once the queue is empty."""
    # One commit at a time in a portfolio, so what is checked here is what is written (two tabs,
    # or a request the browser gave up on that is still running).
    lock_portfolio(session, portfolio)
    session.expire_all()
    imp = _staged(session, portfolio, import_id)
    service = _service(session, settings, portfolio, user)
    preview = previewed(service, imp)
    if preview.blockers:
        _refuse(session, service, user.id, imp, preview, "import_blocked",
                "; ".join(preview.blockers), {"blockers": preview.blockers})  # fmt: skip
    if preview.diff is not None and preview.diff.warning and not (body and body.confirm_removals):
        d = preview.diff
        _refuse(
            session, service, user.id, imp, preview, "confirm_removals",
            f"{len(d.removed) + len(d.changed)} of {d.existing_in_window} existing rows would be "
            "removed or rewritten",
            {"removed": len(d.removed), "changed": len(d.changed),
             "existing_in_window": d.existing_in_window},
        )  # fmt: skip
    batch = body.batch if body else None
    if batch is not None and (left := not_ready(imp, preview)) is not None:
        _refuse(session, service, user.id, imp, preview, *left)
    seen = (body and body.seen) or ""
    # Rows of an assistant's are left out and kept on the page, maybe in another tab meanwhile. So
    # are a manual file's that look like them.
    answered = preview.added or (preview.check is not None and preview.check.rows)
    shown = batch is not None or (answered and seen)
    if shown and not preview.still_as_seen(seen):
        _refuse(session, service, user.id, imp, preview, "preview_changed",
                "it no longer does what its preview said")  # fmt: skip
    try:
        service.commit(imp.id, backup=batch != "next", seen=seen)
    except PreviewChangedError as e:
        session.rollback()
        _refuse(session, service, user.id, imp, None, "preview_changed", str(e))
    except ReplacedError as e:
        session.rollback()  # the import stays staged, for the portfolio to discard
        raise ApiError(409, "replaced_since_staged", str(e)) from None
    except ImportError_ as e:
        session.rollback()  # nothing of the commit is written; the import stays staged
        raise ApiError(409, "import_blocked", str(e)) from None
    except Exception as e:
        session.rollback()
        record_error(session, kind=ErrorKind.IMPORT_COMMIT, stage="commit", exc=e,
                     user_id=user.id, portfolio_id=portfolio.id,
                     institution=imp.institution.value if imp.institution else None,
                     report_kind=imp.report_kind.value if imp.report_kind else None)  # fmt: skip
        mark_logged(e)  # the 500 handler must not count it again
        raise
    session.commit()
    kick_if_work(tasks, db, settings)
    return import_out(imp)


@router.delete(
    "/imports/{import_id}",
    dependencies=[NoRebuild],
    operation_id="discardImport",
    status_code=204,
    responses=_IN_RUN,
)
def discard_import(
    import_id: Id,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    user: WritableUserDep,
    db: DatabaseDep,
    tasks: BackgroundTasks,
) -> Response:
    """Discard a staged file; or a queued one no worker has taken yet, or a failed one (its
    notice): the raw copy of those goes unless another import of the same bytes needs it. A
    file being read now is 409 `import_busy`: try again in a moment."""
    imp = session.get(Import, import_id)
    if imp is None or imp.portfolio_id != portfolio.id:
        raise not_found("import", import_id)
    service = _service(session, settings, portfolio, user)
    if imp.status is ImportStatus.STAGED:
        # The worker saves under the portfolio's lock: read again inside it what is checked here.
        lock_portfolio(session, portfolio)
        session.expire_all()
        if imp.status is not ImportStatus.STAGED:
            session.rollback()
            raise ApiError(409, "import_not_staged", f"import {import_id} is {imp.status.value}")
        _not_in_run(imp)
        _discard(service, imp)
        session.commit()
        kick_if_work(tasks, db, settings)  # a dropped account changes the others' questions
        return Response(status_code=204)
    if imp.status in (ImportStatus.QUEUED, ImportStatus.FAILED) and service.discard_unread(imp.id):
        session.commit()
        service.release_raw(imp.id)
        return Response(status_code=204)
    session.rollback()
    session.refresh(imp)  # a worker may have taken it just now
    if imp.status is ImportStatus.PROCESSING:
        raise ApiError(409, "import_busy", f"import {import_id} is being read; try again")
    raise ApiError(409, "import_not_staged", f"import {import_id} is {imp.status.value}")
