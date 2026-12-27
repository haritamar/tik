"""What the import flow shows about a file, and how a file's failure is told: shared by the
upload routes, the queue's worker (`tik.api.import_queue`) and a fetch.

The preview of a staged file is computed here (`build_preview`) and stored on its row; reading an
import (`import_out`) only reads what was stored."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.api.errors import ApiError, ErrorOut, FileApiError, FileErrorOut
from tik.api.schemas import (
    AccountQuestionOut,
    AddedBatchOut,
    AddedFigureOut,
    AddedLoanOut,
    AddedMortgageOut,
    AddedRowOut,
    AddedSaleOut,
    AddedSalesOut,
    AddedValueOut,
    AddedValuesOut,
    AlikeOut,
    AlreadyThereOut,
    CandidateOut,
    ChangedRowOut,
    ComparisonOut,
    DiffOut,
    EstimatedRowOut,
    FileRowOut,
    ImportNotSavedOut,
    ImportOut,
    ImportRunOut,
    PreviewOut,
    RowOut,
    SentByOut,
    StatedTotalOut,
    UnknownActionOut,
    note_out,
)
from tik.config import Settings
from tik.db.base import ValueTooLong
from tik.db.enums import ErrorKind, ImportStatus, ReportKind
from tik.db.models import ErrorLog, Import, ImportRun
from tik.errorlog import classify_import_failure, record_error, release_file
from tik.file_codes import FileCode
from tik.importers.added_values import BATCH_VERSIONS
from tik.importers.base import ParseError, ReportFile, StatedFigure, UnreadReportError
from tik.importers.detect import SpreadsheetTooLargeError, UnrecognizedFormatError
from tik.importers.kraken import LOCAL_TZ
from tik.importers.manual import CORRECTION_ACTION, MANUAL_PREFIX
from tik.importers.workbook import WorkbookError
from tik.ingest import added_checks, added_rows
from tik.ingest.assign import Decision, decide, default_name, may_create, needs_kind
from tik.ingest.fingerprint import RowIdentity
from tik.ingest.raw_store import UNREADABLE_DAYS, sha256_hex, unreadable_store
from tik.ingest.runs import not_ready
from tik.ingest.staging import (
    FETCHED,
    AlreadyImportedError,
    AlreadyWaitingError,
    ImportError_,
    ImportService,
    Preview,
    RowsDontFitError,
)
from tik.notes import Note
from tik.reconcile.followups import account_label

log = logging.getLogger(__name__)

SHOWN_ROWS = 50


def file_failed(
    session: Session,
    settings: Settings,
    user_id: int | None,
    portfolio_id: int,
    file: ReportFile | None,
    exc: BaseException,
    *,
    keep: bool = True,
    stage: str | None = None,
    imp: Import | None = None,
) -> dict[str, Any]:
    """Record a file tik couldn't read and keep it (unless it already is kept): a capture that
    fails never changes the answer. Locally the file goes to the raw store for good. Hosted it
    goes under `unreadable/`, which the bucket empties after 30 days; the details returned then
    (`error_id`, `kept_days`) let the Data page ask once whether to keep it. A user who already
    declined for this same failure is not asked again and the file is not kept. `file` None: the
    bytes aren't at hand (the raw copy couldn't be read), so only the failure is recorded."""
    found = classify_import_failure(exc) or (ErrorKind.IMPORT_PARSE, "parse")
    hosted = bool(settings.raw_bucket)
    keeping = keep and file is not None
    error_id = record_error(
        session,
        kind=found[0],
        stage=stage or found[1],
        exc=exc,
        user_id=user_id,
        portfolio_id=portfolio_id,
        file=file,
        store=unreadable_store(settings) if keeping else None,
        institution=imp.institution.value if imp and imp.institution else None,
        report_kind=imp.report_kind.value if imp and imp.report_kind else None,
    )
    if not (hosted and keeping and error_id is not None and file is not None):
        return {}
    try:
        row = session.scalar(
            select(ErrorLog)
            .where(ErrorLog.id == error_id)
            .execution_options(populate_existing=True)
        )
        if row is None:
            return {}
        if row.file_sha256 is None:  # declined before: the file just kept goes again
            release_file(
                session, unreadable_store(settings), row, forget=False, sha=sha256_hex(file.data)
            )
            session.commit()
            return {}
        return {"error_id": error_id, "kept_days": UNREADABLE_DAYS}
    except Exception as failure:  # the user's answer never depends on this
        log.warning("couldn't check a kept file (%s)", type(failure).__name__)
        return {}


def _row(identity: RowIdentity) -> RowOut:
    return RowOut(value_date=identity.value_date, type=identity.type,
                  raw_action=identity.raw_action, security_key=identity.security_key or None,
                  quantity=identity.quantity, amount_ccy=identity.amount_ccy,
                  currency=identity.currency, property_item=identity.property_item,
                  outside_cash=identity.outside_cash)  # fmt: skip


def question(service: ImportService, imp: Import, preview: Preview) -> AccountQuestionOut | None:
    if preview.account_id is not None:
        return None
    plan = decide(service, imp.id, preview)
    candidates = [
        CandidateOut(
            account_id=a.id, label=account_label(service.session, a), score=plan.scores.get(a.id)
        )
        for a in plan.candidates
    ]
    # A confident match that appeared after upload (another file committed since) is still
    # the portfolio's to confirm here: nothing changes an import between requests.
    decision: Literal["confirm", "choose", "create"] = (
        "confirm" if plan.decision is Decision.ASSIGN else plan.decision.value  # type: ignore[assignment]
    )
    return AccountQuestionOut(
        decision=decision,
        suggested_account_id=plan.match.account_id if plan.match else None,
        candidates=candidates,
        needs_kind=needs_kind(preview.institution),
        may_create=may_create(imp),
        default_name=default_name(preview.institution, None, preview.account_name),
        number=(imp.summary_json or {}).get("external_account_no")
        if plan.decision is Decision.CHOOSE
        and not (imp.parser_version or "").startswith(MANUAL_PREFIX)
        else None,
    )


def previewed(service: ImportService, imp: Import) -> Preview:
    """The service's preview; a file whose rows don't fit its account or period (another
    account has them since, or the period set is too short) still has one, with that as its
    conflict, so it can be seen, its period widened, or discarded."""
    try:
        return service.preview(imp.id)
    except ImportError_ as e:
        assert imp.institution is not None and imp.report_kind is not None
        period = (imp.period_from, imp.period_to)
        return Preview(
            import_id=imp.id,
            institution=imp.institution,
            report_kind=imp.report_kind,
            account_id=imp.account_id,
            period=(period[0], period[1]) if period[0] and period[1] else None,
            as_of=imp.as_of,
            unknown_actions=e.unknown if isinstance(e, RowsDontFitError) else [],
            warnings=[],
            conflicts=[
                e.note if isinstance(e, RowsDontFitError) else Note("rows_dont_fit", str(e))
            ],
            added=imp.parser_version in BATCH_VERSIONS,
        )


def _alike(of: added_checks.Alike) -> AlikeOut:
    return AlikeOut(
        key=of.key, where=of.where.value, source=of.source, number=of.number, day=of.day,
        type=of.type, raw_action=of.raw_action, security=of.security, quantity=of.quantity,
        amount=of.amount, currency=of.currency, property_item=of.property_item,
    )  # fmt: skip


def _file_rows(preview: Preview) -> list[FileRowOut]:
    check = preview.check or added_checks.BatchCheck()
    return [
        FileRowOut(
            number=number, row=_alike(row),
            alike=[_alike(a) for a in check.rows[number].alike],
            different=[_alike(a) for a in check.rows[number].different],
            same_as=None if (same := check.rows[number].same) is None else _alike(same),
            same_gone=check.rows[number].same_gone,
        )
        for number, row in check.of_file.items()
    ]  # fmt: skip


def _sent_day(text: str | None) -> date | None:
    try:
        return date.fromisoformat(text or "")
    except ValueError:
        return None


def _added(imp: Import, preview: Preview) -> AddedBatchOut | None:
    """What a batch of added rows says, and what is asked of a person about it."""
    batch, check = preview.batch, preview.check or added_checks.BatchCheck()
    if batch is None:
        return None
    summary = imp.summary_json or {}
    left_out = set(added_rows.answers(imp).get(added_rows.LEFT_OUT) or ())
    kinds = {
        k.item.file_row_index: "correction"
        if k.item.raw_action.startswith(CORRECTION_ACTION)
        else "history"
        for k in (preview.diff.added if preview.diff else [])
    }
    rows = []
    for row in batch.sent:
        said, found = row.cells.get, check.rows.get(row.number) or added_checks.RowCheck(row.number)
        rows.append(
            AddedRowOut(
                number=row.number, day=_sent_day(said("date")), action=said("action"),
                security=said("security"), name=said("name"), quantity=said("quantity"),
                price=said("price"), amount=said("amount"), currency=said("currency"),
                fee=said("fee"), tax=said("tax"), through=said("through"), note=said("note"),
                source_text=row.source_text, unclear=list(row.unclear),
                left_out=row.number in left_out,
                counts_as=kinds.get(row.number),
                alike=[_alike(a) for a in found.alike],
                different=[_alike(a) for a in found.different],
                same_as=None if found.same is None else _alike(found.same),
                same_gone=found.same_gone,
            )
        )  # fmt: skip
    return AddedBatchOut(
        assistant=summary.get(added_rows.ASSISTANT),
        source=batch.source,
        document_from=batch.period[0] if batch.period else None,
        document_to=batch.period[1] if batch.period else None,
        rows_seen=batch.rows_seen,
        rows_sent=len(batch.sent),
        rows_left_out=len(left_out),
        rows=rows,
        totals=[
            StatedTotalOut(
                what=t.what, currency=t.currency, stated=t.stated, found=t.found, differs=t.differs
            )
            for t in check.totals
        ],
        totals_key=check.digest if check.differences else None,
        totals_confirmed=check.totals_confirmed,
    )


def _values(imp: Import, preview: Preview) -> AddedValuesOut | None:
    """What a batch of a property's values says, and what each is asked about."""
    found = preview.values
    if found is None:
        return None
    rows = []
    for v in found.batch.values:
        there = found.there.get(v.number)
        rows.append(
            AddedValueOut(
                number=v.number, day=v.day, month_only=v.month_only, kind=v.kind,
                currency=v.currency, amount=v.amount, source_text=v.source_text,
                unclear=list(v.unclear), left_out=v.number in found.left_out,
                there=None if there is None else AlreadyThereOut(
                    amount=there.amount, month_only=there.month_only, number=there.number
                ),
            )
        )  # fmt: skip
    return AddedValuesOut(
        assistant=(imp.summary_json or {}).get(added_rows.ASSISTANT),
        source=found.batch.source,
        values=rows,
    )


def _sales(imp: Import, preview: Preview) -> AddedSalesOut | None:
    """What a batch of similar homes' sales says, and the estimate that tik makes of it."""
    found = preview.sales
    if found is None:
        return None
    return AddedSalesOut(
        assistant=(imp.summary_json or {}).get(added_rows.ASSISTANT),
        source=found.batch.source,
        currency=found.batch.currency,
        area_sqm=found.area_sqm,
        land_parcel=found.land_parcel,
        sales=[
            AddedSaleOut(
                number=s.number, day=s.day, area_sqm=s.area_sqm, price=s.price, share=s.share,
                rooms=s.rooms, floor=s.floor, built=s.built, kind=s.kind, land_parcel=s.land_parcel,
                source_text=s.source_text, unclear=list(s.unclear),
                left_out=s.number in found.left_out,
            )
            for s in found.batch.sales
        ],
        counted=list(found.counted),
        comparison=None if found.comparison is None else ComparisonOut.of(found.comparison),
        asked_of=found.asked_of,
        agreed=sorted(found.agreed),
    )  # fmt: skip


def _mortgage(imp: Import, preview: Preview) -> AddedMortgageOut | None:
    """What a mortgage's document that an assistant prepared says."""
    said = preview.mortgage
    if said is None:
        return None

    def figures(of: tuple[StatedFigure, ...]) -> list[AddedFigureOut]:
        return [
            AddedFigureOut(
                name=f.name, amount=f.amount, source_text=f.source_text, unclear=f.unclear
            )
            for f in of
        ]

    return AddedMortgageOut(
        assistant=(imp.summary_json or {}).get(added_rows.ASSISTANT),
        source=said.source,
        year=said.year,
        loans=[AddedLoanOut(number=n, figures=figures(of)) for n, of in said.loans],
        month=said.month,
        bank_account=said.bank_account,
        figures=figures(said.figures),
    )


def build_preview(
    service: ImportService, imp: Import, preview: Preview | None = None
) -> PreviewOut:
    """The preview for the API: of `preview` when the caller has just computed it."""
    if preview is None:
        preview = previewed(service, imp)
    diff = None
    if preview.diff is not None:
        d = preview.diff
        diff = DiffOut(
            added=len(d.added), removed=len(d.removed), changed=len(d.changed),
            refreshed=len(d.refreshed), unchanged=len(d.unchanged),
            existing_in_window=d.existing_in_window, warning=d.warning,
            added_rows=[_row(k.identity) for k in d.added[:SHOWN_ROWS]],
            removed_rows=[_row(k.identity) for k in d.removed[:SHOWN_ROWS]],
            changed_rows=[ChangedRowOut(old=_row(o.identity), new=_row(n.identity))
                          for o, n in d.changed[:SHOWN_ROWS]],
        )  # fmt: skip
    return PreviewOut(
        account_question=question(service, imp, preview),
        unknown_actions=[
            UnknownActionOut(raw_action=a, description=d) for a, d in preview.unknown_actions
        ],
        estimated_rows=[
            EstimatedRowOut(
                file_row_index=e.file_row_index,
                raw_action=e.raw_action,
                amount=e.amount,
                within_from=e.within[0],
                within_to=e.within[1],
                estimated_date=e.day,
                basis=e.basis,
            )
            for e in preview.estimated
        ],
        warnings=[note_out(w) for w in preview.warnings],
        conflicts=[note_out(c) for c in preview.conflicts],
        blockers=preview.blockers,
        diff=diff,
        holdings_new=preview.holdings_new,
        holdings_replaced=preview.holdings_replaced,
        ready=not_ready(imp, preview) is None,
        token=preview.token,
        file_rows=_file_rows(preview),
        added=_added(imp, preview),
        values=_values(imp, preview),
        sales=_sales(imp, preview),
        mortgage=_mortgage(imp, preview),
    )


ROW_LISTS = ("added_rows", "removed_rows", "changed_rows")


def _without_rows(stored: Any) -> Any:
    """A stored preview with its diff's row lists, and a batch's rows, emptied (the counts stay)."""
    if isinstance(stored, dict) and isinstance(stored.get("added"), dict):
        stored = {**stored, "added": {**stored["added"], "rows": []}}
    if not isinstance(stored, dict) or not isinstance(stored.get("diff"), dict):
        return stored
    return {**stored, "diff": {**stored["diff"], **{name: [] for name in ROW_LISTS}}}


def stored_preview(imp: Import, *, rows: bool = True) -> PreviewOut | None:
    """The preview stored on a staged file, or None: none stored yet, or one an older release
    stored that this one can't read (it is recomputed, as one that is missing). `rows=False`
    leaves the diff's rows out (each list up to `SHOWN_ROWS`), unread: a list of every staged
    file sends and validates only what its cards show (old#514)."""
    if imp.status is not ImportStatus.STAGED or imp.preview_json is None:
        return None
    try:
        return PreviewOut.model_validate(
            imp.preview_json if rows else _without_rows(imp.preview_json)
        )
    except ValidationError:
        return None


def preview_outdated(imp: Import, stored: PreviewOut | None) -> bool:
    """Whether a staged file's stored preview (`stored`, as `stored_preview` read it) is
    missing or marked for recomputing."""
    return imp.status is ImportStatus.STAGED and (imp.preview_due is not None or stored is None)


def failure_of(imp: Import) -> ErrorOut | None:
    """Why a failed file failed, as it was told when it failed."""
    if imp.status is not ImportStatus.FAILED or imp.error_json is None:
        return None
    try:
        return ErrorOut.model_validate(imp.error_json)
    except ValidationError:
        return FileErrorOut(
            code=FileCode.INTERNAL_ERROR, message=f"{imp.file_name}: something went wrong"
        )


def import_out(
    imp: Import,
    *,
    with_preview: bool = True,
    rows: bool = True,
    preview: PreviewOut | None = None,
) -> ImportOut:
    """An import for the API. A staged file's preview is the one stored on it (never computed
    here), or `preview` when the caller has just computed it; `with_preview=False` leaves it out
    (the history), `rows=False` leaves out its diff's rows (`GET /imports/pending`)."""
    summary: dict[str, Any] = imp.summary_json or {}
    staged = with_preview and imp.status is ImportStatus.STAGED
    stored = stored_preview(imp, rows=rows and with_preview) if preview is None else None
    return ImportOut(
        id=imp.id,
        file_name=imp.file_name,
        institution=imp.institution,
        report_kind=imp.report_kind,
        status=imp.status,
        imported_at=imp.imported_at,
        account_id=imp.account_id,
        period_from=imp.period_from,
        period_to=imp.period_to,
        period_source=summary.get("period_source"),
        period_basis=summary.get("period_basis"),
        as_of=imp.as_of,
        as_of_source=summary.get("as_of_source"),
        rows=summary.get("rows"),
        preview=(preview or stored) if staged else None,
        preview_outdated=preview_outdated(imp, stored) if preview is None else False,
        error=failure_of(imp),
        in_run=imp.commit_run_id is not None,
        sent_by=SentByOut(
            assistant=summary.get(added_rows.ASSISTANT), fetched=bool(summary.get(FETCHED))
        )
        if added_rows.is_sent(imp)
        else None,
    )


def run_out(run: ImportRun) -> ImportRunOut:
    return ImportRunOut(
        id=run.id,
        count=run.count,
        saved=run.saved,
        not_saved=[ImportNotSavedOut(**n) for n in run.not_saved],
        finished=run.finished_at is not None,
        created_at=run.created_at,
        finished_at=run.finished_at,
    )


def unchecked_preview(imp: Import) -> PreviewOut:
    """The preview of a staged file whose own could not be computed (which it will not be, if it
    is tried again): not ready, with that as its conflict, so it is seen and can be discarded,
    and not due again until something marks it."""
    return PreviewOut(
        account_question=None,
        unknown_actions=[],
        estimated_rows=[],
        warnings=[],
        conflicts=[
            note_out(
                Note("preview_failed", f"{imp.file_name}: tik couldn't check what saving it does")
            )
        ],
        blockers=[],
        diff=None,
        holdings_new=0,
        holdings_replaced=0,
        ready=False,
        token="",
    )


# In summary_json: the user whose rights computed the stored preview (None: no one's, as a fetch
# stages), so the worker recomputes it with the same rights (`import_queue.preview_admin`).
PREVIEW_BY = "preview_by"


def store_preview_on(imp: Import, preview: PreviewOut, *, by: int | None) -> None:
    """Keep a preview just computed for a staged file on its row (the caller commits). `by`: the
    user whose rights computed it (an admin's sees warnings a member's doesn't)."""
    imp.preview_json = preview.model_dump(mode="json")
    imp.preview_due = None
    imp.summary_json = {**(imp.summary_json or {}), PREVIEW_BY: by}


def failure_error(
    session: Session,
    settings: Settings,
    user_id: int | None,
    portfolio_id: int,
    name: str,
    file: ReportFile | None,
    exc: Exception,
    imp: Import | None = None,
) -> FileErrorOut:
    """The error a file's failure becomes: the codes the upload has always given, with its
    error log entry and kept-file details where the failure is tik's to look at. The caller has
    rolled back what the file was staging."""
    if isinstance(exc, AlreadyImportedError):
        code = FileCode.ALREADY_IMPORTED_RESTORED if exc.restored else FileCode.ALREADY_IMPORTED
        return FileErrorOut(code=code, message=str(exc))
    if isinstance(exc, AlreadyWaitingError):
        return FileErrorOut(code=FileCode.ALREADY_WAITING, message=str(exc))
    if isinstance(exc, SpreadsheetTooLargeError):  # nothing of tik's to look at: the file is huge
        return FileErrorOut(code=FileCode.SPREADSHEET_TOO_LARGE, message=str(exc))
    if isinstance(exc, (UnrecognizedFormatError, WorkbookError)):
        details = file_failed(session, settings, user_id, portfolio_id, file, exc, imp=imp)
        return FileErrorOut(code=FileCode.UNRECOGNIZED_FILE, message=str(exc), details=details)
    if isinstance(exc, UnreadReportError):  # expected, by design: nothing to log
        return FileErrorOut(code=exc.code, message=str(exc))
    if isinstance(exc, ParseError):
        details = file_failed(session, settings, user_id, portfolio_id, file, exc, imp=imp)
        return FileErrorOut(code=FileCode.PARSE_ERROR, message=str(exc), details=details)
    if isinstance(exc, ImportError_):
        return FileErrorOut(code=FileCode.IMPORT_ERROR, message=str(exc))
    if isinstance(exc, ValueTooLong):  # a value in the report no column may hold
        return FileErrorOut(
            code=FileCode.VALUE_TOO_LONG, message=f"{name}: {exc}", details={"field": exc.column}
        )
    # One bad file must not stop the others. The traceback where there is one (a file failed for
    # killing its worker each time has none: it was never raised).
    log.error(
        "unexpected error staging an upload (%s)",
        type(exc).__name__,
        exc_info=exc if exc.__traceback__ is not None else None,
    )
    details = file_failed(session, settings, user_id, portfolio_id, file, exc, imp=imp)
    return FileErrorOut(
        code=FileCode.INTERNAL_ERROR, message=f"{name}: something went wrong", details=details
    )


def create_account(
    service: ImportService, imp: Import, name: str | None, kind: Any, number: str | None
) -> None:
    assert imp.institution is not None
    if not may_create(imp):
        raise FileApiError(
            409, FileCode.PROPERTY_NOT_ADDED, "add the property first: a file can't make one"
        )
    if needs_kind(imp.institution) and kind is None:
        raise ApiError(422, "account_kind_required", "choose the account kind")
    service.create_account(
        imp.id,
        name or default_name(imp.institution, kind, (imp.summary_json or {}).get("account_name")),
        kind,
        number,
    )


def today() -> date:
    """Today where the portfolio is: the holdings dates' reference."""
    return datetime.now(LOCAL_TZ).date()


def auto_steps(service: ImportService, imp: Import, file: ReportFile) -> None:
    """What `tik import` does without asking."""
    preview = service.preview(imp.id)
    assert imp.institution is not None
    if preview.account_id is None:
        plan = decide(service, imp.id, preview)
        if plan.decision is Decision.ASSIGN:
            assert plan.match is not None
            service.update(imp.id, account_id=plan.match.account_id)
        elif plan.decision is Decision.CREATE and not needs_kind(imp.institution):
            create_account(service, imp, None, None, None)
    if imp.report_kind is ReportKind.HOLDINGS and imp.as_of is not None:
        imp.summary_json = {**(imp.summary_json or {}), "as_of_source": "report"}
    elif imp.report_kind is ReportKind.HOLDINGS:
        now = today()
        own = file.own_date(LOCAL_TZ) or now
        if own <= now:
            service.update(imp.id, as_of=own)
            imp.summary_json = {**(imp.summary_json or {}), "as_of_source": "file"}
