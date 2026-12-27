"""The upload queue's database side (old#502): which staged previews are out of date, claiming the
next queued file, putting back one a dead worker held, and releasing the raw copy of a file that
isn't imported. The worker that uses them is `tik.api.import_queue`; nothing here parses a file.

An uploaded file is an `imports` row from the start: `queued` (waiting), `processing` (a worker
has it), then `staged` with its preview stored in `preview_json`, or `failed` with its reason in
`error_json`. A staged row's preview is recomputed only when `preview_due` is set, which is done
here when an input of it changed (`mark_previews_due`)."""

from __future__ import annotations

import contextlib
from collections.abc import Collection, Iterable
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, Text, and_, cast, or_, select, update
from sqlalchemy.orm import Session

from tik.db.enums import FeedbackStatus, ImportStatus, Institution
from tik.db.models import ErrorLog, Import, ImportRun
from tik.ingest.raw_store import RawStore
from tik.marketdata.geocode import has_waiting

SHA_LENGTH = 64
# A preview marked due is recomputed once its mark is this old: a run of commits (approving many
# files) keeps marking the same previews, and each is recomputed once after the run, not once per
# commit. A preview that was never stored is not made to wait.
SETTLE = timedelta(seconds=3)
ATTEMPTS = "attempts"  # in summary_json: how many times a worker died holding the file
PROCESSING_TIMEOUT = timedelta(minutes=15)  # a worker that holds a file longer is taken to be dead
# Statuses whose raw file is still wanted: a failed or discarded file's copy goes unless one of
# these shares its key (same bytes and extension).
RAW_KEPT_BY = (
    ImportStatus.QUEUED,
    ImportStatus.PROCESSING,
    ImportStatus.STAGED,
    ImportStatus.COMMITTED,
)


# The codes of what a preview says because of the portfolio's reports in any account.
OTHER_ACCOUNTS_NOTES = (
    "currency_conflict",
    "currencies_joined",
    "dividends_move",
    "mortgage_loan_elsewhere",
)
# The codes of what a preview says because no exchange rate is stored for a day it needs.
NO_RATE_NOTES = ("property_costs_replaced_no_rate",)


def mark_previews_due(
    session: Session,
    portfolio_id: int,
    *,
    accounts: Iterable[int] = (),
    accountless: bool = False,
    institution: Institution | None = None,
    other_accounts: bool = False,
    imports: Collection[int] = (),
    except_id: int | None = None,
) -> int:
    """Say that the stored preview of the portfolio's staged files changed inputs: the ones of
    these accounts, the ones with no account (their account question reads every account), the
    ones of this institution, with `other_accounts` the ones whose preview says what a report of
    any account may have changed (a currency another one states, dividends that move, a loan on
    two properties), and `imports` by id.
    `except_id`: the file the change was made through, whose own preview the caller recomputes.
    Only staged rows (a queued one has no preview yet) of this portfolio: other portfolios'
    commits are not tracked, and the commit previews again. The count of rows marked."""
    wanted: list[ColumnElement[bool]] = []
    ids = list(accounts)
    if ids:
        wanted.append(Import.account_id.in_(ids))
    if imports:
        wanted.append(Import.id.in_(imports))
    if accountless:
        wanted.append(Import.account_id.is_(None))
    if institution is not None:
        wanted.append(Import.institution == institution)
    if other_accounts:
        stored = cast(Import.preview_json, Text)
        wanted += [stored.contains(code) for code in OTHER_ACCOUNTS_NOTES]
    if not wanted:
        return 0
    query = update(Import).where(
        Import.portfolio_id == portfolio_id, Import.status == ImportStatus.STAGED, or_(*wanted)
    )
    if except_id is not None:
        query = query.where(Import.id != except_id)
    result = session.execute(
        query.values(preview_due=datetime.now(UTC)).execution_options(synchronize_session="fetch")
    )
    return int(result.rowcount)  # type: ignore[attr-defined]


def mark_no_rate_previews_due(session: Session) -> int:
    """The staged files, in every portfolio (rates are shared), whose preview says that an exchange
    rate is missing: new ones were stored. In the caller's transaction, so that the mark and the
    rates are seen together. The count of rows marked."""
    stored = cast(Import.preview_json, Text)
    result = session.execute(
        update(Import)
        .where(
            Import.status == ImportStatus.STAGED,
            or_(*(stored.contains(code) for code in NO_RATE_NOTES)),
        )
        .values(preview_due=datetime.now(UTC))
        .execution_options(synchronize_session="fetch")
    )
    return int(result.rowcount)  # type: ignore[attr-defined]


def mark_all_previews_due(session: Session) -> int:
    """Every staged file's preview, in every portfolio (after a rebuild, which re-reads what the
    previews were computed from)."""
    result = session.execute(
        update(Import)
        .where(Import.status == ImportStatus.STAGED)
        .values(preview_due=datetime.now(UTC))
        .execution_options(synchronize_session="fetch")
    )
    return int(result.rowcount)  # type: ignore[attr-defined]


def requeue_stale(
    session: Session, now: datetime | None = None, *, everything: bool = False
) -> int:
    """Put back the files a worker that died was holding (`processing` for longer than the
    timeout, or every one when `everything`: at a local app start, when no worker survives).
    Each is counted as an attempt (`ATTEMPTS`): a worker died holding it. A worker that ends
    on its own (nothing left) or stops between files (`tik.api.import_queue.stop_threads`) holds
    none, so such a restart costs a file nothing. The count put back."""
    now = now or datetime.now(UTC)
    count = requeue_held(session, None if everything else now - PROCESSING_TIMEOUT)
    session.commit()
    return count


def requeue_held(session: Session, before: datetime | None = None) -> int:
    """`requeue_stale` in the caller's transaction (not committed): the files taken before then,
    or every one. The caller knows that no worker that lives holds them. One whose row is locked is
    left for the next look (Postgres): its worker lives after all, or its connection hasn't been
    dropped yet, and waiting for it here would hold up every job."""
    held = select(Import.id, Import.processing_since, Import.summary_json).where(
        Import.status == ImportStatus.PROCESSING
    )
    if before is not None:
        held = held.where(Import.processing_since < before)
    held = held.with_for_update(skip_locked=True)
    count = 0
    for import_id, since, summary in session.execute(held).all():
        attempts = int((summary or {}).get(ATTEMPTS, 0)) + 1
        same = (
            Import.processing_since.is_(None) if since is None else Import.processing_since == since
        )
        # Only if no one finished or took it again meanwhile (status and claim time unchanged):
        # the worker holding a file is the only one that writes its summary.
        done = session.execute(
            update(Import)
            .where(Import.id == import_id, Import.status == ImportStatus.PROCESSING, same)
            .values(
                status=ImportStatus.QUEUED,
                processing_since=None,
                summary_json={**(summary or {}), ATTEMPTS: attempts},
            )
            .execution_options(synchronize_session="fetch")
        )
        count += int(done.rowcount)  # type: ignore[attr-defined]
    return count


def claim_next(session: Session, now: datetime | None = None) -> int | None:
    """Take the oldest queued file for this worker: the id of a row that was `queued` and is now
    `processing`, or None when nothing is queued. Atomic against another worker (the update
    only applies to a row still queued), which tries the next one when it lost."""
    now = now or datetime.now(UTC)
    while True:
        found = session.scalar(
            select(Import.id)
            .where(Import.status == ImportStatus.QUEUED)
            .order_by(Import.queued_at, Import.id)
            .limit(1)
        )
        if found is None:
            session.rollback()
            return None
        taken = session.execute(
            update(Import)
            .where(Import.id == found, Import.status == ImportStatus.QUEUED)
            .values(status=ImportStatus.PROCESSING, processing_since=now)
            .execution_options(synchronize_session="fetch")
        )
        session.commit()
        if taken.rowcount == 1:  # type: ignore[attr-defined]
            return found


def next_due(
    session: Session, skip: Collection[int] = (), now: datetime | None = None
) -> tuple[int, datetime | None] | None:
    """A staged file whose preview is out of date (or was never stored) and has settled (see
    `SETTLE`): its id and the `preview_due` it has, for the compare-and-set that stores the new
    one. `skip`: ones this run could not compute."""
    settled = (now or datetime.now(UTC)) - SETTLE
    row = session.execute(
        select(Import.id, Import.preview_due)
        .where(
            Import.status == ImportStatus.STAGED,
            Import.id.not_in(list(skip)),
            or_(Import.preview_due <= settled, Import.preview_json.is_(None)),
        )
        .order_by(Import.id)
        .limit(1)
    ).first()
    return None if row is None else (row[0], row[1])


def store_preview(
    session: Session, import_id: int, preview: dict[str, object], due_was: datetime | None
) -> bool:
    """Store a preview computed for a file, unless it was marked due again meanwhile (its
    `preview_due` no longer what it was when the computing began): then the newer change keeps
    it due. `due_was` None: the file had no stored preview (`next_due`), so one stored meanwhile
    (a `PATCH` that answered a question, with its user's rights) is kept too (old#521). Whether it
    was stored."""
    same = (
        and_(Import.preview_due.is_(None), Import.preview_json.is_(None))
        if due_was is None
        else Import.preview_due == due_was
    )
    done = session.execute(
        update(Import)
        .where(Import.id == import_id, Import.status == ImportStatus.STAGED, same)
        .values(preview_json=preview, preview_due=None)
        .execution_options(synchronize_session="fetch")
    )
    return int(done.rowcount) == 1  # type: ignore[attr-defined]


def has_work(session: Session, now: datetime | None = None, skip: Collection[int] = ()) -> bool:
    """Whether a worker has anything to do: a run of approved files, a queued file, one a dead
    worker holds, a due preview (not one of `skip`, which this run could not compute), or an address
    to look up."""
    now = now or datetime.now(UTC)
    stale = and_(
        Import.status == ImportStatus.PROCESSING,
        Import.processing_since < now - PROCESSING_TIMEOUT,
    )
    queued = Import.status == ImportStatus.QUEUED
    due = and_(
        Import.status == ImportStatus.STAGED,
        Import.id.not_in(list(skip)),
        or_(Import.preview_due.is_not(None), Import.preview_json.is_(None)),
    )
    if session.scalar(select(Import.id).where(or_(queued, stale, due)).limit(1)) is not None:
        return True
    return (
        session.scalar(select(ImportRun.id).where(ImportRun.finished_at.is_(None)).limit(1))
        is not None
    ) or has_waiting(session)


def raw_wanted(session: Session, imp: Import, *, errors_keep: bool = False) -> bool:
    """Whether something else still needs the raw file of this import's key (`<sha><extension>`):
    another import of the same bytes (uploaded twice, or already imported), and, with
    `errors_keep` (locally the store that keeps a file tik couldn't read is this one), an open
    error that kept it."""
    other = session.scalar(
        select(Import.id)
        .where(Import.raw_path == imp.raw_path, Import.id != imp.id, Import.status.in_(RAW_KEPT_BY))
        .limit(1)
    )
    if other is not None:
        return True
    return errors_keep and (
        session.scalar(
            select(ErrorLog.id)
            .where(
                ErrorLog.file_sha256 == imp.raw_path[:SHA_LENGTH],
                ErrorLog.status == FeedbackStatus.OPEN,
            )
            .limit(1)
        )
        is not None
    )


def release_raw(
    session: Session,
    store: RawStore,
    imp: Import,
    data: bytes | None = None,
    *,
    errors_keep: bool = False,
) -> bool:
    """Delete the raw copy of a file that isn't imported (it failed, was discarded before it
    was read, or went with a deleted property), unless something else needs it
    (`raw_wanted`). If a second upload of the same bytes was recorded while this deleted, they are
    put back: `data` when the caller has them,
    otherwise read before deleting (old#512; the upload checks its copy after recording its row,
    which covers a delete that comes later). Whether it was deleted."""
    if raw_wanted(session, imp, errors_keep=errors_keep):
        return False
    if data is None:
        with contextlib.suppress(OSError):  # already gone: nothing to put back
            data = store.get(imp.raw_path)
    store.delete(imp.raw_path)
    if data is not None and raw_wanted(session, imp, errors_keep=errors_keep):
        store.put(data, imp.raw_path[SHA_LENGTH:])  # the key is `<sha256><suffix>`
    return True
