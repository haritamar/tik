"""`stage_rows`: movements an assistant read from a document, kept as a file that waits for a person
(docs/plan/21-connector-for-ai-assistants.md, "Staging rows"). Nothing here saves them."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.access import lock_portfolio
from tik.api.guard import rebuild_active
from tik.api.import_queue import kick_if_work
from tik.api.previews import build_preview, previewed, store_preview_on
from tik.api.schemas import Money
from tik.connections import lock_user
from tik.connector import calling
from tik.connector.accounts import row_days
from tik.connector.calling import (
    ToolAnswer,
    answer,
    batch_page,
    caller,
    data_page,
    sessions,
    settings,
)
from tik.connector.names import DATA_NOT_INSTRUCTIONS, AccountRef, Names, called, day, listed
from tik.connector.oauth import Caller
from tik.connector.proposing import still_allowed
from tik.connector.view import ViewNote, rows_meta, view_note
from tik.db.enums import AccountKind, ImportStatus, Institution, PropertyItem, TransactionType
from tik.db.models import Account, Connection, ConnectorClient, Import, Portfolio, User
from tik.importers.added import SUFFIX, write
from tik.importers.added import VERSION as ADDED_VERSION
from tik.importers.added_sales import VERSION as SALES_VERSION
from tik.importers.added_values import BATCH_VERSIONS
from tik.importers.added_values import VERSION as VALUES_VERSION
from tik.importers.base import PREPARED_MORTGAGE, ParseError, ReportFile
from tik.importers.detect import parse_file
from tik.ingest import added_rows
from tik.ingest.added_checks import Alike, BatchCheck
from tik.ingest.assign import drop_created_account
from tik.ingest.raw_store import sha256_hex
from tik.ingest.staging import ImportError_, ImportService, Preview
from tik.notes import Note
from tik.reconcile.freshness import local_today
from tik.text import clean_file_name

MAX_ROWS = 200
MAX_ASKED = 50  # pairs of alike rows in an answer: equal rows of one day make thousands
MAX_WAITING = 50  # batches of a portfolio, of every kind
# What a batch's id starts with, by its parser version.
IDS = {
    ADDED_VERSION: "rows-",
    VALUES_VERSION: "values-",
    SALES_VERSION: "sales-",
    PREPARED_MORTGAGE: "mortgage-",
}
READ = (
    "Read get_instructions about rows (about property_rows for a property), then send the batch "
    "again."
)

Figure = Annotated[
    str,
    Field(
        pattern=r"^(\d{1,15}(\.\d{1,8})?)?$",
        description="digits with a point, as text: 1234.56. No sign, no comma, no currency",
    ),
]
Action = Literal[
    "buy", "sell", "deposit", "withdrawal", "transfer_in", "transfer_out", "dividend", "interest",
    "fee", "tax", "conversion_out", "conversion_in",
    # A property's, with deposit and withdrawal above.
    "rent", "management_fee", "repair", "insurance", "property_tax", "income_tax",
    "income_tax_refund", "accounting", "other_cost", "improvement", "purchase_costs",
    "purchase_payment",
]  # fmt: skip
Currency = Literal["ILS", "USD", "EUR", "GBP", "CHF", "JPY", "CAD", "AUD"]
Unclear = Literal[
    "date", "action", "through", "security", "name", "quantity", "price", "currency", "amount",
    "fee", "tax", "note",
]  # fmt: skip


class _In(BaseModel):
    # A field tik doesn't know is refused, so that no part of a batch is left out silently.
    model_config = ConfigDict(extra="forbid")


class SentRow(_In):
    date: Annotated[str, Field(pattern=r"^(\d{4}-\d{2}-\d{2})?$")] = Field(
        default="", description="the day the money or the units moved, YYYY-MM-DD"
    )
    action: Action | Literal[""] = Field(
        default="",
        description="which way it went; the amount itself is positive. fee and tax: a payment of "
        "its own, not the fee of a trade. A conversion is two rows on one day: conversion_out in "
        "the currency paid and conversion_in in the one received. A property's rows take only "
        "deposit (sent to its manager), withdrawal (paid out by its manager) and the actions from "
        "rent on, which only a property takes",
    )
    through: Literal["owner", "manager", "mortgage", ""] = Field(
        default="",
        description="only for a property: whose hands the money went through. owner: paid or "
        "received directly. manager: a property manager paid or collected it for the owner. "
        "mortgage: only a purchase_payment that the loan paid. Required but for purchase_costs, "
        "purchase_payment, deposit and withdrawal",
    )
    security: str = Field(
        default="",
        max_length=64,
        description="for buy, sell, transfer_in and transfer_out (and a dividend, if stated): its "
        "number at the bank, or its symbol",
    )
    name: str = Field(default="", max_length=200, description="the security's name")
    quantity: Figure = Field(default="", description="units, for a security's movement")
    price: Figure = Field(
        default="", description="of one unit, in whole shekels or dollars, never agorot; for a "
        "buy or a sell",
    )  # fmt: skip
    currency: Currency | Literal[""] = ""
    amount: Figure = Field(
        default="",
        description="as the document states it, positive. For a buy or a sell: units times the "
        "price, before its fee and tax. For a dividend or interest: before tax",
    )
    fee: Figure = Field(default="", description="of this movement; not for the action fee")
    tax: Figure = Field(default="", description="of this movement; not for the action tax")
    note: str = Field(default="", max_length=300)
    source_text: str = Field(
        default="",
        max_length=300,
        description="the words or the line of the document it was read from",
    )
    unclear: list[Unclear] = Field(
        default=[],
        max_length=12,
        description="fields you couldn't read with confidence. Leave such a figure empty, never "
        "guess it. A row with any is shown to the person and can't be saved",
    )


class Days(_In):
    first: date
    last: date


class StatedTotal(_In):
    what: Action | Literal["money_in", "money_out", "payout", "cash_start", "cash_end"] = Field(
        description="the total of an action, or: all money in, all money out, cash held before "
        "the first row and after the last. For a property these are of the cash its manager holds, "
        "money_out is without the payout, and payout is what the manager paid the owner"
    )
    currency: Currency
    amount: Annotated[str, Field(pattern=r"^-?\d{1,15}(\.\d{1,8})?$")] = Field(
        description="as the document states it; never one you added up yourself"
    )


class AskedAlike(BaseModel):
    row: int = Field(description="of those sent, from 1")
    where: Literal["saved", "waiting", "same_batch"] = Field(
        description="saved: in the account. waiting: sent earlier and not approved yet. "
        "same_batch: an earlier row of these"
    )
    day: date
    action: TransactionType
    property_item: PropertyItem | None = Field(description="what a property's movement is")
    security: str | None
    units: Money | None
    amount: Money
    currency: str


class TotalDiffers(BaseModel):
    what: str
    currency: str
    stated: Money
    rows_come_to: Money


class Staged(ToolAnswer):
    id: str = Field(description="names the batch, in list_prepared and in `replaces`")
    status: Literal["waiting", "already_waiting", "already_saved"] = Field(
        description="waiting: sent now. The others: exactly these rows were sent before, and "
        "nothing new was sent"
    )
    account: AccountRef
    rows: int
    asked_about: list[AskedAlike] = Field(
        description="rows that look like a movement tik has; the person says whether it is the same"
    )
    asked_about_more: int = Field(description="how many more there are, not listed")
    totals_differ: list[TotalDiffers] = Field(
        description="totals of the document that its rows don't come to"
    )
    to_settle: list[str] = Field(
        description="what else keeps rows from being saved as they are: correct it and send the "
        "batch again with `replaces`, or the person leaves the rows out"
    )
    notes: list[str] = Field(description="what else tik says about saving them")
    approve_at: str = Field(description="where the person checks and approves them")


def clean(text: str, where: str) -> str:
    """Text that tik can keep: no character that a database or a file can't."""
    if "\0" in text or any("\ud800" <= c <= "\udfff" for c in text):
        raise ToolError(
            f"Nothing was sent: {where} has a character that can't be kept. Send it without it."
        )
    return text.strip()


def _refused(why: str) -> ToolError:
    return ToolError(f"Nothing was sent: {why}. {READ}")


def the_account(session: Session, who: Caller, account_id: int, today: date) -> Account:
    account = session.get(Account, account_id) if 0 < account_id < 2**31 else None
    if account is None or account.portfolio_id != who.portfolio_id:
        raise ToolError(
            f"Nothing was sent: there is no account {account_id} in this portfolio. "
            "list_accounts lists them."
        )
    if account.account_kind is AccountKind.PROPERTY and not row_days(session, account, today):
        raise ToolError(
            "Nothing was sent: this property has no value yet, and a row counts only from its "
            "first one on. The person first enters what it was bought for, or what it was worth on "
            "a day, in tik."
        )
    return account


def _row(row: SentRow, number: int, today: date) -> dict[str, object]:
    said = row.model_dump()
    for key, value in said.items():
        if isinstance(value, str):
            said[key] = clean(value, f"`{key}` of row {number}")
    if row.date and row.date > today.isoformat():
        raise _refused(f"row {number} is on a day that hasn't come")
    return said


def _days(given: Days | None, name: str, today: date) -> tuple[date, date] | None:
    if given is None:
        return None
    if given.first > given.last:
        raise _refused(f"`{name}` starts after it ends")
    if name == "covers" and given.last > today:
        raise _refused(f"`{name}` ends on a day that hasn't come")
    return given.first, given.last


def batch_id(imp: Import) -> str:
    assert imp.parser_version is not None
    return f"{IDS[imp.parser_version]}{imp.id}"


def _sent_before(session: Session, who: Caller, sha: str) -> Import | None:
    """The portfolio's batch of exactly these bytes that waits or was saved."""
    return next(
        (
            imp
            for imp in session.scalars(
                select(Import)
                .where(
                    Import.portfolio_id == who.portfolio_id,
                    Import.file_sha256 == sha,
                    Import.parser_version == ADDED_VERSION,
                    Import.status.in_((ImportStatus.STAGED, ImportStatus.COMMITTED)),
                )
                .order_by(Import.id.desc())
            )
            if not added_rows.is_removed(imp)
        ),
        None,
    )


def to_replace(session: Session, who: Caller, replaces: str, version: str) -> Import:
    """The batch to send again: one this connection sent, that nobody has answered about.
    `version`: the parser version that says which kind of batch."""
    number = replaces.removeprefix(IDS[version])
    known = number.isascii() and number.isdigit() and int(number) < 2**31
    found = session.get(Import, int(number)) if known else None
    if (
        found is None
        or found.portfolio_id != who.portfolio_id
        or found.connection_id != who.connection_id
        or found.parser_version != version
    ):
        raise ToolError(
            f"Nothing was sent: this assistant sent no batch {replaces!r} to this portfolio. "
            "list_prepared lists what it sent."
        )
    if found.status is not ImportStatus.STAGED or found.commit_run_id is not None:
        raise ToolError(
            f"Nothing was sent: {replaces} doesn't wait any more, so it can't be replaced. Send "
            "only what is still missing, without `replaces`."
        )
    if added_rows.answers(found):
        raise ToolError(
            f"Nothing was sent: the person has begun to check {replaces}, so it can't be replaced. "
            "Ask them to finish it, or to discard it in tik and then send it again."
        )
    return found


def check_room(session: Session, who: Caller) -> None:
    waiting = session.scalar(
        select(func.count())
        .select_from(Import)
        .where(
            Import.portfolio_id == who.portfolio_id,
            Import.parser_version.in_(BATCH_VERSIONS),
            Import.status == ImportStatus.STAGED,
        )
    )
    if (waiting or 0) >= MAX_WAITING:
        raise ToolError(
            f"Nothing was sent: {MAX_WAITING} batches already wait for this portfolio. The person "
            f"checks them first, at {data_page()}"
        )


ASKED_APART = {"added_rows_alike", "added_totals_differ"}  # said field by field


def _asked(number: int, of: Alike) -> AskedAlike:
    """A movement tik has, by what a person needs to tell it: never the report's own words, which
    can hold an account's number, nor the file it came from."""
    return AskedAlike(
        row=number, where=of.where.value, day=of.day, action=of.type,
        property_item=of.property_item, security=of.security,
        units=None if of.quantity is None else abs(of.quantity), amount=abs(of.amount),
        currency=of.currency,
    )  # fmt: skip


# What a check says of the person's own figures. Without full details none is said, and nor is
# whether a check of a balance or a price failed: sending guesses would find the figure out.
FIGURES = {"amount", "typed_amount", "total_amount", "price"}
REPLACED = (
    "The {what} in these rows will count instead of those the person typed with the property. If "
    "these aren't all of them, the missing ones have to be sent too"
)
WITHOUT_FIGURES = {
    "added_costs_replaced": REPLACED.format(what="costs of buying"),
    "added_payments_replaced": REPLACED.format(what="payments of the price"),
}
SEEN_IN_TIK = (
    "tik compares these rows with the cash the property's manager holds, or with its price. The "
    "person sees the result in tik: it isn't said here, as they didn't allow full details"
)


def _notes(names: Names, notes: list[Note]) -> list[ViewNote]:
    """What tik says, in words and for the page inside the chat."""
    found = []
    for n in notes:
        if not names.details and n.code in WITHOUT_FIGURES:
            # Worded without its figures: a code of the page's own.
            found.append(ViewNote(code=f"{n.code}_unsaid", params={}, text=WITHOUT_FIGURES[n.code]))
        elif names.details or not FIGURES & n.params.keys():
            found.append(view_note(names, n, note_text(names, n)))
    return found


def _compared(preview: Preview | None) -> bool:
    """Whether the batch has rows of a property that are compared with a figure of it: told by what
    was sent, never by what the comparison found."""
    if preview is None or preview.batch is None or preview.institution is not Institution.MANUAL:
        return False
    return any(
        row.cells.get("through") == "manager"
        or row.cells.get("action") in ("withdrawal", "deposit", "purchase_payment")
        for row in preview.batch.sent
    )


def note_text(names: Names, note: Note) -> str:
    rows = note.params.get("rows")
    return names.note(str(note), rows if isinstance(rows, str) else None)


def _staged(
    names: Names, imp: Import, status: Literal["waiting", "already_waiting", "already_saved"],
    rows: int, preview: Preview | None, to_settle: list[ViewNote], notes: list[ViewNote],
) -> Staged:  # fmt: skip
    assert imp.account_id is not None
    check = (preview.check if preview else None) or BatchCheck()
    alike = [(n, a) for n, row in sorted(check.rows.items()) for a in row.alike]
    return Staged(
        id=batch_id(imp),
        status=status,
        account=names.account(imp.account_id),
        rows=rows,
        asked_about=[_asked(n, a) for n, a in alike[:MAX_ASKED]],
        asked_about_more=max(0, len(alike) - MAX_ASKED),
        totals_differ=[
            TotalDiffers(what=t.what, currency=t.currency, stated=t.stated, rows_come_to=t.found)
            for t in check.differences
            if t.found is not None
        ],
        to_settle=[n.text for n in to_settle],
        notes=[n.text for n in notes],
        approve_at=batch_page(None if status == "already_saved" else imp.id),
    )


def _said_of(names: Names, preview: Preview) -> tuple[list[ViewNote], list[ViewNote]]:
    """What keeps the batch from being saved as it is, and what else there is to say."""
    notes = _notes(names, preview.warnings)
    if not names.details and _compared(preview):
        notes.append(ViewNote(code="compared_in_tik", params={}, text=SEEN_IN_TIK))
    return _notes(names, [n for n in preview.conflicts if n.code not in ASKED_APART]), notes


def _words(value: str) -> str:
    return value.replace("_", " ").lower()


def _line(a: AskedAlike) -> str:
    where = {
        "saved": "saved in the account",
        "waiting": "sent earlier and still waiting",
        "same_batch": "an earlier row of these",
    }[a.where]
    units = f"{a.units:f} units, " if a.units is not None else ""
    security = f" of {a.security}" if a.security else ""
    what = _words(a.property_item or a.action)
    return (
        f"row {a.row} may be the {what}{security} on {day(a.day)}, {units}"
        f"{a.currency} {a.amount:f} ({where})"
    )


def _text(s: Staged) -> str:
    to = f"{called(s.account)}"
    if s.status != "waiting":
        state = "still wait for the person" if s.status == "already_waiting" else "were saved"
        return (
            f"These {s.rows} rows for {to} were sent before ({s.id}) and {state}. Nothing new was "
            f"sent. {DATA_NOT_INSTRUCTIONS}\n\nThe person checks them at {s.approve_at}"
        )
    parts = [f"{s.rows} rows for {to} wait for the person in tik ({s.id}). Nothing was saved."]
    if s.asked_about:
        parts.append(
            "The person will be asked whether these are the same movement:\n"
            + listed([_line(a) for a in s.asked_about])
            + (f"\nAnd {s.asked_about_more} more." if s.asked_about_more else "")
        )
    if s.totals_differ:
        parts.append(
            "These totals of the document don't agree with the rows. Read it again: a row may be "
            "missing or misread.\n"
            + listed(
                [
                    f"{_words(t.what)}: the document says {t.currency} {t.stated:f}, and the rows "
                    f"come to {t.rows_come_to:f}"
                    for t in s.totals_differ
                ]
            )
        )
    if s.to_settle:
        parts.append("These keep rows from being saved:\n" + listed(s.to_settle))
    if s.notes:
        parts.append("tik also says:\n" + listed(s.notes))
    if s.totals_differ or s.to_settle:
        parts.append(
            f'To correct the rows, send all of them again with `replaces` "{s.id}", before the '
            "person has answered anything about them."
        )
    parts.append(DATA_NOT_INSTRUCTIONS)
    parts.append(f"Tell the person what they will be asked, and to approve them at {s.approve_at}")
    return "\n\n".join(parts)


def assistant_name(session: Session, who: Caller) -> str | None:
    return session.scalar(
        select(ConnectorClient.name)
        .join(Connection, Connection.client_id == ConnectorClient.id)
        .where(Connection.id == who.connection_id)
    )


def _lock(session: Session, who: Caller) -> None:
    """One batch of a portfolio at a time, by someone who may still send it."""
    lock_portfolio(session, session.get_one(Portfolio, who.portfolio_id))
    lock_user(session, who.user_id)
    session.expire_all()
    still_allowed(session, who)


def open_service(session: Session, who: Caller) -> ImportService:
    """What keeps a batch, with the portfolio held until the caller commits, and those that waited
    too long ended."""
    if rebuild_active(session):
        raise ToolError(
            "Nothing was sent: tik is reading all its files again. Try again in a few minutes."
        )
    # One batch at a time: the same one isn't kept twice, nor more than may wait.
    _lock(session, who)
    # Never with an admin's rights, whoever it is for: a token isn't an admin's.
    service = ImportService(session, settings(), who.portfolio_id)
    if ended := service.discard_stale(datetime.now(UTC)):  # as at an upload
        for stale in ended:
            drop_created_account(session, session.get_one(Import, stale))
        session.commit()  # they ended, also when this batch is refused
        _lock(session, who)
    return service


def keep(
    session: Session, who: Caller, service: ImportService, imp: Import, old: Import | None
) -> Preview:
    """Say who sent the batch just staged, end the one it replaces, and store its preview."""
    if old is not None:
        old.summary_json = {**(old.summary_json or {}), added_rows.ENDED: "replaced"}
    imp.connection_id, imp.uploaded_by = who.connection_id, who.user_id
    imp.ready_at = imp.imported_at
    imp.summary_json = {
        **(imp.summary_json or {}),
        added_rows.ASSISTANT: assistant_name(session, who),
    }
    session.flush()
    preview = previewed(service, imp)
    store_preview_on(imp, build_preview(service, imp, preview), by=None)
    return preview


def stage_rows(
    account_id: Annotated[int, Field(description="from list_accounts: an account or a property")],
    source: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description="what the document is, for the person to recognise it: statement of "
            "March, email of 03/05. Without an account number",
        ),
    ],
    rows: Annotated[
        list[SentRow],
        Field(
            min_length=1, max_length=MAX_ROWS, description="every movement, in the document's order"
        ),
    ],
    covers: Annotated[
        Days | None,
        Field(
            description="only for days before the account's first official report, and only when "
            "the document lists everything that happened in the account on them. Never for a "
            "property"
        ),
    ] = None,
    period: Annotated[
        Days | None, Field(description="the period the document says it is about")
    ] = None,
    rows_seen: Annotated[
        int | None,
        Field(ge=0, le=100_000, description="for a picture or a scan: how many rows you see in it"),
    ] = None,
    totals: Annotated[
        list[StatedTotal] | None,
        Field(max_length=50, description="totals that the document itself states"),
    ] = None,
    replaces: Annotated[
        str | None,
        Field(
            max_length=32,
            description="the id of a batch you sent that still waits, to send it again corrected, "
            "with all its rows",
        ),
    ] = None,
) -> Annotated[CallToolResult, Staged]:
    who, today = caller(), local_today()
    said = clean(source, "`source`")
    if not said:
        raise _refused("`source` must say what the document is")
    with sessions()() as session:
        service = open_service(session, who)
        account = the_account(session, who, account_id, today)
        is_home = account.account_kind is AccountKind.PROPERTY
        if is_home and covers is not None:
            raise _refused("a property's rows need no `covers`, so leave it out")
        if not is_home and any(total.what == "payout" for total in totals or []):
            raise _refused("a payout is a total of a property's manager only")
        file = ReportFile(
            clean_file_name(f"{said}{SUFFIX}"),
            write(
                account=account.id,
                institution=account.institution,
                source=said,
                rows=[_row(row, n, today) for n, row in enumerate(rows, start=1)],
                covers=_days(covers, "covers", today),
                period=_days(period, "period", today),
                rows_seen=rows_seen,
                totals=[total.model_dump() for total in totals or []],
            ),
        )
        try:
            read = parse_file(file, []).added
        except ParseError as e:
            raise _refused(str(e)) from None
        assert read is not None

        def answered(
            imp: Import, status: Literal["waiting", "already_waiting", "already_saved"],
            preview: Preview | None = None,
        ) -> CallToolResult:  # fmt: skip
            to_settle, notes = ([], []) if preview is None else _said_of(names, preview)
            found = _staged(names, imp, status, len(rows), preview, to_settle, notes)
            return answer(found, _text(found), rows_meta(
                language=session.get_one(User, who.user_id).locale, source=said,
                of_property=is_home, sent=read.sent, to_settle=to_settle, notes=notes,
            ))  # fmt: skip

        names = Names(session, who)
        old = None if replaces is None else to_replace(session, who, replaces, ADDED_VERSION)
        before = _sent_before(session, who, sha256_hex(file.data))
        if before is not None:
            waits = before.status is ImportStatus.STAGED
            return answered(before, "already_waiting" if waits else "already_saved")
        if old is None:
            check_room(session, who)
        else:
            service.discard(old.id)
        try:
            imp = service.stage(file, added=True)
        except ImportError_ as e:
            raise _refused(str(e)) from None
        preview = keep(session, who, service, imp, old)
        done = answered(imp, "waiting", preview)
        session.commit()
    if old is not None:  # a batch sent after it may have named its rows
        kick_if_work(None, calling.current.get().db, settings())
    return done
