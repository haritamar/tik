"""Price files downloaded by hand: a fund's from Maya (`tik.marketdata.maya`) and a bond's from
TASE's site (`tik.marketdata.tase_history`), told apart by how the file starts.

And the ledger of the committed ones (`price_files`), so a rebuild re-imports only files a portfolio
accepted. The raw store also holds previews that were never committed."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik import access
from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import PriceSource, PriceUnit
from tik.db.models import Import, Portfolio, Price, PriceFile, Security
from tik.ingest.raw_store import RawStore, raw_store, sha256_hex
from tik.marketdata import maya, tase_history
from tik.marketdata.maya import PricePreview, record_price_file

FILE_SOURCES = (PriceSource.MAYA_FILE, PriceSource.TASE_FILE)  # what a rebuild stores again


def looks_like_price_file(data: bytes) -> bool:
    return maya.looks_like_maya(data) or tase_history.looks_like_tase_history(data)


def preview(
    session: Session, data: bytes, portfolio_id: int, chosen: int | None = None
) -> PricePreview:
    """What saving the file would do (nothing is written); raises `maya.RefusedFile`. `chosen`: the
    security the person says it is for, which only a file from TASE's site may need (it doesn't say
    the security's number); one from Maya says its fund's."""
    if tase_history.looks_like_tase_history(data):
        return tase_history.preview(session, data, portfolio_id, chosen)
    return maya.preview(session, data, portfolio_id)


def commit(
    session: Session,
    settings: Settings,
    data: bytes,
    portfolio_id: int,
    chosen: int | None = None,
    *,
    backup: bool = True,
) -> PricePreview:
    """Check the file again and store its new days; raises `maya.RefusedFile`. Doesn't commit the
    session."""
    if tase_history.looks_like_tase_history(data):
        return tase_history.commit(session, settings, data, portfolio_id, chosen, backup=backup)
    return maya.commit(session, settings, data, portfolio_id, backup=backup)


def backfill_price_files(session: Session, settings: Settings) -> int:
    """For each raw Maya file whose every day is stored as a MAYA_FILE price with an equal close,
    record it with an unknown portfolio. Partly matching files are skipped, never guessed. A foreign
    security's number is matched only when tik assumed its currency (`maya.assumed_foreign`): a
    refresh keeps its Maya prices until the currency is stated, so a rebuild must be able to store
    them again. With a stated foreign currency the number is never matched (`maya.is_fund`).
    A file that a demo being built or deleted names (`demo.delete.note_raw_file`) is left out too:
    it goes with that demo.
    Idempotent; returns the rows added."""
    store = raw_store(settings)
    known = set(session.scalars(select(PriceFile.sha256)))
    demos = select(Portfolio.id).where(access.is_invented())
    noted = set(session.scalars(select(Import.raw_path).where(Import.portfolio_id.in_(demos))))
    added = 0
    for key in store.list():
        if not key.endswith(maya.RAW_SUFFIX) or key.removesuffix(maya.RAW_SUFFIX) in known:
            continue  # not a Maya file, or already recorded (checked before reading it)
        if key in noted:
            continue
        try:
            data = store.get(key)
        except OSError:
            continue  # unreadable now: skipped, never a failed migrate
        if not maya.looks_like_maya(data):
            continue
        try:
            parsed = maya.parse(data)
        except maya.MayaError:
            continue
        numbered = session.scalars(select(Security).where(Security.tase_number.is_not(None)))
        matching = [
            s.id
            for s in numbered.all()
            if (maya.is_fund(s, parsed.fund_number) or maya.assumed_foreign(s, parsed.fund_number))
            and _all_stored(session, s.id, parsed)
        ]
        if len(matching) == 1:
            added += record_price_file(session, sha256_hex(data), None, matching[0])
    return added


def _all_stored(session: Session, security_id: int, parsed: maya.MayaFile) -> bool:
    """Whether every day of the file is stored as the security's MAYA_FILE price, the same."""
    stored = {
        p.date: p.close
        for p in session.scalars(
            select(Price).where(
                Price.security_id == security_id, Price.source == PriceSource.MAYA_FILE
            )
        )
    }
    return all(stored.get(day) == close for day, close in parsed.prices.items())


def backfill_fund_fees(session: Session, settings: Settings) -> int:
    """Store the fee history of every Maya file recorded in `price_files` (oldest record first).
    A file that can't be read, whose security is gone or isn't its fund (`maya.is_fund`), or whose
    fees disagree with the stored history is skipped, not fatal. So is one whose security only may
    be the fund, its currency assumed: only a rebuild, which reads the whole file again, adds
    those fees. Idempotent; returns the rows changed."""
    from tik.marketdata.fund_fees import store_fee_history

    store = raw_store(settings)
    changed = 0
    for record in session.scalars(select(PriceFile).order_by(PriceFile.id)):
        security = session.get(Security, record.security_id)
        try:
            parsed = maya.parse(store.get(record.sha256 + maya.RAW_SUFFIX))
        except (maya.MayaError, FileNotFoundError, OSError):
            continue
        if security is None or not maya.is_fund(security, parsed.fund_number):
            continue
        try:
            with session.begin_nested():
                changed += store_fee_history(session, security, parsed.fees)
        except maya.MayaError:
            continue
    return changed


class PriceFileError(RuntimeError):
    """A recorded file can't be read back from the raw store or isn't for its security.
    `kind` is "missing" (not in the raw store) or "unreadable" (can't be read, or isn't for its
    security)."""

    def __init__(self, message: str, kind: str = "unreadable") -> None:
        super().__init__(message)
        self.kind = kind


def raw_key(sha256: str) -> str:
    return f"{sha256}{maya.RAW_SUFFIX}"


def _ledger(
    session: Session, security_id: int | None = None, without: int | None = None
) -> list[PriceFile]:
    """One row per distinct file and security, oldest first: of one security, if given, and as if
    the record `without` weren't there."""
    seen: set[tuple[str, int]] = set()
    rows = []
    query = select(PriceFile).order_by(PriceFile.committed_at, PriceFile.id)
    if security_id is not None:
        query = query.where(PriceFile.security_id == security_id)
    if without is not None:
        query = query.where(PriceFile.id != without)
    for row in session.scalars(query):
        if (row.sha256, row.security_id) not in seen:
            seen.add((row.sha256, row.security_id))
            rows.append(row)
    return rows


@dataclass(frozen=True)
class _Recorded:
    """A recorded file read back."""

    security: Security
    source: PriceSource
    prices: dict[date, Decimal]
    fees: dict[date, maya.FeeTriple]


def _read(session: Session, store: RawStore, row: PriceFile) -> _Recorded:
    """A recorded file read back, for its recorded security. A foreign security's broker number
    is accepted here: the rebuild puts back what was stored, and only a refresh drops another
    security's rows with their record (`refresh.drop_other_funds_rows`). A file from TASE's site
    doesn't say its security's number: the record is what says it."""
    short = row.sha256[:12]
    try:
        data = store.get(raw_key(row.sha256))
    except OSError:
        raise PriceFileError(
            f"price file {short} is missing from the raw store", "missing"
        ) from None
    security = session.get(Security, row.security_id)
    try:
        if tase_history.looks_like_tase_history(data):
            prices, fees = tase_history.parse(data).prices, {}
            source, ours = PriceSource.TASE_FILE, security is not None
        else:
            parsed = maya.parse(data)
            prices, fees, source = parsed.prices, parsed.fees, PriceSource.MAYA_FILE
            ours = security is not None and (
                (security.tase_number or "").lstrip("0") == parsed.fund_number
            )
    except maya.RefusedFile as e:
        raise PriceFileError(f"price file {short} can't be read: {e}") from None
    if security is None or not ours:
        raise PriceFileError(f"price file {short} isn't for its recorded security")
    return _Recorded(security, source, prices, fees)


class NotSavedError(LookupError):
    """The portfolio has no saved file from TASE's site by that key."""


@dataclass(frozen=True)
class SavedPriceFile:
    """A file from TASE's site that the portfolio saved, for the bond somebody or tik matched."""

    sha256: str
    security: Security
    saved_at: datetime


def saved_files(session: Session, portfolio_id: int) -> list[SavedPriceFile]:
    """The files from TASE's site that the portfolio saved, newest first: those it can take back. A
    record doesn't say which site its file is from, and reading each file could mean a download, so
    they are told by the prices their security has: a fund's come from Maya, a bond's from TASE."""
    priced = select(Price.security_id).where(Price.source == PriceSource.TASE_FILE)
    rows = session.execute(
        select(PriceFile, Security)
        .join(Security, Security.id == PriceFile.security_id)
        .where(PriceFile.portfolio_id == portfolio_id, PriceFile.security_id.in_(priced))
        .order_by(PriceFile.committed_at.desc(), PriceFile.id.desc())
    )
    return [SavedPriceFile(r.sha256, s, r.committed_at) for r, s in rows]


def take_back(session: Session, settings: Settings, sha256: str, portfolio_id: int) -> None:
    """Undo the saving of a file from TASE's site, which may have been matched to the wrong bond:
    its record goes, and its days, except those that another recorded file of the bond has too
    (another portfolio's record of the same file included), which get that file's price: after a
    merge of two bonds their files can disagree (`merge_security` keeps the survivor's prices). So
    what stays stored is what a rebuild stores again: the oldest record's. The raw file is kept, as
    a preview's is. Raises `NotSavedError`, or `PriceFileError` when this file or another of the
    bond's can't be read: which days go isn't known then. Doesn't commit the session; after an
    error, roll it back."""
    from tik.ingest.claims import lock_securities  # (it imports this package)

    mine = select(PriceFile).where(
        PriceFile.sha256 == sha256, PriceFile.portfolio_id == portfolio_id
    )
    row = session.scalar(mine)
    if row is None:
        raise NotSavedError(sha256)
    security_id = row.security_id
    backup_database(session, settings, "maya")
    lock_securities(session, security_id)  # no file of the bond is saved or taken back meanwhile
    row = session.scalar(mine.execution_options(populate_existing=True))
    if row is None or row.security_id != security_id:  # taken back, or merged, just now
        raise NotSavedError(sha256)
    store = raw_store(settings)
    file = _read(session, store, row)
    if file.source is not PriceSource.TASE_FILE:  # a fund's says its number: never the wrong one's
        raise NotSavedError(sha256)
    kept: dict[date, Decimal] = {}
    for other in _ledger(session, security_id, without=row.id):  # as `replay_price_files` does
        theirs = _read(session, store, other)
        if theirs.source is PriceSource.TASE_FILE:
            kept = theirs.prices | kept
    stored = select(Price).where(
        Price.security_id == security_id, Price.source == PriceSource.TASE_FILE
    )
    for price in session.scalars(stored).all():
        if price.date not in file.prices:
            continue
        if price.date in kept:
            price.close = kept[price.date]
        else:
            session.delete(price)
    session.execute(delete(PriceFile).where(PriceFile.id == row.id))
    session.flush()


@dataclass(frozen=True)
class PriceFileIssue:
    """What stops a rebuild from re-importing a price file. `kind`: "missing", "unreadable", or
    "not_recorded" (stored prices of such files that no recorded file reproduces: a rebuild would
    delete them for good). `security_id` is the recorded security; `portfolio_id` the portfolio that
    committed the file (None: found by the migrate backfill)."""

    kind: str
    security_id: int | None
    portfolio_id: int | None
    message: str


def _scoped_issues(
    session: Session, settings: Settings, portfolio_id: int, held: set[int]
) -> list[PriceFileIssue]:
    """Hosted Data Health: the files that matter to the portfolio (its own, the backfilled ones
    of securities it holds, and any recorded file of a held security), each checked with one
    `has()` (a metadata request) instead of a download. "missing" only for the portfolio's own
    (or a backfilled one of a held security). Files' prices of a held security that no *present*
    recorded file (of any portfolio) is recorded for are "not_recorded". Which days a file
    covers isn't stored, so a file that is there but doesn't cover every stored day, can't be
    read or isn't for its security is left to the rebuild's own check."""
    store = raw_store(settings)
    issues: list[PriceFileIssue] = []
    present: dict[str, bool] = {}

    def there(sha256: str) -> bool:
        key = raw_key(sha256)
        if key not in present:
            present[key] = store.has(key)
        return present[key]

    covered: set[int] = set()
    for row in _ledger(session):
        mine = row.portfolio_id == portfolio_id or (
            row.portfolio_id is None and row.security_id in held
        )
        if not (mine or row.security_id in held):
            continue
        if there(row.sha256):
            covered.add(row.security_id)
        elif mine:
            message = f"price file {row.sha256[:12]} is missing from the raw store"
            issues.append(PriceFileIssue("missing", row.security_id, row.portfolio_id, message))
    stored = set(
        session.scalars(select(Price.security_id).where(Price.source.in_(FILE_SOURCES)).distinct())
    )
    for security_id in sorted((stored & held) - covered):
        message = f"prices of security {security_id} aren't in any recorded price file"
        issues.append(PriceFileIssue("not_recorded", security_id, None, message))
    return issues


def price_file_issues(
    session: Session,
    settings: Settings,
    portfolio_id: int | None = None,
    held: set[int] | None = None,
) -> list[PriceFileIssue]:
    """Every problem with the recorded price files, per file and security. For one portfolio
    (`portfolio_id`, with the securities it `held`) hosted, only its own files, by presence."""
    if portfolio_id is not None and settings.raw_bucket:
        return _scoped_issues(session, settings, portfolio_id, held or set())
    store = raw_store(settings)
    issues: list[PriceFileIssue] = []
    reproduced: set[tuple[int, PriceSource, date]] = set()
    for row in _ledger(session):
        try:
            file = _read(session, store, row)
        except PriceFileError as e:
            issues.append(PriceFileIssue(e.kind, row.security_id, row.portfolio_id, str(e)))
            continue
        reproduced |= {(file.security.id, file.source, day) for day in file.prices}
    stored = {
        (p.security_id, p.source, p.date)
        for p in session.scalars(select(Price).where(Price.source.in_(FILE_SOURCES)))
    }
    for security_id in sorted({sid for sid, _, _ in stored - reproduced}):
        issues.append(
            PriceFileIssue(
                "not_recorded",
                security_id,
                None,
                f"prices of security {security_id} aren't in any recorded price file",
            )
        )
    return issues


def price_file_problems(
    session: Session, settings: Settings, issues: list[PriceFileIssue] | None = None
) -> list[str]:
    """What stops a rebuild from re-importing the price files: a recorded file that is missing
    from the raw store, can't be read or isn't for its security, and files' prices that no
    recorded file reproduces (they would be deleted and never come back). No names. `issues`:
    the ones to report (default: all of them)."""
    if issues is None:
        issues = price_file_issues(session, settings)
    problems = [i.message for i in issues if i.kind != "not_recorded"]
    lost = [i for i in issues if i.kind == "not_recorded"]
    if lost and not problems:
        problems.append(
            f"prices of {len(lost)} security(ies) aren't in any recorded price file: a "
            "rebuild would delete them for good (import their files again first)"
        )
    return problems


def count_price_files(session: Session) -> int:
    """How many files `replay_price_files` reads."""
    return len(_ledger(session))


def replay_price_files(
    session: Session, settings: Settings, read: Callable[[], None] = lambda: None
) -> int:
    """Store again the days (and a fund's fees) of every committed price file (the ledger), oldest
    file first, for the security it recorded (a NULL portfolio, from the backfill, is no matter: the
    security is known). Without the cross-check against other sources that the original commit
    made: the file was accepted then. A day already stored from such a file is left as it is.
    Returns the files read (one per distinct file and security); `read` is called after each."""
    from tik.marketdata.fund_fees import store_fee_history

    store = raw_store(settings)
    files = _ledger(session)
    for row in files:
        file = _read(session, store, row)
        have = set(
            session.scalars(
                select(Price.date).where(
                    Price.security_id == file.security.id, Price.source == file.source
                )
            )
        )
        for day, close in file.prices.items():
            if day not in have:
                session.add(
                    Price(
                        security_id=file.security.id,
                        date=day,
                        source=file.source,
                        close=close,
                        currency=maya.CURRENCY,
                        unit=PriceUnit.AGOROT,
                    )
                )
        session.flush()
        try:
            store_fee_history(session, file.security, file.fees)
        except maya.MayaError as e:
            raise PriceFileError(f"price file {row.sha256[:12]}: {e}") from None
        read()
    return len(files)
