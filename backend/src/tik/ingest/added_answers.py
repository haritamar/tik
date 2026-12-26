"""What a person decides about a batch of added rows (and of a manual file's rows, whether one is
such a row): which rows stay, whether one is a movement tik
has, a total that doesn't agree, and after it was saved, that its rows go again. Only the app's
routes call this, never the connector (docs/plan/21-connector-for-ai-assistants.md, "Staging
rows"). The caller holds the portfolio and commits."""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement, delete, func, or_, select
from sqlalchemy.orm import Session

from tik.db.enums import ImportStatus, TransactionType
from tik.db.models import (
    Account,
    Import,
    ImportSecurity,
    LoanNotice,
    LoanYear,
    Transaction,
)
from tik.importers.added import VERSION as ADDED_VERSION
from tik.importers.added_values import PROPERTY_VERSIONS
from tik.importers.base import PREPARED_MORTGAGE, ParsedTransaction, ParseResult
from tik.importers.manual import unpaired_conversions
from tik.ingest import added_rows, added_sales, claims
from tik.ingest.added_checks import BatchCheck, action_of, source_of
from tik.ingest.added_rows import (
    ADDED,
    DIFFERENT,
    ENDED,
    FILE_VERSIONS,
    KINDS,
    LEFT_OUT,
    REMOVED,
    SAME,
    TOTALS_CONFIRMED,
    Kind,
)
from tik.ingest.errors import ImportError_
from tik.ingest.fingerprint import RowIdentity, fingerprints
from tik.ingest.queue import mark_previews_due
from tik.ingest.staging import (
    MORTGAGE_DROPPED,
    ImportService,
    PreviewChangedError,
    loan_said,
    notice_said,
    said_of_mortgage,
)


class Answer(StrEnum):
    LEAVE_OUT = "leave_out"
    RESET = "reset"  # as sent: the row is kept, and what was answered about it is asked again
    SAME = "same"  # the same movement as `other`: left out while that one is there
    DIFFERENT = "different"  # not the same as `other`: both stay


def _of_batch(imp: Import) -> None:
    if imp.parser_version != ADDED_VERSION:
        raise ImportError_("not a batch of added rows")


def _store(service: ImportService, imp: Import, given: dict[str, Any]) -> None:
    kept = {k: v for k, v in given.items() if v}
    imp.summary_json = {
        **(imp.summary_json or {}),
        ADDED: kept,
        "answered_at": datetime.now(UTC).isoformat(),  # it waits from here on
    }
    service.session.flush()
    # A batch sent later may have left a row out as one of this one's.
    assert imp.account_id is not None
    mark_previews_due(
        service.session, service.portfolio_id, accounts=[imp.account_id], except_id=imp.id
    )


def _check(service: ImportService, imp: Import) -> tuple[BatchCheck, set[int]]:
    preview = service.preview(imp.id)
    if imp.parser_version in FILE_VERSIONS:
        check = preview.check or BatchCheck()  # none: something else stops the file first
        return check, set(check.rows)
    assert preview.check is not None and preview.batch is not None
    return preview.check, {row.number for row in preview.batch.sent}


def _numbers_of_property(service: ImportService, imp: Import) -> set[int]:
    preview = service.preview(imp.id)
    if preview.sales is not None:
        return {s.number for s in preview.sales.batch.sales}
    assert preview.values is not None
    return {v.number for v in preview.values.batch.values}


def answer(
    service: ImportService,
    imp: Import,
    rows: Collection[int],
    said: Answer,
    other: str | None = None,
) -> None:
    """Record what a person said of rows of a batch that waits. `other`: the movement's fingerprint,
    for SAME and DIFFERENT, which are said of one row; a property's values and similar sales are
    only left out or kept. A manual file's row is left out only as the same as an added one: the
    file is the person's own to correct."""
    if imp.parser_version in PROPERTY_VERSIONS:
        check, numbers = BatchCheck(), _numbers_of_property(service, imp)
    else:
        if imp.parser_version not in FILE_VERSIONS:
            _of_batch(imp)
        elif said is Answer.LEAVE_OUT:
            raise ImportError_("take the row out of the file instead")
        check, numbers = _check(service, imp)
    if unknown := set(rows) - numbers:
        if imp.parser_version in FILE_VERSIONS and other is not None:
            raise PreviewChangedError("that row looks like nothing any more")
        raise ImportError_(f"there is no row {min(unknown)} to answer about")
    given = added_rows.answers(imp)
    left_out = set(given.get(LEFT_OUT) or ())
    same: dict[str, str] = dict(given.get(SAME) or {})
    different: dict[str, list[str]] = dict(given.get(DIFFERENT) or {})
    if said in (Answer.SAME, Answer.DIFFERENT):
        if len(rows) != 1:
            raise ImportError_("say it of one row")
        [number] = rows
        found = check.rows.get(number)
        if found is None or other not in {a.key for a in (*found.alike, *found.different)}:
            raise PreviewChangedError("that movement isn't there any more")
        assert other is not None
        already = [key for key in different.get(str(number), []) if key != other]
        if said is Answer.SAME:
            same[str(number)] = other
            left_out.add(number)
            different[str(number)] = already
        else:
            different[str(number)] = [*already, other]
    else:
        for number in rows:
            same.pop(str(number), None)
            if said is Answer.LEAVE_OUT:
                left_out.add(number)
            else:
                left_out.discard(number)
                different.pop(str(number), None)
    _store(service, imp, {
        **given, LEFT_OUT: sorted(left_out), SAME: same,
        DIFFERENT: {n: keys for n, keys in different.items() if keys},
    })  # fmt: skip


def confirm_totals(service: ImportService, imp: Import, digest: str) -> None:
    """Save it though totals of its document don't agree: those shown, named by their digest."""
    _of_batch(imp)
    check, _ = _check(service, imp)
    if not check.differences or check.digest != digest:
        raise PreviewChangedError("the totals changed since they were shown")
    _store(service, imp, {**added_rows.answers(imp), TOTALS_CONFIRMED: digest})


def agree(service: ImportService, imp: Import, of: str, keys: Collection[str]) -> None:
    """What a person said is right of what tik asks about similar sales: all the checks answered,
    instead of those before. `of`: which sales they were shown for (`SalesCheck.asked_of`)."""
    found = service.preview(imp.id).sales
    if found is None:
        raise ImportError_("only similar sales have checks to answer")
    if of != found.asked_of or not set(keys) <= {c.key for c in found.asks}:
        raise PreviewChangedError("what is asked about the sales changed since it was shown")
    # Nothing answered is no answer: the assistant may still replace the batch.
    said = {"of": of, "keys": sorted(set(keys))} if keys else {}
    _store(service, imp, {**added_rows.answers(imp), added_sales.AGREED: said})


# --- batches that were saved -----------------------------------------------------------------


@dataclass(frozen=True)
class SavedBatch:
    imp: Import
    account: Account
    source: str
    rows: int
    first: date
    last: date
    mortgage: bool = False  # a mortgage's document: the rows are its payments, none of a notice


REMOVABLE = (ADDED_VERSION, PREPARED_MORTGAGE)


def _says_something(what: type[LoanYear] | type[LoanNotice]) -> ColumnElement[bool]:
    return select(what.id).where(what.import_id == Import.id).exists()


def _saved_mortgages(session: Session, portfolio_id: int) -> list[SavedBatch]:
    """The mortgages' documents of which something is still there."""
    found = session.execute(
        select(Import, Account)
        .join(Account, Account.id == Import.account_id)
        .where(
            Import.portfolio_id == portfolio_id,
            Import.status == ImportStatus.COMMITTED,
            Import.parser_version == PREPARED_MORTGAGE,
            or_(_says_something(LoanYear), _says_something(LoanNotice)),
        )
    )
    out = []
    for imp, account in found:
        assert imp.period_from is not None and imp.period_to is not None
        out.append(SavedBatch(imp, account, source_of(imp), len(_rows_of(session, imp)),
                              imp.period_from, imp.period_to, mortgage=True))  # fmt: skip
    return out


def saved_batches(session: Session, portfolio_id: int) -> list[SavedBatch]:
    """The saved batches with rows still there (a report may have replaced them), newest first."""
    found = session.execute(
        select(
            Import,
            Account,
            func.count(Transaction.id),
            func.min(Transaction.value_date),
            func.max(Transaction.value_date),
        )
        .join(Account, Account.id == Import.account_id)
        .join(Transaction, Transaction.import_id == Import.id)
        .where(
            Import.portfolio_id == portfolio_id,
            Import.status == ImportStatus.COMMITTED,
            Import.parser_version == ADDED_VERSION,
        )
        .group_by(Import.id, Account.id)
        .order_by(Import.id.desc())
    )
    rows = [SavedBatch(i, a, source_of(i), n, first, last) for i, a, n, first, last in found]
    return sorted(
        [*rows, *_saved_mortgages(session, portfolio_id)], key=lambda b: b.imp.id, reverse=True
    )


@dataclass(frozen=True)
class NeedsPeriod:
    """Another batch with rows on days that only this one says it covers."""

    import_id: int
    source: str
    rows: int


@dataclass(frozen=True)
class LeftElsewhere:
    """A row of another saved batch that was left out as the same movement as one of this batch."""

    import_id: int
    source: str
    number: int
    day: date
    action: str
    currency: str
    amount: Decimal
    same_as: int  # the number of this batch's row: of those left out as one row, one may be added
    may_add: bool  # its day may still take a row, and a conversion would have both its rows


@dataclass(frozen=True)
class Removal:
    """What removing a batch's rows does, for a person to see before they do it."""

    rows: int
    first: date
    last: date
    period: tuple[date, date] | None
    needed_by: tuple[NeedsPeriod, ...]  # then the period stays
    left_elsewhere: tuple[LeftElsewhere, ...]

    @property
    def token(self) -> str:
        return hashlib.sha256(repr(self).encode()).hexdigest()[:16]


def _rows_of(session: Session, imp: Import) -> list[Transaction]:
    return list(
        session.scalars(
            select(Transaction).where(Transaction.import_id == imp.id).order_by(Transaction.id)
        )
    )


def _left_row(result: ParseResult, number: int) -> ParsedTransaction:
    left_out = result.left_out if result.added is None else result.added.left_out
    return next(t for t in left_out if t.file_row_index == number)


def _in_force(session: Session, imp: Import, day: date) -> bool:
    """Whether the import still says what the account has on that day. A batch does; a manual file
    until a later one replaces it."""
    if imp.parser_version not in FILE_VERSIONS:
        return True
    assert imp.account_id is not None
    return imp in added_rows.files_in_force(session, imp.account_id, day)


def _left_elsewhere(
    service: ImportService, imp: Import, others: Iterable[Import], period_stays: bool
) -> list[LeftElsewhere]:
    keys = {t.fingerprint: t.file_row_index for t in _rows_of(service.session, imp)}
    out = []
    for other in others:
        same = {int(n): k for n, k in (added_rows.answers(other).get(SAME) or {}).items()}
        numbers = sorted(n for n, key in same.items() if key in keys)
        if not numbers:
            continue
        result = service.read_again(other)
        numbers = [
            n for n in numbers if _in_force(service.session, other, _left_row(result, n).value_date)
        ]
        offered = {
            number: _left_row(result, number)
            for number in numbers
            if _may_go(service, imp, other, result, _left_row(result, number), period_stays)
        }
        half = set(unpaired_conversions([*result.transactions, *offered.values()]))
        for number in numbers:
            row = _left_row(result, number)
            out.append(
                LeftElsewhere(
                    other.id, source_of(other), number, row.value_date,
                    action_of(row.raw_action), row.currency, row.amount_ccy,
                    same_as=keys[same[number]] or 0,
                    may_add=number in offered and not _in_half(row, half),
                )
            )  # fmt: skip
    return out


def _in_half(row: ParsedTransaction, days: Collection[date]) -> bool:
    return row.type is TransactionType.FX_CONVERSION and row.value_date in days


def _kind(
    service: ImportService, removed: Import, imp: Import, result: ParseResult, day: date,
    period_stays: bool,
) -> Kind | None:  # fmt: skip
    """What a row of `imp` would be saved as on that day once `removed` is gone; None when it can't
    be added there."""
    reports = service.reports_for(imp, result)
    gone = (removed.period_from, removed.period_to)
    if not period_stays and gone in reports.manual:
        manual = list(reports.manual)
        manual.remove(gone)
        reports = added_rows.Reports(
            reports.official, tuple(manual), reports.states_balances, reports.is_property
        )
    decided = reports.decide(day)
    return decided if isinstance(decided, Kind) else None


def _may_go(
    service: ImportService, removed: Import, imp: Import, result: ParseResult,
    row: ParsedTransaction, period_stays: bool,
) -> bool:  # fmt: skip
    """Whether the row can be added on its day once `removed` is gone."""
    if result.added is None:  # a manual file covers its own days
        return added_rows.takes_file_row(service.reports_for(imp, result), row)
    return _kind(service, removed, imp, result, row.value_date, period_stays) is not None


def removal(service: ImportService, imp: Import) -> Removal:
    """What removing the rows of a saved batch does, or what a mortgage's document says."""
    if imp.parser_version == PREPARED_MORTGAGE:
        return _mortgage_removal(service, imp)
    _of_batch(imp)
    rows = _rows_of(service.session, imp)
    if imp.status is not ImportStatus.COMMITTED or not rows:
        raise ImportError_("it has no rows to remove")
    assert imp.account_id is not None
    others = [
        *(o for o in added_rows.batches(service.session, imp.account_id) if o.id != imp.id),
        *added_rows.files(service.session, imp.account_id),
    ]
    needed = [
        NeedsPeriod(other.id, source_of(other), count)
        for other, count in added_rows.needing(service.session, imp)
    ]
    days = [t.value_date for t in rows]
    return Removal(
        rows=len(rows),
        first=min(days),
        last=max(days),
        period=(imp.period_from, imp.period_to) if imp.period_from and imp.period_to else None,
        needed_by=tuple(needed),
        left_elsewhere=tuple(_left_elsewhere(service, imp, others, bool(needed))),
    )


def remove(
    service: ImportService, imp: Import, seen: str, add_back: Collection[tuple[int, int]] = ()
) -> None:
    """Delete the rows of a saved batch, after a backup as a commit takes. A rebuild no longer reads
    it, but for the days it covers when other added rows need them. `seen`: the token of the
    `Removal` shown. `add_back`: rows of other batches, left out as the same as one of these, to add
    now (the batch and the row's number)."""
    shown = removal(service, imp)
    if shown.token != seen:
        raise PreviewChangedError("what removing them does changed since it was shown")
    offered = {(r.import_id, r.number): r.same_as for r in shown.left_elsewhere if r.may_add}
    added = set(add_back)
    if added - offered.keys():
        raise ImportError_("that row can't be added")
    if len({offered[row] for row in added}) < len(added):
        raise ImportError_("two of those rows are the same movement: only one can be added")
    _check_halves(service, added)
    session = service.session
    if imp.parser_version == PREPARED_MORTGAGE:
        _remove_mortgage(service, imp)
        return
    keys = {t.file_row_index: t.fingerprint for t in _rows_of(session, imp)}
    service.backup()
    for row in _rows_of(session, imp):
        service.remove_row(row)
    session.flush()
    claims.forget_import(session, imp.id)
    summary = {**(imp.summary_json or {}), ENDED: REMOVED}
    session.execute(delete(ImportSecurity).where(ImportSecurity.import_id == imp.id))
    if shown.needed_by:
        # Saved still, with no row: its days stay covered, also after a rebuild.
        result = service.read_again(imp)
        assert result.added is not None
        out = [row.number for row in result.added.sent]
        given = {**added_rows.answers(imp), LEFT_OUT: out, KINDS: {}, REMOVED: True}
        given.pop(SAME, None)
        imp.summary_json = {**summary, ADDED: given, "rows": 0}
    else:
        imp.summary_json = summary
        imp.status = ImportStatus.DISCARDED
    session.flush()
    for import_id in sorted({i for i, _ in add_back}):
        _add_back(service, imp, import_id, {n for i, n in add_back if i == import_id},
                  bool(shown.needed_by))  # fmt: skip
    _point_at(session, shown, {keys[offered[row]]: row for row in added})
    service.derive()
    session.flush()
    assert imp.account_id is not None
    added_rows.end_unneeded(session, imp.account_id)
    mark_previews_due(
        session, service.portfolio_id, accounts=[imp.account_id], accountless=True,
        other_accounts=True,
    )  # fmt: skip


def _mortgage_removal(service: ImportService, imp: Import) -> Removal:
    there = service.session.scalar(
        select(Import.id).where(
            Import.id == imp.id, or_(_says_something(LoanYear), _says_something(LoanNotice))
        )
    )
    if imp.status is not ImportStatus.COMMITTED or there is None:
        raise ImportError_("nothing of it is there to remove")
    assert imp.period_from is not None and imp.period_to is not None
    return Removal(
        rows=len(_rows_of(service.session, imp)), first=imp.period_from, last=imp.period_to,
        period=None, needed_by=(), left_elsewhere=(),
    )  # fmt: skip


def _still_says(session: Session, imp: Import) -> set[str]:
    """What of a mortgage's document is still there, as `said_of_mortgage` says it."""
    years = session.scalars(select(LoanYear).where(LoanYear.import_id == imp.id))
    months = session.scalars(select(LoanNotice).where(LoanNotice.import_id == imp.id))
    return {loan_said(y.number, y.year) for y in years} | {
        notice_said(n.bank_account, n.month) for n in months
    }


def _remove_mortgage(service: ImportService, imp: Import) -> None:
    """Delete what a mortgage's document says, with its payments. An earlier one that it replaced
    doesn't come back, now or in a rebuild."""
    session = service.session
    assert imp.account_id is not None
    # Only what is still of this one: a later document may have replaced the rest.
    said = _still_says(session, imp)
    service.backup()
    for row in _rows_of(session, imp):
        service.remove_row(row)
    for what in (LoanYear, LoanNotice):
        session.execute(delete(what).where(what.import_id == imp.id))
    claims.forget_import(session, imp.id)
    imp.summary_json = {**(imp.summary_json or {}), ENDED: REMOVED}
    imp.status = ImportStatus.DISCARDED
    session.flush()
    for other in session.scalars(
        select(Import).where(
            Import.account_id == imp.account_id,
            Import.status == ImportStatus.COMMITTED,
            Import.parser_version == PREPARED_MORTGAGE,
        )
    ).all():
        # What is still of the other was never replaced: one bank account's notice saved twice,
        # before its two spellings were known to be one.
        replaced = said - _still_says(session, other)
        if again := replaced & set(said_of_mortgage(service.read_again(other))):
            before = (other.summary_json or {}).get(MORTGAGE_DROPPED) or []
            other.summary_json = {
                **(other.summary_json or {}),
                MORTGAGE_DROPPED: sorted({*before, *again}),
            }
    service.derive()
    session.flush()
    mark_previews_due(
        session, service.portfolio_id, accounts=[imp.account_id], accountless=True,
        other_accounts=True,
    )  # fmt: skip


def _check_halves(service: ImportService, added: Collection[tuple[int, int]]) -> None:
    """A conversion is added with both its rows or not at all, as when a batch is saved."""
    for import_id in {i for i, _ in added}:
        result = service.read_again(service.session.get_one(Import, import_id))
        rows = [_left_row(result, n) for i, n in added if i == import_id]
        half = unpaired_conversions([*result.transactions, *rows])
        if any(_in_half(row, half) for row in rows):
            raise ImportError_("a conversion needs both its rows: add both or neither")


def _point_at(session: Session, shown: Removal, added: dict[str, tuple[int, int]]) -> None:
    """The other batches that left out the same movement now name the row that was added in place of
    the removed one (`added`, by the removed row's fingerprint), so that removing that one later
    offers theirs."""
    fingerprints = {
        key: session.scalars(
            select(Transaction.fingerprint).where(
                Transaction.import_id == import_id, Transaction.file_row_index == number
            )
        ).one()
        for key, (import_id, number) in added.items()
    }
    for import_id in {r.import_id for r in shown.left_elsewhere}:
        other = session.get_one(Import, import_id)
        given = added_rows.answers(other)
        same = {n: fingerprints.get(key, key) for n, key in (given.get(SAME) or {}).items()}
        other.summary_json = {**(other.summary_json or {}), ADDED: {**given, SAME: same}}
    session.flush()


def _add_back(
    service: ImportService, removed: Import, import_id: int, numbers: set[int], period_stays: bool
) -> None:
    """Save rows of a batch that were left out of it, as saving it would have."""
    imp = service.session.get_one(Import, import_id)
    result = service.read_again(imp)
    given = added_rows.answers(imp)
    same = {n: key for n, key in given[SAME].items() if int(n) not in numbers}
    left_out = [n for n in given[LEFT_OUT] if n not in numbers]
    if result.added is None:
        _add_back_to_file(service, imp, result, numbers)
        imp.summary_json = {
            **(imp.summary_json or {}),
            "rows": len(result.transactions) + len(numbers),
            ADDED: {**given, SAME: same, LEFT_OUT: left_out},
        }
        service.session.flush()
        service.record_matches(imp)
        return
    kinds = dict(given[KINDS])
    for number in sorted(numbers):
        row = _left_row(result, number)
        kind = _kind(service, removed, imp, result, row.value_date, period_stays)
        assert kind is not None  # offered
        row.raw_action = f"{added_rows.PREFIXES[kind]}{action_of(row.raw_action)}"
        kinds[str(number)] = kind.value
        assert row.external_id is not None
        service.save_row(imp, row, row.external_id)
    imp.summary_json = {
        **(imp.summary_json or {}),
        "rows": len(kinds),
        ADDED: {**given, KINDS: kinds, SAME: same, LEFT_OUT: left_out},
    }
    service.session.flush()
    service.record_matches(imp)


def _add_back_to_file(
    service: ImportService, imp: Import, result: ParseResult, numbers: set[int]
) -> None:
    """Save rows of a manual file that were left out of it. Of rows equal in all that a fingerprint
    looks at, each takes one that no saved row has: a rebuild gives the same ones, in the file's
    order."""
    assert imp.account_id is not None
    rows = sorted(
        [*result.transactions, *(_left_row(result, n) for n in numbers)],
        key=lambda t: t.file_row_index,
    )
    identities = [RowIdentity.of(row) for row in rows]
    prints = fingerprints(imp.account_id, identities)
    equal = [fingerprints(imp.account_id, [i])[0] for i in identities]  # the same for equal rows
    there = set(
        service.session.scalars(
            select(Transaction.fingerprint).where(
                Transaction.account_id == imp.account_id, Transaction.fingerprint.in_(prints)
            )
        )
    )
    free = [(e, fp) for e, fp in zip(equal, prints, strict=True) if fp not in there]
    for of, row in zip(equal, rows, strict=True):
        if row.file_row_index in numbers:
            taken = next(f for f in free if f[0] == of)
            free.remove(taken)
            service.save_row(imp, row, taken[1])
