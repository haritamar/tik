"""A batch of a property's values that an assistant prepared (docs/plan/21-connector-for-ai-
assistants.md, "A property's values"): what is asked about it while it waits, and saving it, which
writes the values as the property's own form does (`tik.properties`), with that form's checks.

The import is only where the batch waits. Once saved, its values are the property's own, changed or
removed in its form, so the import is over: `DISCARDED`, with `ENDED` saying `SAVED` (and
`LEFT_OUT` which values weren't). So nothing takes it for a report of the account, and no rebuild
reads it again, one of the release before this neither."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from tik.analytics.property_value import first_day
from tik.db.enums import ImportStatus, PropertyValueKind
from tik.db.models import Import, Property, PropertyValue
from tik.importers.added_values import SentValue, ValueBatch
from tik.ingest import added_rows
from tik.ingest.errors import ImportError_
from tik.notes import Note
from tik.properties import (
    PropertyError,
    Value,
    checked_value,
    new_value,
    set_value,
    values_of,
)

SAVED = "saved"  # in `added_rows.ENDED`


@dataclass(frozen=True)
class AlreadyThere:
    """The value of the same kind and day: one the property has, or (`number`) an earlier one of
    the batch."""

    amount: Decimal
    month_only: bool
    number: int | None = None


@dataclass(frozen=True)
class ValueCheck:
    batch: ValueBatch
    left_out: frozenset[int]
    kept: tuple[tuple[int, Value], ...]  # by number: what saving writes, in this order
    there: dict[int, AlreadyThere] = field(default_factory=dict)
    conflicts: tuple[Note, ...] = ()
    warnings: tuple[Note, ...] = ()


SECOND_PURCHASE = "values_second_purchase"
ABOVE_PRICE = "values_below_payments"
# Of a refusal of the form's checks: the note's code, and its words after "value(s) 1, 2".
REFUSED = {
    "purchase_exists": (
        SECOND_PURCHASE,
        "are a purchase, and the property has one already: leave them out",
    ),
    "before_purchase": (
        "values_before_purchase",
        "are dated before the purchase: leave them out",
    ),
    "purchase_after_values": (
        "values_purchase_after_others",
        "are a purchase on a later day than another value of the property: leave them out, or "
        "correct the property's values first",
    ),
    "payments_above_price": (
        ABOVE_PRICE,
        "are a price that is less than the payments of it that tik has: leave them out",
    ),
}
OTHER = ("values_dont_fit", "don't fit the property's other values and rows: leave them out")


def _stored_day(value: SentValue) -> date | None:
    """A month alone is stored as its first day."""
    return value.day.replace(day=1) if value.day and value.month_only else value.day


def as_value(sent: SentValue) -> Value:
    assert sent.day is not None and sent.amount is not None and sent.kind is not None
    return Value(sent.day, sent.amount, sent.kind, sent.month_only)


def check(session: Session, imp: Import, batch: ValueBatch, today: date) -> ValueCheck:
    """What saving the batch as answered would write, tried one value after another beside those
    the property has: its purchase first, as no value may be before it. Nothing is written."""
    details = session.get_one(Property, imp.account_id)
    stored = values_of(session, details.account_id)
    left_out = frozenset(added_rows.answers(imp).get(added_rows.LEFT_OUT) or ())
    of_batch: dict[int, int] = {}  # a value tried, to its number
    values = list(stored)
    kept: list[tuple[int, Value]] = []
    there: dict[int, AlreadyThere] = {}
    problems: defaultdict[tuple[str, str], list[int]] = defaultdict(list)
    asked = [v for v in batch.values if v.number not in left_out]
    unclear = [v.number for v in asked if v.unclear]
    clear = sorted(
        (v for v in asked if not v.unclear),
        key=lambda v: (v.kind is not PropertyValueKind.PURCHASE, _stored_day(v), v.number),
    )
    for sent in clear:
        number, value = sent.number, as_value(sent)
        try:
            day = checked_value(details.country, value, today).day
            same = next((v for v in values if (v.date, v.kind) == (day, value.kind)), None)
            if same is not None:
                there[number] = AlreadyThere(same.amount, same.month_only, of_batch.get(id(same)))
                continue
            new = new_value(session, details, value, today, beside=values)
        except PropertyError as e:
            code = e.code.removeprefix("typed_")
            if code == "before_purchase" and value.kind is PropertyValueKind.PURCHASE:
                code = "purchase_after_values"
            why = REFUSED.get(code, OTHER)
            problems[why].append(number)
            if why[0] == ABOVE_PRICE:
                # All else fits. The rest is said as if it were kept: an assistant that may not
                # know what was paid isn't told this one (`tik.connector.values`), nor by those.
                values.append(
                    PropertyValue(date=day, amount=value.amount, kind=value.kind,
                                  month_only=value.month_only)
                )  # fmt: skip
            continue
        values.append(new)
        of_batch[id(new)] = number
        kept.append((number, value))
    return ValueCheck(
        batch, left_out, tuple(kept), there,
        conflicts=tuple(_conflicts(unclear, sorted(there), problems, bool(kept))),
        warnings=tuple(_starts_earlier(stored, values)),
    )  # fmt: skip


def _conflicts(
    unclear: list[int], there: list[int], problems: dict[tuple[str, str], list[int]], kept: bool
) -> list[Note]:
    out = []

    def add(code: str, numbers: list[int], words: str) -> None:
        listed = ", ".join(map(str, sorted(numbers)))
        out.append(Note(code, f"value(s) {listed} {words}", rows=listed))

    if unclear:
        add("values_unclear", unclear, "have a detail that couldn't be read with confidence: "
            "leave them out, or ask for them to be sent again")  # fmt: skip
    if there:
        add("values_already_there", there, "are of the same kind and day as a value that is "
            "already there, which stays as it is: leave them out")  # fmt: skip
    for (code, words), numbers in problems.items():
        add(code, numbers, words)
    if not out and not kept:
        out.append(Note("values_nothing_left", "every value is left out: discard it, or keep one"))
    return out


def _starts_earlier(stored: list[PropertyValue], values: list[PropertyValue]) -> list[Note]:
    """The property's figures start on its first day, which an earlier value moves."""
    before, after = first_day(stored), first_day(values)
    if after >= before:
        return []
    return [
        Note(
            "values_start_earlier",
            f"the property's return and history will start on {after:%d/%m/%Y} instead of "
            f"{before:%d/%m/%Y}",
            first=after,
            before=before,
        )
    ]


def save(session: Session, imp: Import, found: ValueCheck, today: date) -> None:
    """Write the values that are kept. The caller holds the portfolio, checked `found` under that
    lock, and commits."""
    details = session.get_one(Property, imp.account_id)
    for _, value in found.kept:
        try:
            set_value(session, details, value, today)
        except PropertyError as e:  # pragma: no cover - `check` has just let it through
            raise ImportError_(str(e)) from e
    imp.status = ImportStatus.DISCARDED
    imp.summary_json = {**(imp.summary_json or {}), added_rows.ENDED: SAVED}
    session.flush()


def is_saved(imp: Import) -> bool:
    return (imp.summary_json or {}).get(added_rows.ENDED) == SAVED


def still_there(session: Session, account_id: int, batch: ValueBatch) -> bool:
    """Whether the property has a value of the kind and day of each one of the batch, whatever its
    amount is now. One that the person left out counts too: it may be sent again."""
    has = {(v.date, v.kind) for v in values_of(session, account_id)}
    return all((_stored_day(v), v.kind) in has for v in batch.values)
