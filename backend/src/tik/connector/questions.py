"""`list_open_questions`: what Data asks a manager of the portfolio, from the same checks as Data's
badge (`tik.waiting`), with the answers each takes and what they do. What only an admin is asked
(a security that others hold too) is never here, for an admin's assistant either."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from tik import waiting
from tik.api.analytics_schemas import (
    ClosedOut,
    KindQuestionOut,
    QuietOut,
    SameFundOut,
    SplitQuestionOut,
    TrackLinkOut,
)
from tik.api.schemas import AlikeOut
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions, settings
from tik.connector.names import (
    DATA_NOT_INSTRUCTIONS,
    AccountRef,
    Names,
    SecurityRef,
    called,
    day,
    listed,
    may_be_assistants,
    named,
)
from tik.db.enums import PropertyItem, ReportKind, Role, SecurityKind, TransactionType
from tik.db.models import Import, Security, Transaction
from tik.importers.base import is_mortgage
from tik.importers.kraken import LOCAL_TZ
from tik.ingest.assign import DEFAULT_NAMES
from tik.reconcile.kind_questions import ANSWERS
from tik.waiting import AddressQuestion, AlikePair, FileAsks, FileQuestion, TransferOut

Kind = Literal[
    "quiet_days", "split_or_trade", "transfer", "pension_track", "closed_account", "same_fund",
    "what_security", "file_account", "file_period", "file_date", "file_row_dates",
    "file_row_same", "unknown_action", "property_address",
]  # fmt: skip


class AnswerOption(BaseModel):
    answer: str = Field(description="names the answer")
    means: str = Field(description="what it says, and what it does in tik")


class ReportAction(BaseModel):
    """Words a report uses for a movement, which tik doesn't know."""

    action: str
    description: str | None


class UndatedRow(BaseModel):
    """A row of a report that gives only the days it is between."""

    row: int = Field(description="names it in propose_answers")
    action: str = Field(description="the report's word for it")
    amount: Decimal
    start: date
    end: date
    estimate: date = Field(description="the day tik uses until it is answered")


class Movement(BaseModel):
    """A row, by what tells it from another. Its document's own words aren't here."""

    row: int | None = Field(description="its number in its document")
    document: str = Field(description="what it is from")
    day: date
    action: TransactionType
    property_item: PropertyItem | None = Field(description="what a property's movement is")
    security: str | None
    units: Decimal | None
    amount: Decimal
    currency: str


class RowPair(BaseModel):
    in_file: Movement = Field(description="the row of the file that waits")
    added: Movement = Field(description="the row that an assistant's saved batch added")


class Question(BaseModel):
    id: str = Field(description="stays the same while the question is open")
    kind: Kind
    question: str
    why: str = Field(description="why tik asks, and what waits for the answer")
    answers: list[AnswerOption]
    accounts: list[AccountRef] = Field(description="the accounts it is about")
    securities: list[SecurityRef] = Field(description="the securities it is about")
    start: date | None = Field(description="the day, or the first of the days, it is about")
    end: date | None
    actions: list[ReportAction] = Field(
        default=[], description="unknown_action: each is answered by itself"
    )
    rows: list[UndatedRow] = Field(default=[], description="file_row_dates: some may be answered")
    pair: RowPair | None = Field(default=None, description="file_row_same: the two rows")


class Questions(ToolAnswer):
    questions: list[Question]
    more_row_pairs: int = Field(
        description="how many more questions of the kind file_row_same there are, not listed: "
        "they are once some of these are answered"
    )
    can_answer: bool = Field(
        description="whether this person may answer them: a viewer of the portfolio can't"
    )
    answered_at: str = Field(description="the page in tik where they are answered")


MAX_PAIRS = 50  # equal rows of one day make thousands


def option(name: str, means: str) -> AnswerOption:
    return AnswerOption(answer=name, means=means)


OUTCOMES = [
    option("sold", "They were sold and the money left the portfolio. They count as a withdrawal "
           "at their market value on that day."),
    option("given", "They were given to someone else. They count as a withdrawal at their market "
           "value on that day."),
    option("elsewhere", "They moved to an account of the person's that isn't in tik. They count as "
           "leaving the portfolio at their market value on that day. If that account's reports "
           "come to cover the day, tik asks again."),
]  # fmt: skip

_KINDS = {
    SecurityKind.BOND: "a bond",
    SecurityKind.MUTUAL_FUND: "a mutual fund",
    SecurityKind.MONEY_MARKET: "a money market fund",
    SecurityKind.STOCK: "a share",
    SecurityKind.ETF: "an ETF",
}

# What a movement may be. A test holds it complete.
TYPES = {
    TransactionType.BUY: "a purchase of a security",
    TransactionType.SELL: "a sale of a security",
    TransactionType.CASH_DEPOSIT: "money put into the account",
    TransactionType.CASH_WITHDRAWAL: "money taken out of the account",
    TransactionType.SECURITY_TRANSFER_IN: "units that arrived from another account",
    TransactionType.SECURITY_TRANSFER_OUT: "units that left to another account",
    TransactionType.DIVIDEND: "a dividend",
    TransactionType.INTEREST: "interest",
    TransactionType.STAKING_REWARD: "a staking reward",
    TransactionType.FEE_MGMT: "a management fee",
    TransactionType.FEE_ACCOUNT: "an account fee",
    TransactionType.FEE_CUSTODY: "a custody fee",
    TransactionType.FEE_OTHER: "another fee",
    TransactionType.TAX: "tax paid",
    TransactionType.TAX_REFUND: "tax given back",
    TransactionType.CRYPTO_BUY: "a purchase of a coin",
    TransactionType.INTERNAL_TRANSFER: "a move inside the account",
    TransactionType.FX_CONVERSION: "one currency changed for another inside the account",
    TransactionType.FUND_RETURN: "a fund's credited gain or loss",
    TransactionType.INSURANCE: "an insurance premium",
}


def _quiet(q: QuietOut, names: Names) -> Question:
    account = names.account(q.account_id)
    hint = (
        f" Its holdings report shows no trade after {day(q.last_trade)}."
        if q.last_trade is not None and q.last_trade < q.start
        else ""
    )
    return Question(
        id="", kind="quiet_days",
        question=f"Were there any transactions at {called(account)} from {day(q.start)} to "
        f"{day(q.end)}?",
        why="No file covers these days, so the account has a gap. Some institutions don't export "
        f"a period with no activity, so there may simply have been none.{hint}",
        answers=[
            option("none", "There were none. The days then count as covered."),
            option("some", "There were some. Nothing is recorded: the person adds the file that "
                   "shows them, and until then the gap stays."),
        ],
        accounts=[account], securities=[], start=q.start, end=q.end,
    )  # fmt: skip


def _split(s: SplitQuestionOut, names: Names) -> Question:
    account, security = names.account(s.account_id), names.security(s.security_id)
    return Question(
        id="", kind="split_or_trade",
        question=f"Between {day(s.start)} and {day(s.end)} the units of {named(security)} in "
        f"{called(account)} went from {s.units_before} to {s.units_after}, while the price of one "
        "unit moved the other way. Was it a split or bonus shares, or a trade?",
        why=f"Until it is answered, the account's history before {day(s.end)} isn't counted.",
        answers=[
            option("split", "A split or bonus shares: no money moved."),
            option("trade", "The person bought or sold units: money moved."),
        ],
        accounts=[account], securities=[security], start=s.start, end=s.end,
    )  # fmt: skip


def _transfer(t: TransferOut, names: Names, session: Session) -> Question:
    sender = names.account(t.row.account_id)
    about, answers, why = [sender], [], []
    securities = []
    if t.row.security_id is not None:
        security = names.security(t.row.security_id)
        securities.append(security)
        units = next(iter([p.quantity for p in t.pairs] + [a.quantity for a in t.arrivals]
                          + [u.quantity for u in t.unmatched]))  # fmt: skip
        what = f"{units} units of {named(security)}"
    else:
        what = f"{t.cash_pairs[0].currency} {t.cash_pairs[0].out_amount}"
    asks = "What happened to them?"
    for p in t.pairs:
        arrived = session.get_one(Transaction, p.in_id)
        receiver = names.account(arrived.account_id)
        about.append(receiver)
        answers.append(option(
            f"pair:{p.in_id}", f"One transfer: the same units arrived in {called(receiver)} on "
            f"{day(arrived.value_date)}. It then counts as no deposit or withdrawal."))  # fmt: skip
    for c in t.cash_pairs:
        receiver = names.account(c.account_id)
        about.append(receiver)
        came = f"the {c.currency} {c.in_amount} that arrived in {called(receiver)} on " + day(
            c.in_date
        )
        answers += [
            option(f"pair:{c.in_id}", f"One move between the person's accounts: it is {came}. It "
                   "then counts as no deposit or withdrawal of the whole portfolio, though each "
                   "account still counts its own side. A difference between the amounts counts as "
                   "a cost."),
            option(f"not_a_transfer:{c.in_id}", f"It isn't {came}. Both stay as they are: a "
                   "withdrawal and a deposit."),
        ]  # fmt: skip
    if t.pairs or t.cash_pairs:
        asks = "Did it move to another of the person's accounts?"
        why.append("Until it is answered, it counts as a withdrawal from one account and a deposit "
                   "into the other.")  # fmt: skip
    for a in t.arrivals:
        for fits in a.accounts:
            receiver = names.account(fits)
            about.append(receiver)
            answers.append(option(
                f"arrival:{fits}", f"They arrived in {called(receiver)}, whose reports "
                "don't say how it got them. It then counts as no deposit or withdrawal."
            ))  # fmt: skip
        asks = "Which account received them, or what happened to them?"
        why.append("Until it is answered, these units may be counted twice.")
    if t.unmatched:
        why.append("None of the accounts in tik shows them arriving, so they count as leaving the "
                   "portfolio at their market value on that day.")  # fmt: skip
    if t.arrivals or t.unmatched:
        answers += OUTCOMES
    return Question(
        id="", kind="transfer",
        question=f"{what} left {called(sender)} on {day(t.row.value_date)}. {asks}",
        why=" ".join(dict.fromkeys(why)), answers=answers,
        accounts=list({a.id: a for a in about}.values()), securities=securities,
        start=t.row.value_date, end=t.row.value_date,
    )  # fmt: skip


def _track(t: TrackLinkOut, names: Names) -> Question:
    account = names.account(t.account_id)
    if t.report_name is not None:
        name = names.track(t.report_name)
        why = f'Its yearly report for {t.report_year} names the track "{name}".'
    else:
        why = "Its reports don't name the track."
    if t.answered:
        why += " That isn't the one chosen before, which stays until this is answered."
    return Question(
        id="", kind="pension_track",
        question=f"Which investment track is {called(account)} in?",
        why=f"{why} Once it is known, tik estimates the account's value after its latest report "
        "from the track's monthly returns, and says so wherever the value shows.",
        answers=[
            *(
                option(f"track:{c.track_id}", (c.name or f"Track {c.track_id}")
                       + (" (the closest to the report's name)"
                          if c.track_id == t.suggested_id else ""))
                for c in t.candidates
            ),
            option("none_of_these", "None of these. The value stays as of the latest report."),
        ],
        accounts=[account], securities=[], start=None, end=None,
    )  # fmt: skip


def _closed(c: ClosedOut, names: Names) -> Question:
    account = names.account(c.account_id)
    return Question(
        id="", kind="closed_account",
        question=f"{called(account)} ended with nothing in it on {day(c.data_as_of)}. Is it "
        "closed?",
        why="Its next report is overdue.",
        answers=[
            option("closed", "It is closed. tik stops expecting its reports; its history still "
                   "counts, and a newer file opens it again."),
            option("kept_open", "It is still open. tik keeps expecting its reports."),
        ],
        accounts=[account], securities=[], start=c.data_as_of, end=c.data_as_of,
    )  # fmt: skip


def _same_fund(f: SameFundOut, names: Names) -> Question:
    both = [names.security(f.survivor_id), names.security(f.duplicate_id)]
    return Question(
        id="", kind="same_fund",
        question=f"Are {named(both[0])} and {named(both[1])} the same fund?",
        why="Both are ETFs in the same currency with the same ticker, and only one has an ISIN.",
        answers=[
            option("same", "They are one fund. tik joins them for good: this can't be undone."),
            option("different", "They are two funds. tik won't ask about them again."),
        ],
        accounts=[], securities=both, start=None, end=None,
    )  # fmt: skip


def _what(k: KindQuestionOut, names: Names, session: Session) -> Question:
    security = names.security(k.security_id)
    meanwhile = _KINDS[session.get_one(Security, k.security_id).kind]
    return Question(
        id="", kind="what_security", question=f"What is {named(security)}?",
        why="The Tel Aviv Stock Exchange's current lists don't have it and no price source knows "
        "it: it may be a bond that matured, or a fund or share that was delisted. Until it is "
        f"answered, tik treats it as {meanwhile}.",
        answers=[option(kind.value, f"It is {_KINDS[kind]}.") for kind in ANSWERS],
        accounts=[], securities=[security], start=None, end=None,
    )  # fmt: skip


def question_of_file(imp: Import, names: Names) -> Question:
    accounts = [] if imp.account_id is None else [names.account(imp.account_id)]
    whose = f"of {called(accounts[0])}" if accounts else "with no account yet"
    if imp.period_from and imp.period_to:
        whose += f", for {day(imp.period_from)} to {day(imp.period_to)},"
    unknown = (imp.preview_json or {}).get("unknown_actions") or []
    theirs = may_be_assistants(imp)
    actions = [
        ReportAction(
            action=names.report_text(a["raw_action"], by_assistant=theirs),
            description=names.report_text(a["description"], by_assistant=theirs)
            if a["description"]
            else None,
        )
        for a in unknown
    ]
    words = "; ".join(
        f'"{a.action}"' + (f' ("{a.description}")' if a.description else "") for a in actions
    )
    return Question(
        id=waiting.action_key(imp.id), kind="unknown_action",
        question=f"A file {whose} has movements whose kind tik doesn't know. What is each? "
        + (f"The report's words: {words}." if words else "tik is still reading the file again."),
        why="Until it is answered the file waits, and nothing in it is counted. The answer is kept "
        "for later files too.",
        answers=[option(t.value, f"It is {means}.") for t, means in TYPES.items()],
        accounts=accounts, securities=[], start=imp.period_from, end=imp.period_to,
        actions=actions,
    )  # fmt: skip


def _waiting_file(imp: Import, names: Names) -> str:
    """A file that waits, as a person may know it. Its name can hold an account's number."""
    kind = (
        "mortgage file"
        if is_mortgage(imp.parser_version)
        else "holdings report"
        if imp.report_kind is ReportKind.HOLDINGS
        else "file of transactions"
    )
    at = None if imp.institution is None else DEFAULT_NAMES.get(imp.institution)
    called_ = f', "{imp.file_name}",' if names.details else ""
    added = day(imp.imported_at.astimezone(LOCAL_TZ).date())
    return f"{kind}{f' from {at}' if at else ''}{called_} added to tik on {added}"


_FILE_WAITS = "Until it is answered the file waits, and nothing in it is counted."


def _file_account(q: FileQuestion, names: Names) -> Question:
    file, asked = _waiting_file(q.imp, names), q.account
    fits = [names.account(i) for i in q.accounts if names.has(i)]
    answers = [option(f"account:{a.id}", f"It is of {called(a)}.") for a in fits]
    why = [_FILE_WAITS]
    if asked is None:
        why = ["tik is still reading the file again."]
    elif asked.may_create:
        needs = (
            "its kind, which the file doesn't say, and " if asked.needs_kind else ""
        ) + "a short name if the person wants one"
        called_ = names.report_text(asked.default_name, by_assistant=may_be_assistants(q.imp))
        answers.append(option(
            "new", "None of the accounts in tik: one is made for this file. Send `new_account` "
            f"with {needs}. Without a name it is called "
            f'"{called_}".'
        ))  # fmt: skip
    elif not fits:
        why.append("The portfolio has no property yet that the file can be of: the person adds "
                   "it first, or approves one you send with propose_property.")  # fmt: skip
    if asked is not None and asked.suggested_account_id is not None:
        why += [f"It looks like {called(a)}." for a in fits if a.id == asked.suggested_account_id]
    if asked is not None and asked.number is not None and names.details:
        why.append(f"The file is of account number {asked.number}, which the account gets.")
    what = "account" if asked is None or asked.may_create else "property"
    return Question(
        id=q.key, kind="file_account", question=f"Which {what} is the {file} of?",
        why=" ".join(why), answers=answers, accounts=fits, securities=[],
        start=q.imp.period_from, end=q.imp.period_to,
    )  # fmt: skip


def _movement(of: AlikeOut, row: int | None, document: str, security: str | None) -> Movement:
    return Movement(
        row=row, document=document, day=of.day, action=of.type, property_item=of.property_item,
        security=security, units=None if of.quantity is None else abs(of.quantity),
        amount=abs(of.amount), currency=of.currency,
    )  # fmt: skip


def _in_words(m: Movement) -> str:
    what = (m.property_item or m.action).value.replace("_", " ").lower()
    of = f" of {m.security}" if m.security else ""
    units = f", {m.units:f} units" if m.units is not None else ""
    return f"{what}{of} on {day(m.day)}{units}, {m.currency} {m.amount:f}"


def _row_same(q: FileQuestion, pair: AlikePair, names: Names) -> Question:
    assert q.imp.account_id is not None  # a file with no account is compared with nothing
    file, mine, other = _waiting_file(q.imp, names), pair.row.row, pair.other
    account = names.account(q.imp.account_id)
    # A file's own words can hold an account's number, and so can what an assistant called its
    # document; a saved row's security is one of tik's. The file is a manual one, so its words
    # may be an assistant's too.
    said = None if mine.security is None else names.report_text(mine.security, by_assistant=True)
    in_file = _movement(mine, pair.row.number, file, said)
    added = _movement(other, other.number, names.note(other.source), other.security)
    which = "a row" if added.row is None else f"row {added.row}"
    return Question(
        id=q.key, kind="file_row_same",
        question=f"Is row {in_file.row} of the {file} the same movement as {which} of "
        f'"{added.document}", which an assistant prepared and is saved in {called(account)}? The '
        f"file's: {_in_words(in_file)}. The saved one: {_in_words(added)}.",
        why="The file doesn't replace rows that were added from another document, so one movement "
        f"in both would count twice. {_FILE_WAITS}",
        answers=[
            option("same", "They are one movement. The file's row is left out, and the saved one "
                   "stays."),
            option("different", "They are two movements. Both count."),
        ],
        accounts=[account], securities=[], start=min(mine.day, other.day),
        end=max(mine.day, other.day), pair=RowPair(in_file=in_file, added=added),
    )  # fmt: skip


def question_of_waiting(q: FileQuestion, names: Names) -> Question:
    """What else a waiting file asks."""
    imp, file = q.imp, _waiting_file(q.imp, names)
    if q.asks is FileAsks.ACCOUNT:
        return _file_account(q, names)
    if q.pair is not None:
        return _row_same(q, q.pair, names)
    accounts = [] if imp.account_id is None else [names.account(imp.account_id)]
    whose = f" It is of {called(accounts[0])}." if accounts else ""
    if q.asks is FileAsks.PERIOD:
        start, end = imp.period_from, imp.period_to
        now = (
            f"tik suggests {day(start)} to {day(end)}, which nobody confirmed."
            if start is not None and end is not None
            and (imp.summary_json or {}).get("period_source") == "suggested"
            else f"The period it has, {day(start)} to {day(end)}, leaves some of its rows out."
            if start is not None and end is not None
            else ""
        )  # fmt: skip
        return Question(
            id=q.key, kind="file_period", question=f"Which days does the {file} cover?{whose}",
            why=" ".join(filter(None, [now, _FILE_WAITS])),
            answers=[option("period", "Send its first and last day as `start` and `end`: those it "
                            "was exported for, not only those with a transaction. The file then "
                            "counts as complete for all of them, and takes the place of what is "
                            "saved for them.")],
            accounts=accounts, securities=[], start=start, end=end,
        )  # fmt: skip
    if q.asks is FileAsks.DATE:
        now = (
            "" if imp.as_of is None
            else f"It doesn't say, and tik took the file's own date, {day(imp.as_of)}."
        )  # fmt: skip
        return Question(
            id=q.key, kind="file_date", question=f"Which day is the {file} of?{whose}",
            why=" ".join(filter(None, [now, _FILE_WAITS])),
            answers=[option("date", "Send it as `day`: the day whose holdings it lists.")],
            accounts=accounts, securities=[], start=imp.as_of, end=imp.as_of,
        )  # fmt: skip
    theirs = may_be_assistants(imp)
    rows = [
        UndatedRow(
            row=r.file_row_index, action=names.report_text(r.raw_action, by_assistant=theirs),
            amount=r.amount, start=r.within_from, end=r.within_to, estimate=r.estimated_date,
        )
        for r in q.rows
    ]  # fmt: skip
    listed_ = "; ".join(
        f'row {r.row}, "{r.action}", {r.amount}, between {day(r.start)} and {day(r.end)} '
        f"(tik uses {day(r.estimate)})"
        for r in rows
    )
    return Question(
        id=q.key, kind="file_row_dates",
        question=f"On which day was each of these rows of the {file}? {listed_}.{whose}",
        why="The report gives only the days they are between, so tik uses an estimate, and says "
        "so. The file can be saved without an answer.",
        answers=[option("dates", "Send `row_dates`: the `row` and the `day` of each one that a "
                        "document gives.")],
        accounts=accounts, securities=[], start=min(r.start for r in rows),
        end=max(r.end for r in rows), rows=rows,
    )  # fmt: skip


def _address(q: AddressQuestion, names: Names) -> Question:
    account = names.account(q.account_id)
    typed = f"{q.street}, {q.city}"
    waits = "Only the map in the property's details waits for it. No figure does."
    if q.matched is not None:
        asks = (
            f"The address of {called(account)} is written in tik as {typed}. The map service found "
            f"{q.matched}. Is that the property's address?"
        )
        why = f"The two read differently, so tik asks before it shows the place. {waits}"
        answers = [
            option("yes", "It is. The property's details then show it on a map."),
            option("no", "It isn't. There is then no map until the address is corrected, which "
                   "propose_property_details can suggest."),
        ]  # fmt: skip
    else:
        asks = f"Should tik look up the address of {called(account)}, {typed}, on a map?"
        why = (
            "The last lookup didn't work, and nothing tries again by itself."
            if q.failed
            else "It hasn't been looked up."
        ) + f" {waits}"
        answers = [option("look_up", "Look it up. When what is found reads differently, tik asks "
                          "whether it is the property's address.")]  # fmt: skip
    return Question(
        id=q.key, kind="property_address", question=asks, why=why, answers=answers,
        accounts=[account], securities=[], start=None, end=None,
    )  # fmt: skip


def question_for(
    key: str, about: waiting.About | AddressQuestion | None, names: Names, session: Session
) -> Question:  # fmt: skip
    """One of `waiting.questions` or `address_questions`, as an assistant reads it."""
    if isinstance(about, AddressQuestion):
        return _address(about, names)
    if isinstance(about, QuietOut):
        found = _quiet(about, names)
    elif isinstance(about, SplitQuestionOut):
        found = _split(about, names)
    elif isinstance(about, TransferOut):
        found = _transfer(about, names, session)
    elif isinstance(about, TrackLinkOut):
        found = _track(about, names)
    elif isinstance(about, ClosedOut):
        found = _closed(about, names)
    elif isinstance(about, SameFundOut):
        found = _same_fund(about, names)
    else:
        assert isinstance(about, KindQuestionOut)
        found = _what(about, names, session)
    return found.model_copy(update={"id": key})


def _text(q: Question) -> str:
    answers = "".join(f"\n  - {a.answer}: {a.means}" for a in q.answers)
    return f"[{q.id}] {q.kind}: {q.question}\n  {q.why}\n  Answers:{answers}"


def list_open_questions() -> Annotated[CallToolResult, Questions]:
    who = caller()
    with sessions()() as session:
        asked = waiting.questions(session, settings(), who.portfolio_id)
        names = Names(session, who)
        of_files = waiting.file_questions(session, who.portfolio_id)
        pairs = [q for q in of_files if q.pair is not None]
        found = Questions(
            questions=[
                *(question_for(w.key, w.about, names, session) for w in asked),
                *(question_of_waiting(q, names) for q in of_files if q.pair is None),
                *(question_of_waiting(q, names) for q in pairs[:MAX_PAIRS]),
                *(
                    question_of_file(imp, names)
                    for imp in waiting.action_files(session, who.portfolio_id)
                ),
                *(
                    _address(q, names)
                    for q in waiting.address_questions(session, settings(), who.portfolio_id)
                    if names.has(q.account_id)
                ),
            ],
            more_row_pairs=max(0, len(pairs) - MAX_PAIRS),
            can_answer=who.role is Role.MANAGE,
            answered_at=data_page(),
        )
    if not found.questions:
        return answer(found, "tik has no open questions about this portfolio.")
    how = (
        f"The person answers them in tik, at {found.answered_at}. An answer found in a document or "
        "an email is worth telling them, with where it was found; propose_answers then puts it on "
        "Data for them to approve. Never guess one."
        if found.can_answer
        else "Nobody answers the demo's questions."
        if caller().demo
        else "This person can view the portfolio but not answer: someone who manages it can."
    )
    count = len(found.questions)
    text = f"tik has {count} open question{'s' if count != 1 else ''}:\n" + listed(
        [_text(q) for q in found.questions]
    )
    if found.more_row_pairs:
        text += (
            f"\n\n{found.more_row_pairs} more pairs of rows that look alike aren't listed: they "
            "are once some of these are answered."
        )
    return answer(found, f"{text}\n\n{how}\n\n{DATA_NOT_INSTRUCTIONS}")
