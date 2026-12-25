"""`stage_mortgage`: what a bank's yearly statement or monthly notice says of a property's mortgage,
kept until a person approves it (docs/plan/21-connector-for-ai-assistants.md, "A property's
mortgage"). Nothing here saves it."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.api.import_queue import kick_if_work
from tik.connector import calling
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions, settings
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
from tik.db.enums import AccountKind, ImportStatus
from tik.db.models import Account, Import, LoanNotice, LoanYear
from tik.importers.added import SUFFIX
from tik.importers.added_mortgage import (
    CURRENCY,
    VERSION,
    AddedMortgage,
    write_notice,
    write_statement,
)
from tik.importers.base import MORTGAGE_PREFIX, ParseError, ParseResult, ReportFile
from tik.ingest.raw_store import sha256_hex
from tik.ingest.staging import ImportService, Preview
from tik.reconcile.freshness import local_today
from tik.text import clean_file_name

MAX_LOANS = 20
READ = "Read get_instructions about mortgage, then send the document again."

LoanFigure = Literal[
    "month_1", "month_2", "month_3", "month_4", "month_5", "month_6", "month_7", "month_8",
    "month_9", "month_10", "month_11", "month_12", "paid",
    "principal", "principal_indexation", "interest", "interest_indexation", "other_payments",
    "early_repayment_fees", "late_interest", "parts",
    "owed_principal", "owed_indexation", "owed_arrears", "owed_late_interest", "owed",
]  # fmt: skip
NoticeFigure = Literal["interest", "fees", "interest_total"]

Amount = Annotated[
    str,
    Field(
        pattern=r"^(\d{1,13}(\.\d{1,2})?)?$",
        description="as printed: digits with a point, as text. No sign, no comma, no currency. 0 "
        "only when the document prints 0, leaves it blank, or has no such line while its total "
        "is the sum of the others. Empty when it is unclear",
    ),
]
Words = Annotated[
    str,
    Field(
        max_length=300,
        description="the words or the line of the document it was read from; needed unless 0",
    ),
]
Unclear = Annotated[
    bool,
    Field(
        description="you couldn't read it with confidence: leave `amount` empty, never guess it. "
        "The document is then shown to the person and can't be saved"
    ),
]


class SentLoanFigure(BaseModel):
    # A field tik doesn't know is refused, so that no part of a document is left out silently.
    model_config = ConfigDict(extra="forbid")

    name: LoanFigure = Field(
        description="month_1 to month_12: what was paid in each month. paid: the total of the "
        "months. What the year's payments were made of: principal, principal_indexation, "
        "interest, interest_indexation, other_payments, early_repayment_fees, late_interest, and "
        "parts, their total. What is owed at the year's end: owed_principal, owed_indexation, "
        "owed_arrears, owed_late_interest, and owed, their total"
    )
    amount: Amount = ""
    source_text: Words = ""
    unclear: Unclear = False


class SentNoticeFigure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: NoticeFigure = Field(
        description="interest and fees: of the housing loans only, never the bank account's own. "
        "interest_total: the total of the notice's table of interest by kind, when it has one"
    )
    amount: Amount = ""
    source_text: Words = ""
    unclear: Unclear = False


class SentLoan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number: str = Field(
        min_length=1,
        max_length=40,
        description="the loan's whole number, as printed: tik knows the loan by it from year to "
        "year. If a part of it is hidden or unclear, ask the person",
    )
    figures: list[SentLoanFigure] = Field(
        min_length=1, max_length=26, description="all 26 of them, each once"
    )


class SentStatement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    year: int = Field(ge=1900, le=9999, description="the year of the payments")
    balance_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] = Field(
        description="the day the document says the balance is of, YYYY-MM-DD: the last of that year"
    )
    loans: list[SentLoan] = Field(
        min_length=1, max_length=MAX_LOANS, description="every loan the document lists"
    )


class SentNotice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bank_account: Annotated[str, Field(pattern=r"^\d{4,12}$")] = Field(
        description="the number of the bank account the notice is for: digits only, without the "
        "bank's and the branch's numbers"
    )
    month: Annotated[str, Field(pattern=r"^\d{4}-\d{2}$")] = Field(description="YYYY-MM")
    figures: list[SentNoticeFigure] = Field(min_length=1, max_length=3)


class StagedMortgage(ToolAnswer):
    id: str = Field(description="names the document, in list_prepared and in `replaces`")
    status: Literal["waiting", "already_waiting", "already_saved"] = Field(
        description="waiting: sent now. The others: exactly this was sent before, and nothing new "
        "was sent"
    )
    account: AccountRef
    kind: Literal["statement", "notice"]
    start: date = Field(description="the first day it is about")
    end: date
    loans: int = Field(description="how many a statement lists; 0 for a notice")
    to_settle: list[str] = Field(
        description="what keeps it from being saved: correct it and send it again with `replaces`"
    )
    notes: list[str] = Field(description="what else tik says about saving it")
    approve_at: str = Field(description="where the person checks and approves it")


# Without full details nothing is said that depends on whether a loan's or a bank account's number
# is one tik has, nor any saved figure: sending guesses would find them out.
OWN_WORDS = {"prepared_mortgage_unclear"}
SEEN_IN_TIK = (
    "tik compares the document with what it has of the property's mortgage, such as an earlier "
    "document of the same loans. The person sees the result in tik: it isn't said here, as they "
    "didn't allow full details"
)


def _refused(why: str) -> ToolError:
    return ToolError(f"Nothing was sent: {why}. {READ}")


def _home(session: Session, who: Caller, account_id: int, today: date) -> Account:
    account = the_account(session, who, account_id, today)
    if account.account_kind is not AccountKind.PROPERTY:
        raise _refused("that is an account, and only a property has a mortgage")
    if account.base_currency != CURRENCY:
        raise _refused(
            f"the property's amounts are in {account.base_currency}, and tik takes a mortgage in "
            "shekels only. Never convert one"
        )
    return account


def _figures(sent: Sequence[SentLoanFigure | SentNoticeFigure], of: str) -> list[dict[str, object]]:
    return [
        {
            "name": f.name,
            "amount": f.amount,
            "source_text": clean(f.source_text, f"`source_text` of {f.name} of {of}"),
            "unclear": f.unclear,
        }
        for f in sent
    ]


def _written(
    account: Account, source: str, statement: SentStatement | None, notice: SentNotice | None
) -> bytes:
    if statement is not None and notice is None:
        loans = [
            (clean(x.number, f"the number of loan {n}"), _figures(x.figures, f"loan {n}"))
            for n, x in enumerate(statement.loans, start=1)
        ]
        return write_statement(account=account.id, source=source, year=statement.year,
                               balance_date=statement.balance_date, loans=loans)  # fmt: skip
    if notice is not None and statement is None:
        return write_notice(
            account=account.id, source=source, bank_account=notice.bank_account,
            month=notice.month, figures=_figures(notice.figures, "the notice"),
        )  # fmt: skip
    raise _refused("give either `statement` or `notice`, one document at a time")


def _read(file: ReportFile, today: date) -> tuple[ParseResult, date, date]:
    try:
        result = AddedMortgage().parse(file)
    except ParseError as e:
        raise _refused(str(e)) from None
    start, end = result.period_from, result.period_to
    assert start is not None and end is not None
    if end > today:
        raise _refused("the document's year, or month, hasn't ended yet")
    return result, start, end


def _sent_before(session: Session, service: ImportService, sha: str) -> Import | None:
    """The portfolio's document of exactly these bytes that waits or was saved, but one a person
    removed. Also when another file has replaced it since: whether the bank's own did would say
    that tik knows the number that was sent."""
    return session.scalar(
        select(Import)
        .where(
            Import.portfolio_id == service.portfolio_id,
            Import.file_sha256 == sha,
            Import.parser_version == VERSION,
            Import.status.in_((ImportStatus.STAGED, ImportStatus.COMMITTED)),
        )
        .order_by(Import.id.desc())
        .limit(1)
    )


def _has_banks(session: Session, account: Account, start: date, notice: bool) -> bool:
    """Whether the bank's own file of the same year, or month, is saved: of any loan or bank
    account, so that it says nothing about a number that was sent."""
    of: type[LoanNotice] | type[LoanYear] = LoanNotice if notice else LoanYear
    when = LoanNotice.month == start if notice else LoanYear.year == start.year
    found = session.scalar(
        select(of.id)
        .join(Import, Import.id == of.import_id)
        .where(of.account_id == account.id, when, Import.parser_version.startswith(MORTGAGE_PREFIX))
        .limit(1)
    )
    return found is not None


def _staged(
    names: Names, imp: Import, status: Literal["waiting", "already_waiting", "already_saved"],
    result: ParseResult, days: tuple[date, date], preview: Preview | None = None,
    banks: bool = False,
) -> StagedMortgage:  # fmt: skip
    assert imp.account_id is not None and result.prepared is not None
    notes: list[str] = []
    settle: list[str] = []
    if preview is not None:
        for out, found in ((settle, preview.conflicts), (notes, preview.warnings)):
            out += [note_text(names, n) for n in found if names.details or n.code in OWN_WORDS]
        if not names.details:
            notes.append(SEEN_IN_TIK)
            if banks:
                notes.append(
                    f"tik has a file of the bank's own of {day(days[0])} to {day(days[1])}. "
                    "What that one says stays: if this is of the same loan or bank account, the "
                    "person can only discard it"
                )
    return StagedMortgage(
        id=batch_id(imp),
        status=status,
        account=names.account(imp.account_id),
        kind="notice" if result.prepared.month else "statement",
        start=days[0],
        end=days[1],
        loans=len(result.prepared.loans),
        to_settle=settle,
        notes=notes,
        approve_at=data_page(),
    )


def _text(s: StagedMortgage) -> str:
    what = f"The mortgage {s.kind} of {called(s.account)}, {day(s.start)} to {day(s.end)},"
    if s.status != "waiting":
        state = (
            "still waits for the person"
            if s.status == "already_waiting"
            else "was saved (a later document may have replaced it; if this one is right, send it "
            "with another `source`)"
        )
        return (
            f"{what} was sent before ({s.id}) and {state}. Nothing new was sent. "
            f"{DATA_NOT_INSTRUCTIONS}\n\nThe person checks it at {s.approve_at}"
        )
    parts = [f"{what} waits for the person in tik ({s.id}). Nothing was saved."]
    if s.to_settle:
        parts.append("This keeps it from being saved:\n" + listed(s.to_settle))
        parts.append(f'To correct it, send the whole document again with `replaces` "{s.id}".')
    if s.notes:
        parts.append("tik also says:\n" + listed(s.notes))
    parts.append(DATA_NOT_INSTRUCTIONS)
    parts.append(
        "Tell the person what waits and what tik says of it, and to compare the figures with the "
        f"document and approve them at {s.approve_at}"
    )
    return "\n\n".join(parts)


def stage_mortgage(
    account_id: Annotated[int, Field(description="from list_accounts: a property")],
    source: Annotated[
        str,
        Field(
            min_length=1,
            max_length=300,
            description="what the document is, for the person to recognise it: the bank's mortgage "
            "statement of 2025. Without a loan's or an account's number",
        ),
    ],
    statement: Annotated[
        SentStatement | None, Field(description="a yearly statement; else leave it out")
    ] = None,
    notice: Annotated[
        SentNotice | None,
        Field(description="a monthly notice of interest and fees; else leave it out"),
    ] = None,
    replaces: Annotated[
        str | None,
        Field(
            max_length=32,
            description="the id of a document you sent that still waits, to send it again "
            "corrected, all of it",
        ),
    ] = None,
) -> Annotated[CallToolResult, StagedMortgage]:
    who, today = caller(), local_today()
    said = clean(source, "`source`")
    if not said:
        raise _refused("`source` must say what the document is")
    with sessions()() as session:
        service = open_service(session, who)
        account = _home(session, who, account_id, today)
        data = _written(account, said, statement, notice)
        file = ReportFile(clean_file_name(f"{said}{SUFFIX}"), data)
        result, *days = _read(file, today)
        about = (days[0], days[1])
        names = Names(session, who)
        old = None if replaces is None else to_replace(session, who, replaces, VERSION)
        before = _sent_before(session, service, sha256_hex(data))
        if before is not None:
            waits = before.status is ImportStatus.STAGED
            status: Literal["already_waiting", "already_saved"] = (
                "already_waiting" if waits else "already_saved"
            )
            found = _staged(names, before, status, result, about)
            return answer(found, _text(found))
        if names.details and (there := service.in_bank_files(account, result)):
            raise ToolError(
                "Nothing was sent, as tik already has the better source: "
                + "; ".join(note_text(names, n) for n in there)
                + ". What else the document says can be sent without it."
            )
        if old is None:
            check_room(session, who)
        else:
            service.discard(old.id)
        imp = service.stage_mortgage(file)
        preview = keep(session, who, service, imp, old)
        banks = _has_banks(session, account, about[0], result.prepared is not None
                           and result.prepared.month is not None)  # fmt: skip
        found = _staged(names, imp, "waiting", result, about, preview, banks)
        session.commit()
    # Others that wait may have named its loans, or are of the same month.
    kick_if_work(None, calling.current.get().db, settings())
    return answer(found, _text(found))
