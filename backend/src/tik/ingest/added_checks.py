"""What is checked of a batch of added rows while it waits: whether a row looks like a movement tik
has or is about to have, and whether the totals its document states agree with its rows
(docs/plan/21-connector-for-ai-assistants.md, "Staging rows"). A manual file is asked the first of
these too, about the rows of saved batches (docs/plan/06-import-pipeline.md). Nothing is dropped
here: a person answers, and the answers are kept on the import (`ingest/added_rows.py`). What was
saved is never checked again, so a rebuild asks nothing."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from tik.analytics.property_value import cash_moved
from tik.db.enums import AccountKind, ImportStatus, PropertyItem, TransactionType
from tik.db.models import Account, Import, Security, StagedTransaction, Transaction
from tik.importers.added import VERSION as ADDED_VERSION
from tik.importers.added_values import BATCH_VERSIONS
from tik.importers.base import ZERO, ParsedTransaction, ParseResult
from tik.importers.manual import CORRECTION_ACTION, HISTORY_ACTION
from tik.ingest import added_rows
from tik.reconcile.track_estimate import TRACK_PARSER
from tik.reconcile.typed_rows import TYPED_PARSER
from tik.reconcile.unreported import UNREPORTED_PARSER

ALIKE_DAYS = 10  # a document and a report can date one movement this far apart
RARE_DAYS = 45  # a bill and the manager's statement that lists it can be a month apart
CENT = Decimal("0.01")
# The rows of a property that seldom come every month. Insurance and other costs aren't here,
# though manual history calls them one-off: they are often paid in equal monthly amounts (#408).
RARE = {
    PropertyItem.REPAIR, PropertyItem.PROPERTY_TAX, PropertyItem.ACCOUNTING,
    PropertyItem.IMPROVEMENT, PropertyItem.PURCHASE_COSTS, PropertyItem.PURCHASE_PAYMENT,
    PropertyItem.DEPOSIT, PropertyItem.INCOME_TAX, PropertyItem.INCOME_TAX_REFUND,
}  # fmt: skip

Row = Transaction | StagedTransaction | ParsedTransaction


class Where(StrEnum):
    SAVED = "saved"
    WAITING = "waiting"  # in a batch sent earlier that still waits
    SAME_BATCH = "same_batch"  # an earlier row of the batch itself


@dataclass(frozen=True)
class Alike:
    """A movement that a row may be the same as, named by its fingerprint: one saved in the
    account, or that will be when its batch is."""

    key: str
    where: Where
    day: date
    type: TransactionType
    raw_action: str
    currency: str
    amount: Decimal
    quantity: Decimal | None
    security: str | None
    property_item: PropertyItem | None
    import_id: int
    source: str  # the file's name, or what a batch says its document is
    number: int | None  # its row in a batch


@dataclass(frozen=True)
class RowCheck:
    """`alike`: what the row may be the same as and nobody has answered about. `different`: what a
    person said it isn't. `same`: what it was left out as, while that is there; `same_gone`: it was
    left out as a movement that isn't there any more, so a person is asked again."""

    number: int
    alike: tuple[Alike, ...] = ()
    different: tuple[Alike, ...] = ()
    same: Alike | None = None
    same_gone: bool = False


@dataclass(frozen=True)
class TotalCheck:
    """A total that the document states, and what the rows come to. None: it can't be checked (cash
    at the start without cash at the end)."""

    what: str
    currency: str
    stated: Decimal
    found: Decimal | None

    @property
    def differs(self) -> bool:
        return self.found is not None and abs(self.found - self.stated) > CENT


@dataclass(frozen=True)
class BatchCheck:
    rows: dict[int, RowCheck] = field(default_factory=dict)
    totals: tuple[TotalCheck, ...] = ()
    confirmed: str | None = None  # the digest of the differences a person has confirmed
    # Of a manual file, whose preview lists no other rows: those in `rows`, as they are read.
    of_file: dict[int, Alike] = field(default_factory=dict)

    @property
    def differences(self) -> list[TotalCheck]:
        return [t for t in self.totals if t.differs]

    @property
    def digest(self) -> str:
        """Names the differences shown, so that confirming them says nothing of later ones."""
        shown = [[t.what, t.currency, str(t.stated), str(t.found)] for t in self.differences]
        return hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:16]

    @property
    def totals_confirmed(self) -> bool:
        return bool(self.differences) and self.confirmed == self.digest


class _Others:
    """The movements a row is compared with, by their day: a batch can hold 200 rows and 50 batches
    can wait, so each row looks only at the days near enough to be the same movement."""

    def __init__(self, first: Iterable[tuple[Alike, Row]]) -> None:
        self._count = 0
        self._by_day: defaultdict[date, list[tuple[int, Alike, Row]]] = defaultdict(list)
        for alike, row in first:
            self.add(alike, row)

    def add(self, alike: Alike, row: Row) -> None:
        self._by_day[row.value_date].append((self._count, alike, row))
        self._count += 1

    def near(self, row: ParsedTransaction) -> list[tuple[Alike, Row]]:
        """Those that `_alike` may find the same, in the order they were added."""
        within = ALIKE_DAYS if row.property_item is None else RARE_DAYS
        days = {_shift(row.value_date, timedelta(days=n)) for n in range(-within, within + 1)}
        found = [other for day in days for other in self._by_day.get(day, ())]
        return [(alike, other) for _, alike, other in sorted(found, key=lambda o: o[0])]


def check(session: Session, imp: Import, account: Account, result: ParseResult) -> BatchCheck:
    """`result`: the batch as answered (`ImportService._as_answered`)."""
    batch = result.added
    assert batch is not None
    given = added_rows.answers(imp)
    same, different = _answered(imp)
    out = set(given.get(added_rows.LEFT_OUT) or ())
    rows = sorted([*result.transactions, *batch.left_out], key=lambda t: t.file_row_index)
    asked = [t for t in rows if t.file_row_index not in out or t.file_row_index in same]
    saved = _saved(session, account, asked)
    waiting = _waiting(session, imp, account, asked)
    named = {a.key: a for a, _ in waiting} | _by_key(session, account, set(same.values()))
    found: dict[int, RowCheck] = {}
    others_there = _Others((*saved, *waiting))
    earlier: dict[str, Alike] = {}
    for row in asked:
        number = row.file_row_index
        if number in same:
            key = same[number]
            target = named.get(key) or earlier.get(key)
            found[number] = RowCheck(number, same=target, same_gone=target is None)
            continue
        assert row.external_id is not None
        others = [
            a
            for a, other in others_there.near(row)
            if _alike(row, other, one_document=a.where is Where.SAME_BATCH)
            and not _told_there(session, a, row.external_id)
        ]
        if others:
            found[number] = _row_check(number, others, different)
        own = _own(row, row.external_id, Where.SAME_BATCH, imp, batch.source)
        others_there.add(own, row)
        earlier.setdefault(own.key, own)
    counted = [t for t in rows if t.file_row_index not in out or t.file_row_index in same]
    return BatchCheck(
        rows=found,
        totals=tuple(_totals(result, counted)),
        confirmed=given.get(added_rows.TOTALS_CONFIRMED),
    )


def _answered(imp: Import) -> tuple[dict[int, str], dict[int, list[str]]]:
    """What a person said each row is the same as, and what it isn't."""
    given = added_rows.answers(imp)
    return (
        {int(n): key for n, key in (given.get(added_rows.SAME) or {}).items()},
        {int(n): keys for n, keys in (given.get(added_rows.DIFFERENT) or {}).items()},
    )


def _row_check(number: int, others: list[Alike], different: dict[int, list[str]]) -> RowCheck:
    told = set(different.get(number) or ())
    return RowCheck(
        number,
        alike=tuple(a for a in others if a.key not in told),
        different=tuple(a for a in others if a.key in told),
    )


def check_file(
    session: Session,
    imp: Import,
    account: Account,
    left_out: Sequence[ParsedTransaction],
    coming: Iterable[tuple[str, ParsedTransaction]],
) -> BatchCheck:
    """A manual file beside the account's added rows, which it doesn't replace. `coming`: the rows
    it would add or change, with their fingerprints. One that is stored already, from an earlier
    copy of the file, counts beside them as it is, so it isn't asked about again."""
    same, different = _answered(imp)
    rows = [*coming, *(("", row) for row in left_out)]
    rows.sort(key=lambda r: r[1].file_row_index)
    others_there = _Others(_saved(session, account, [row for _, row in rows], only_added=True))
    named = _by_key(session, account, set(same.values()))
    found: dict[int, RowCheck] = {}
    of_file: dict[int, Alike] = {}
    for fingerprint, row in rows:
        number = row.file_row_index
        if number in same:
            target = named.get(same[number])
            found[number] = RowCheck(number, same=target, same_gone=target is None)
        else:
            others = [
                a
                for a, other in others_there.near(row)
                if _alike(row, other) and not _told_there(session, a, fingerprint)
            ]
            if not others:
                continue
            found[number] = _row_check(number, others, different)
        of_file[number] = _own(row, fingerprint, Where.WAITING, imp, imp.file_name)
    return BatchCheck(rows=found, of_file=of_file)


# --- the same movement -----------------------------------------------------------------------


def _sizes(row: Row) -> set[Decimal]:
    """What a document may give as the row's amount: before or after its fee and its tax."""
    fee, tax = row.commission + row.custody_fee, row.tax_il + row.tax_foreign
    net = row.amount_ccy
    return {x.quantize(CENT) for x in (net, net + fee, net + tax, net + fee + tax)}


def _key(row: Row) -> str | None:
    """The security's number, as a report or an assistant writes it."""
    if isinstance(row, ParsedTransaction):
        return row.security.key if row.security else None
    return row.security_key if isinstance(row, StagedTransaction) else None


def _alike(row: ParsedTransaction, other: Row, *, one_document: bool = False) -> bool:
    """The same direction, currency and amount, at most `ALIKE_DAYS` apart. Units that moved with
    no money: as many of them, by the same kind of movement."""
    if row.currency != other.currency:
        return False
    apart = abs(row.value_date - other.value_date).days
    if row.property_item is not None and other.property_item is not None:
        return _alike_of_home(row, other, apart, one_document)
    if apart > ALIKE_DAYS:
        return False
    if row.amount_ccy or other.amount_ccy:
        return bool((_sizes(row) & _sizes(other)) - {ZERO})
    if row.type is not other.type or row.quantity is None or other.quantity is None:
        return False
    keys = _key(row), _key(other)
    return abs(row.quantity) == abs(other.quantity) and (None in keys or keys[0] == keys[1])


def _comes_in(row: Row) -> bool:
    """Whether a property's row is money that came in, whoever's hands it went through: the sign of
    its amount says how it counts, so an improvement is above zero when the owner paid it and below
    when the manager did."""
    return row.property_item in (
        PropertyItem.RENT, PropertyItem.DEPOSIT, PropertyItem.INCOME_TAX_REFUND,
    )  # fmt: skip


def _alike_of_home(row: Row, other: Row, apart: int, one_document: bool) -> bool:
    """A property's rows: two of the `RARE` kinds may be further apart, as two documents can state
    one; a document that lists the same amount twice, a month apart, has two. What often comes every
    month (rent, a manager's fee, insurance) is the same only when days apart."""
    far = {row.property_item, other.property_item} <= RARE and not one_document
    return (
        apart <= (RARE_DAYS if far else ALIKE_DAYS)
        and _comes_in(row) is _comes_in(other)
        and abs(row.amount_ccy) == abs(other.amount_ccy)
    )


def _told_there(session: Session, of: Alike, key: str) -> bool:
    """A pair is asked about once: the other row's own batch, saved before this one, may have been
    told already that it isn't this row."""
    if of.where is not Where.SAVED or of.number is None:
        return False
    given = added_rows.answers(session.get_one(Import, of.import_id))
    return key in ((given.get(added_rows.DIFFERENT) or {}).get(str(of.number)) or ())


def _described(
    row: Transaction | StagedTransaction, imp: Import, where: Where, security: str | None
) -> Alike:
    is_added = imp.parser_version == ADDED_VERSION
    return Alike(
        key=row.fingerprint, where=where, day=row.value_date, type=row.type,
        raw_action=row.raw_action, currency=row.currency, amount=row.amount_ccy,
        quantity=row.quantity, security=security, property_item=row.property_item,
        import_id=imp.id, source=source_of(imp), number=row.file_row_index if is_added else None,
    )  # fmt: skip


def source_of(imp: Import) -> str:
    """What to call the import: a file by its name, a batch by its document."""
    name = imp.file_name
    return name.removesuffix(".json") if imp.parser_version in BATCH_VERSIONS else name


def _own(row: ParsedTransaction, fingerprint: str, where: Where, imp: Import, source: str) -> Alike:
    """A row of the import itself."""
    return Alike(
        key=fingerprint, where=where, day=row.value_date, type=row.type,
        raw_action=row.raw_action, currency=row.currency, amount=row.amount_ccy,
        quantity=row.quantity,
        security=(row.security.name or row.security.key) if row.security else None,
        property_item=row.property_item, import_id=imp.id, source=source,
        number=row.file_row_index,
    )  # fmt: skip


def _saved(
    session: Session,
    account: Account,
    rows: Sequence[ParsedTransaction],
    *,
    only_added: bool = False,
) -> list[tuple[Alike, Row]]:
    """The account's saved rows around the rows' days, from any source, or `only_added`; not what
    tik worked out itself for a report that gives no movements, which no document states. Nor what
    was typed in a property's form: a file's costs of buying or payments of the price count instead
    of all of those (`ImportService._typed_replaced` says so), so one left out as the same would
    count nowhere."""
    if not rows:
        return []
    found = session.execute(
        select(Transaction, Import, Security.name)
        .join(Import, Import.id == Transaction.import_id)
        .outerjoin(Security, Security.id == Transaction.security_id)
        .where(
            Transaction.account_id == account.id,
            Transaction.value_date.between(*_days_near(account, rows)),
            Import.parser_version.is_distinct_from(UNREPORTED_PARSER),
            Import.parser_version.is_distinct_from(TRACK_PARSER),
            Import.parser_version.is_distinct_from(TYPED_PARSER),
            *([Import.parser_version == ADDED_VERSION] if only_added else []),
        )
        .order_by(Transaction.value_date, Transaction.id)
    )
    return [(_described(t, imp, Where.SAVED, name), t) for t, imp, name in found]


def _days_near(account: Account, rows: Sequence[ParsedTransaction]) -> tuple[date, date]:
    """The first and the last day on which there can be a movement that one of the rows is."""
    days = [t.value_date for t in rows]
    is_home = account.account_kind is AccountKind.PROPERTY
    near = timedelta(days=RARE_DAYS if is_home else ALIKE_DAYS)
    return _shift(min(days), -near), _shift(max(days), near)


def _shift(day: date, by: timedelta) -> date:
    try:
        return day + by
    except OverflowError:
        return date.min if by < timedelta(0) else date.max


def _waiting(
    session: Session, imp: Import, account: Account, rows: Sequence[ParsedTransaction]
) -> list[tuple[Alike, Row]]:
    """The rows around the batch's days of the account's batches sent before this one that still
    wait, without those left out of them. So a pair is asked about once, on the later row."""
    if not rows:
        return []
    near = _days_near(account, rows)
    out: list[tuple[Alike, Row]] = []
    for other in session.scalars(
        select(Import)
        .where(
            Import.account_id == account.id,
            Import.status == ImportStatus.STAGED,
            Import.parser_version == ADDED_VERSION,
            Import.id < imp.id,
        )
        .order_by(Import.id)
        .options(defer(Import.preview_json))  # long, and not read here
    ):
        left_out = set(added_rows.answers(other).get(added_rows.LEFT_OUT) or ())
        for t in session.scalars(
            select(StagedTransaction)
            .where(
                StagedTransaction.import_id == other.id,
                StagedTransaction.value_date.between(*near),
            )
            .order_by(StagedTransaction.file_row_index)
        ):
            if t.file_row_index not in left_out:
                name = (t.raw_json or {}).get("name") or t.security_key
                out.append((_described(t, other, Where.WAITING, name and str(name)), t))
    return out


def _by_key(session: Session, account: Account, keys: set[str]) -> dict[str, Alike]:
    if not keys:
        return {}
    return {
        t.fingerprint: _described(t, imp, Where.SAVED, name)
        for t, imp, name in session.execute(
            select(Transaction, Import, Security.name)
            .join(Import, Import.id == Transaction.import_id)
            .outerjoin(Security, Security.id == Transaction.security_id)
            .where(Transaction.account_id == account.id, Transaction.fingerprint.in_(keys))
        )
    }


# --- the totals ------------------------------------------------------------------------------


def _is_payout(row: ParsedTransaction) -> bool:
    return row.property_item is PropertyItem.WITHDRAWAL


def _totals(result: ParseResult, rows: list[ParsedTransaction]) -> Iterable[TotalCheck]:
    """Each stated total beside what the rows come to. Of all the rows read from the document: also
    those left out as a movement tik has, which are in its totals, but not those a person left out
    otherwise."""
    assert result.added is not None
    stated = result.added.totals
    starts = {t.currency: t.amount for t in stated if t.what == "cash_start"}
    ends = {t.currency for t in stated if t.what == "cash_end"}
    for total in stated:
        mine = [t for t in rows if t.currency == total.currency]
        moved = [cash_moved(t) for t in mine if not _is_payout(t)]
        paid_out = -sum((cash_moved(t) for t in mine if _is_payout(t)), ZERO)
        found: Decimal | None
        match total.what:
            case "money_in":
                found = sum((m for m in moved if m > 0), ZERO)
            case "money_out":
                found = -sum((m for m in moved if m < 0), ZERO)
            case "payout":
                found = paid_out
            case "cash_start":  # checked with the end's
                found = total.amount if total.currency in ends else None
            case "cash_end":
                start = starts.get(total.currency)
                found = None if start is None else start + sum(moved, ZERO) - paid_out
            case _:
                found = _of_action(total.what, total.amount, mine)
        yield TotalCheck(total.what, total.currency, total.amount, found)


def action_of(raw_action: str) -> str:
    return raw_action.removeprefix(HISTORY_ACTION).removeprefix(CORRECTION_ACTION)


def _of_action(action: str, stated: Decimal, rows: list[ParsedTransaction]) -> Decimal:
    """What the action's rows come to: as paid, or before their fees and taxes when the document
    states that."""
    of = [t for t in rows if action_of(t.raw_action) == action]
    if any(t.property_item for t in of):  # an improvement's sign is by who paid it
        return sum((abs(t.amount_ccy) for t in of), ZERO)
    paid = abs(sum((t.amount_ccy for t in of), ZERO))
    costs = sum((t.commission + t.custody_fee + t.tax_il + t.tax_foreign for t in of), ZERO)
    before = abs(sum((t.amount_ccy for t in of), ZERO) + costs)
    return before if abs(before - stated) <= CENT else paid
