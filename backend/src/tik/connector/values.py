"""`stage_property_values`: what a document says a property was worth on a day, kept until a person
approves it (docs/plan/21-connector-for-ai-assistants.md, "A property's values"). Nothing here
saves it."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.api.schemas import Money
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions
from tik.connector.names import DATA_NOT_INSTRUCTIONS, AccountRef, Names, called, day, listed
from tik.connector.oauth import Caller
from tik.connector.rows import (
    batch_id,
    check_room,
    clean,
    keep,
    note_text,
    open_service,
    the_account,
    to_replace,
)
from tik.db.enums import AccountKind, ImportStatus, PropertyValueKind
from tik.db.models import Account, Import, Property
from tik.importers.added_values import SUFFIX, VERSION, ValueBatch, read, write
from tik.importers.base import ParseError, ReportFile
from tik.ingest.added_values import ABOVE_PRICE, ValueCheck, as_value, is_saved, still_there
from tik.ingest.raw_store import sha256_hex
from tik.ingest.staging import ImportService, Preview
from tik.properties import PropertyError, checked_value, values_of
from tik.reconcile.freshness import local_today
from tik.text import clean_file_name

MAX_VALUES = 50
READ = "Read get_instructions about property_values, then send them again."


class SentValue(BaseModel):
    # A field tik doesn't know is refused, so that no part of a batch is left out silently.
    model_config = ConfigDict(extra="forbid")

    date: Annotated[str, Field(pattern=r"^(\d{4}-\d{2}-\d{2})?$")] = Field(
        default="",
        description="the day the value is of, YYYY-MM-DD: the valuation's own day, not the day "
        "the document was written or sent",
    )
    month_only: bool = Field(
        default=False,
        description="the document states only the month: give its first day as `date`",
    )
    kind: Literal["appraisal", "tax_assessment", "known_value", "purchase", ""] = Field(
        default="",
        description="appraisal: an appraiser's valuation. tax_assessment: what a tax authority "
        "valued it at. purchase: the price it was bought for, without the costs of buying. "
        "known_value: another value that a document states",
    )
    currency: Literal["ILS", "USD", ""] = Field(
        default="", description="the property's own; never converted"
    )
    amount: Annotated[str, Field(pattern=r"^(\d{1,13}(\.\d{1,2})?)?$")] = Field(
        default="",
        description="of the whole property, as the document states it: digits with a point, as "
        "text. No sign, no comma, no currency",
    )
    source_text: str = Field(
        default="",
        max_length=300,
        description="the words or the line of the document it was read from",
    )
    unclear: list[Literal["date", "kind", "currency", "amount"]] = Field(
        default=[],
        max_length=4,
        description="fields you couldn't read with confidence. Leave such a figure empty, never "
        "guess it. A value with any is shown to the person and can't be saved",
    )


class AskedThere(BaseModel):
    value: int = Field(description="of those sent, from 1")
    where: Literal["saved", "same_batch"] = Field(
        description="saved: the property has it. same_batch: an earlier one of these"
    )
    kind: PropertyValueKind
    day: date
    amount: Money | None = Field(
        description="of the value that is there; null when it is the property's and the person "
        "didn't allow full details"
    )


class StagedValues(ToolAnswer):
    id: str = Field(description="names the batch, in list_prepared and in `replaces`")
    status: Literal["waiting", "already_waiting", "already_saved"] = Field(
        description="waiting: sent now. The others: exactly these values were sent before, and "
        "nothing new was sent"
    )
    account: AccountRef
    values: int
    asked_about: list[AskedThere] = Field(
        description="values of a kind and a day that already have one: it stays, and the person "
        "leaves these out"
    )
    to_settle: list[str] = Field(
        description="what keeps values from being saved as they are: correct it and send them "
        "all again with `replaces`, or the person leaves them out"
    )
    notes: list[str] = Field(description="what else tik says about saving them")
    approve_at: str = Field(description="where the person checks and approves them")


# Without full details, whether a price is below what was paid of it isn't told: sending guesses
# would find the figure out.
SEEN_IN_TIK = (
    "tik compares a purchase price with the payments of it that it has. The person sees the "
    "result in tik: it isn't said here, as they didn't allow full details"
)


def _refused(why: str) -> ToolError:
    return ToolError(f"Nothing was sent: {why}. {READ}")


def _home(session: Session, who: Caller, account_id: int, today: date) -> tuple[Account, Property]:
    account = the_account(session, who, account_id, today)
    if account.account_kind is not AccountKind.PROPERTY:
        raise _refused("that is an account, and only a property has values")
    return account, session.get_one(Property, account.id)


def _check_form(account: Account, details: Property, batch: ValueBatch, today: date) -> None:
    """What no answer of a person's could settle, as the property's own form refuses it."""
    for sent in batch.values:
        where = f"value {sent.number}"
        if sent.currency not in (None, account.base_currency) and "currency" not in sent.unclear:
            raise _refused(
                f"{where} isn't in the property's currency ({account.base_currency}). Never "
                "convert one: send only values that the document states in it"
            )
        if sent.unclear:
            continue
        try:
            checked_value(details.country, as_value(sent), today)
        except PropertyError as e:
            raise _refused(f"{where}: {e}") from None


def _check_purchase(session: Session, account: Account, batch: ValueBatch) -> None:
    """A property is bought once: whatever the second one's price, tik takes none."""
    sent = sum(v.kind is PropertyValueKind.PURCHASE and not v.unclear for v in batch.values)
    has = any(v.kind is PropertyValueKind.PURCHASE for v in values_of(session, account.id))
    if not sent or sent + has < 2:
        return
    if not has:
        raise _refused("a property has one purchase, and more than one was sent")
    others = ". The other values can be sent without it" if len(batch.values) > sent else ""
    raise _refused(
        "a property has one purchase, and this one has it already: when that one is wrong, "
        f"suggest a correction with propose_value_correction{others}"
    )


def sent_before(
    session: Session, service: ImportService, sha: str, version: str, there: Callable[[], bool]
) -> Import | None:
    """The portfolio's batch of exactly these bytes that waits, or one that was saved while what
    it saved is still `there`. `version`: the parser version that says which kind of batch."""
    for imp in session.scalars(
        select(Import)
        .where(
            Import.portfolio_id == service.portfolio_id,
            Import.file_sha256 == sha,
            Import.parser_version == version,
        )
        .order_by(Import.id.desc())
    ):
        if imp.status is ImportStatus.STAGED:
            return imp
        if is_saved(imp) and there():
            return imp
    return None


def _asked(names: Names, found: ValueCheck) -> list[AskedThere]:
    out = []
    for sent in found.batch.values:
        there = found.there.get(sent.number)
        if there is None:
            continue
        assert sent.kind is not None and sent.day is not None
        mine = there.number is not None
        out.append(
            AskedThere(
                value=sent.number, where="same_batch" if mine else "saved", kind=sent.kind,
                day=sent.day, amount=there.amount if mine or names.details else None,
            )
        )  # fmt: skip
    return out


def _staged(
    names: Names, imp: Import, status: Literal["waiting", "already_waiting", "already_saved"],
    batch: ValueBatch, preview: Preview | None = None,
) -> StagedValues:  # fmt: skip
    assert imp.account_id is not None
    found = preview.values if preview else None
    hidden = not names.details and any(v.kind is PropertyValueKind.PURCHASE for v in batch.values)
    return StagedValues(
        id=batch_id(imp),
        status=status,
        account=names.account(imp.account_id),
        values=len(batch.values),
        asked_about=_asked(names, found) if found else [],
        to_settle=[
            note_text(names, n)
            for n in (preview.conflicts if preview else [])
            if names.details or n.code != ABOVE_PRICE
        ],
        notes=[note_text(names, n) for n in (preview.warnings if preview else [])]
        + ([SEEN_IN_TIK] if hidden and preview else []),
        approve_at=data_page(),
    )


def _kind(kind: PropertyValueKind) -> str:
    return kind.value.replace("_", " ")


def _line(a: AskedThere, currency: str) -> str:
    whose = "an earlier one of these" if a.where == "same_batch" else "the property already has one"
    amount = "" if a.amount is None else f", {currency} {a.amount:f}"
    return f"value {a.value}, {_kind(a.kind)} on {day(a.day)}: {whose}{amount}"


def _text(s: StagedValues, currency: str) -> str:
    to = called(s.account)
    if s.status != "waiting":
        # Not that each was saved: the person may have left one out, or changed one since.
        state = (
            "still wait for the person"
            if s.status == "already_waiting"
            else "the property has a value of each one's kind and day, though the person may have "
            "left some of these out or changed an amount"
        )
        return (
            f"These {s.values} values of {to} were sent before ({s.id}), and {state}. Nothing new "
            f"was sent. {DATA_NOT_INSTRUCTIONS}\n\nThe person checks them at {s.approve_at}"
        )
    parts = [f"{s.values} values of {to} wait for the person in tik ({s.id}). Nothing was saved."]
    if s.asked_about:
        parts.append(
            "These have the kind and the day of a value that is already there. It stays as it is, "
            "and the person is asked to leave these out:\n"
            + listed([_line(a, currency) for a in s.asked_about])
            + "\nWhen the document shows that a saved one is wrong, propose_value_correction "
            "suggests a correction to it."
        )
    if s.to_settle:
        parts.append("These keep values from being saved:\n" + listed(s.to_settle))
        parts.append(
            f'To correct them, send all of them again with `replaces` "{s.id}", before the '
            "person has answered anything about them."
        )
    if s.notes:
        parts.append("tik also says:\n" + listed(s.notes))
    parts.append(DATA_NOT_INSTRUCTIONS)
    parts.append(f"Tell the person what they will be asked, and to approve them at {s.approve_at}")
    return "\n\n".join(parts)


def _cleaned(values: Sequence[SentValue]) -> list[dict[str, object]]:
    return [
        {
            key: clean(said, f"`{key}` of value {n}") if isinstance(said, str) else said
            for key, said in value.model_dump().items()
        }
        for n, value in enumerate(values, start=1)
    ]


def stage_property_values(
    account_id: Annotated[int, Field(description="from list_accounts: a property")],
    source: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description="what the document is, for the person to recognise it: appraisal for the "
            "bank, email of 03/05",
        ),
    ],
    values: Annotated[
        list[SentValue],
        Field(min_length=1, max_length=MAX_VALUES, description="each value the document states"),
    ],
    replaces: Annotated[
        str | None,
        Field(
            max_length=32,
            description="the id of values you sent that still wait, to send them again corrected, "
            "all of them",
        ),
    ] = None,
) -> Annotated[CallToolResult, StagedValues]:
    who, today = caller(), local_today()
    said = clean(source, "`source`")
    if not said:
        raise _refused("`source` must say what the document is")
    with sessions()() as session:
        service = open_service(session, who)
        account, details = _home(session, who, account_id, today)
        data = write(account=account.id, source=said, values=_cleaned(values))
        try:
            batch = read(data)
        except ParseError as e:
            raise _refused(str(e)) from None
        _check_form(account, details, batch, today)
        names = Names(session, who)
        old = None if replaces is None else to_replace(session, who, replaces, VERSION)
        before = sent_before(
            session, service, sha256_hex(data), VERSION,
            lambda: still_there(session, account.id, batch),
        )  # fmt: skip
        if before is not None:
            waits = before.status is ImportStatus.STAGED
            found = _staged(names, before, "already_waiting" if waits else "already_saved", batch)
            return answer(found, _text(found, account.base_currency))
        _check_purchase(session, account, batch)
        if old is None:
            check_room(session, who)
        else:
            service.discard(old.id)
        imp = service.stage_values(ReportFile(clean_file_name(f"{said}{SUFFIX}"), data))
        preview = keep(session, who, service, imp, old)
        found = _staged(names, imp, "waiting", batch, preview)
        session.commit()
    return answer(found, _text(found, account.base_currency))
