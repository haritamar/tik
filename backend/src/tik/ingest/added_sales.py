"""A batch of similar homes' sales that an assistant prepared (docs/plan/21-connector-for-ai-
assistants.md, "Comparable sales"): the estimate tik makes of them and what it asks while the batch
waits, and saving it, both through the functions behind the property's own form
(`tik.properties.compare_sales`, `save_sales`).

Like a batch of values (`added_values.py`) the import is only where it waits: once saved, the
estimate is the property's own, with its sales, and the import ends as `DISCARDED` with `ENDED`
saying `SAVED`."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from tik.analytics.comparable_sales import ENOUGH, Check, Comparison, Sale
from tik.db.enums import ImportStatus
from tik.db.models import Import, Property
from tik.importers.added_sales import SalesBatch, SentSale
from tik.ingest import added_rows
from tik.ingest.added_values import SAVED
from tik.ingest.errors import ImportError_
from tik.notes import Note
from tik.properties import (
    PropertyError,
    compare_sales,
    estimate_of,
    new_value,
    save_sales,
    stored_sales,
    values_of,
)

# In the answers of `added_rows.ADDED`: {"of": `SalesCheck.asked_of`, "keys": the checks that the
# person answered}. They hold only for the sales they were given about.
AGREED = "agreed"
UNANSWERED = "sales_unanswered"


@dataclass(frozen=True)
class SalesCheck:
    batch: SalesBatch
    left_out: frozenset[int]
    counted: tuple[int, ...]  # the numbers of the sales compared, in the comparison's order
    sales: tuple[Sale, ...]
    area_sqm: Decimal | None  # the property's own, as is `land_parcel`
    land_parcel: str | None
    comparison: Comparison | None  # None: they can't be compared
    asked_of: str  # stands for what the checks are about: which sales, beside what size
    agreed: frozenset[str]
    conflicts: tuple[Note, ...] = ()

    @property
    def asks(self) -> list[Check]:
        return [c for c in self.comparison.checks if c.asks] if self.comparison else []


def as_sale(sent: SentSale) -> Sale:
    """The sale as the form has it: its type and building year are its note, like those of a sale
    read from the Tax Authority's file."""
    assert sent.day is not None and sent.area_sqm is not None and sent.price is not None
    told = [sent.kind, None if sent.built is None else str(sent.built)]
    return Sale(
        day=sent.day, area_sqm=sent.area_sqm, price=sent.price,
        share=Decimal(1) if sent.share is None else sent.share, rooms=sent.rooms, floor=sent.floor,
        note=" · ".join(t for t in told if t) or None, land_parcel=sent.land_parcel,
    )  # fmt: skip


def check(session: Session, imp: Import, batch: SalesBatch, today: date) -> SalesCheck:
    """What the sales that are kept say the property is worth today. Nothing is written."""
    details = session.get_one(Property, imp.account_id)
    given = added_rows.answers(imp)
    left_out = frozenset(given.get(added_rows.LEFT_OUT) or ())
    kept = [s for s in batch.sales if s.number not in left_out]
    clear = [s for s in kept if not s.unclear]
    counted, sales = tuple(s.number for s in clear), tuple(map(as_sale, clear))
    asked_of = _digest(counted, details.area_sqm)
    said = given.get(AGREED) or {}
    ticked = frozenset(said.get("keys") or ()) if said.get("of") == asked_of else frozenset()
    conflicts: list[Note] = []
    if unclear := [s.number for s in kept if s.unclear]:
        words = "have a detail that couldn't be read with confidence: leave them out, or ask for "
        conflicts.append(_of("sales_unclear", unclear, words + "them to be sent again"))
    found = None
    try:
        found = compare_sales(session, details, sales, today, today)
        beside = values_of(session, details.account_id)
        new_value(session, details, estimate_of(found, sales), today, beside=beside)
    except PropertyError as e:
        conflicts.append(_refusal(e))
    # A question can go while its tick stays (the property's parcel or its index changed): the tick
    # counts only while it is asked, or it would be sent back with the next one and refused.
    asked = {c.key for c in found.checks if c.asks} if found else set()
    agreed = ticked & asked
    result = SalesCheck(
        batch, left_out, counted, sales, details.area_sqm, details.land_parcel, found, asked_of,
        agreed,
    )  # fmt: skip
    if waits := {counted[c.sale] for c in result.asks if c.key not in agreed}:
        conflicts.append(_of(UNANSWERED, waits, "are asked about: answer each, or leave it out"))
    return SalesCheck(**{**result.__dict__, "conflicts": tuple(conflicts)})


def _digest(counted: tuple[int, ...], area_sqm: Decimal | None) -> str:
    area = None if area_sqm is None else f"{area_sqm.normalize():f}"
    return hashlib.sha256(json.dumps([counted, area]).encode()).hexdigest()[:32]


def _of(code: str, numbers: Iterable[int], words: str) -> Note:
    listed = ", ".join(map(str, sorted(numbers)))
    return Note(code, f"sale(s) {listed} {words}", rows=listed)


def _refusal(e: PropertyError) -> Note:
    match e.code:
        case "no_area":
            return Note("sales_no_area", "the property's own size isn't known: enter it in the "
                        "property's details")  # fmt: skip
        case "too_few_sales":
            return Note("sales_too_few", f"an estimate needs at least {ENOUGH} sales", least=ENOUGH)
        case "value_exists":
            return Note("sales_estimated_today", "the property already has an estimate from sales "
                        "of today: correct that one in the property's values, or save this one "
                        "on another day")  # fmt: skip
    return Note("sales_dont_fit", "these sales can't give the property a value: discard them, and "
                "ask for them to be sent again")  # fmt: skip


def save(session: Session, imp: Import, found: SalesCheck, today: date) -> None:
    """Write the estimate. The caller holds the portfolio, checked `found` under that lock, and
    commits."""
    details = session.get_one(Property, imp.account_id)
    assert found.comparison is not None and found.comparison.amount is not None
    try:
        save_sales(session, details, found.sales, today, amount=found.comparison.amount,
                   agreed=found.agreed)  # fmt: skip
    except PropertyError as e:  # pragma: no cover - `check` has just let it through
        raise ImportError_(str(e)) from e
    imp.status = ImportStatus.DISCARDED
    imp.summary_json = {**(imp.summary_json or {}), added_rows.ENDED: SAVED}
    session.flush()


def still_there(session: Session, account_id: int, batch: SalesBatch) -> bool:
    """Whether an estimate of the property is made of exactly these sales. Not when the person left
    one out: it may be sent again."""
    if any(s.unclear for s in batch.sales):
        return False
    sales = stored_sales([as_sale(s) for s in batch.sales])
    return any(v.sales == sales for v in values_of(session, account_id))
