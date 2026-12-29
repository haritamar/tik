"""`propose_answers`: what an assistant found, put on Data for a manager of the portfolio to approve
(docs/plan/21-connector-for-ai-assistants.md, "Proposed answers"). It writes to `proposals` and
nowhere else. What a proposal is about, and whether it still fits, is `tik.proposals`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import partial
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik import proposals
from tik.access import lock_portfolio, portfolio_security_ids, role_in
from tik.analytics.property_value import missing_notices
from tik.connections import lock_user
from tik.connector import questions
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions, settings
from tik.connector.names import (
    DATA_NOT_INSTRUCTIONS,
    HIDDEN,
    Names,
    called,
    day,
    listed,
    may_be_assistants,
)
from tik.connector.oauth import Caller
from tik.connector.permissions import Permission, parse
from tik.db.enums import AccountKind, Role, TransactionType
from tik.db.models import (
    Connection,
    Import,
    Portfolio,
    PortfolioTag,
    Property,
    Proposal,
    StagedTransaction,
    Transaction,
    User,
)
from tik.ingest.assign import default_name
from tik.proposals import MOST_WAITING, Answer, Asked, State
from tik.reconcile.freshness import local_today
from tik.reconcile.transfers import row_key
from tik.text import normalize_text, one_line
from tik.waiting import FileAsks, FileQuestion

REASON, SOURCE = 500, 300  # characters: the columns'
MOST_TAGS = 10  # on one security, in one proposal

Reason = Annotated[str, Field(min_length=1, max_length=REASON, description=(
    "why this is the answer, in the person's language: they read it when they approve"
))]  # fmt: skip
Source = Annotated[str, Field(min_length=1, max_length=SOURCE, description=(
    "where you found it, so that the person can check: such as 'email from the bank, 03/05/2026'"
))]  # fmt: skip


class NewFileAccount(BaseModel):
    name: str | None = Field(
        default=None, max_length=200, description="a short name the person will know it by"
    )
    kind: Literal["gemel", "gemel_lehashkaa", "hishtalmut", "brokerage"] | None = Field(
        default=None,
        description="only where the question says the file doesn't tell it: gemel (a provident "
        "fund), gemel_lehashkaa (an investment provident fund), hishtalmut (a study fund) or "
        "brokerage (an ordinary taxable account). When no document says it, ask the person",
    )


class RowDay(BaseModel):
    row: int = Field(description="the question's `row`")
    day: date


class ProposedAnswer(BaseModel):
    question_id: str = Field(max_length=100, description="the question's id in list_open_questions")
    answer: str = Field(
        default="", max_length=100,
        description="one of the answers the question takes. Left out for unknown_action, "
        "file_period, file_date and file_row_dates, whose answers have fields of their own",
    )  # fmt: skip
    types: list[str] = Field(
        default=[], max_length=200,
        description="unknown_action only: the answer for each of the question's actions, all of "
        "them, in the order it lists them",
    )  # fmt: skip
    new_account: NewFileAccount | None = Field(
        default=None, description="file_account only, with the answer `new`"
    )
    start: date | None = Field(default=None, description="file_period only: the first day")
    end: date | None = Field(default=None, description="file_period only: the last day")
    day: date | None = Field(default=None, description="file_date only")
    row_dates: list[RowDay] = Field(
        default=[], max_length=200, description="file_row_dates only: the rows you found a day for"
    )
    reason: Reason
    source: Source


class ProposedTags(BaseModel):
    security_id: int
    tags: list[Annotated[str, Field(max_length=200)]] = Field(
        min_length=1, max_length=MOST_TAGS,
        description="names of tags to add to those the security has. A name the portfolio doesn't "
        "have yet makes a new tag",
    )  # fmt: skip
    reason: Reason
    source: Source


class ProposedTagName(BaseModel):
    tag: str = Field(
        max_length=200, description="the tag's name in tik now, as the person gives it"
    )
    new_name: str = Field(max_length=200, description="its new name, up to 50 characters")
    reason: Reason
    source: Source


class ProposedPortfolio(BaseModel):
    name: str | None = Field(default=None, max_length=200, description="its new name")
    language: Literal["he", "en"] | None = Field(
        default=None,
        description="the portfolio's own language. Not the one a person reads tik in, which each "
        "chooses in tik",
    )
    reason: Reason
    source: Source


class ProposedNotices(BaseModel):
    account_id: int = Field(description="the property, from list_missing")
    reason: Reason
    source: Source


type Sent = (
    ProposedAnswer | ProposedTags | ProposedTagName | ProposedPortfolio | ProposedNotices
)  # fmt: skip


class Proposed(BaseModel):
    about: str = Field(
        description="the question's id, or the security, the tag, the portfolio or the property"
    )
    status: Literal["waiting", "refused"] = Field(
        description="waiting: for a person, in tik. refused: nothing was sent"
    )
    id: str | None = Field(description="names it in list_prepared")
    says: str = Field(description="what waits, or why it was refused")


class AllProposed(ToolAnswer):
    results: list[Proposed]
    approved_at: str = Field(description="the page in tik where the person approves them")


class Refused(Exception):
    """One proposal can't be taken; the others still are."""


@dataclass(frozen=True)
class Ready:
    subject: str
    digest: str
    question: str | None
    answer: Answer
    says: str


def _stable(session: Session, q: Asked, given: str) -> Answer:
    """The answer by what survives a rebuild."""
    name, _, what = given.partition(":")
    if not what:
        return {"answer": name}
    if name == "track":
        return {"answer": name, "track": int(what)}
    if name == "arrival":
        return {"answer": name, "account": int(what)}
    return {"answer": name, "row": row_key(session.get_one(Transaction, int(what)))}


def _types(q: Asked, sent: ProposedAnswer) -> Answer:
    assert isinstance(q.about, Import)
    actions = proposals.unknown_actions(q.about)
    if not actions:
        raise Refused("tik is reading that file again. Try in a minute.")
    if len(sent.types) != len(actions):
        raise Refused(
            f"The file has {len(actions)} unknown actions: send `types` with an answer for each, "
            "in the order list_open_questions gives them."
        )
    known = {t.value for t in questions.TYPES}
    wrong = [t for t in sent.types if t not in known]
    if wrong:
        raise Refused(f"Not an answer: {wrong[0]}. It takes: {', '.join(sorted(known))}.")
    return {"answer": "types", "types": [a | {"type": t} for a, t in zip(
        actions, sent.types, strict=True)]}  # fmt: skip


def _new_account(names: Names, q: FileQuestion, sent: ProposedAnswer) -> tuple[Answer, str]:
    asked, new = q.account, sent.new_account or NewFileAccount()
    assert asked is not None and q.imp.institution is not None
    if asked.needs_kind and new.kind is None:
        raise Refused(
            "The file doesn't say which kind of account it is, so send `new_account` with its "
            "`kind`. When no document says it, ask the person."
        )
    if not asked.needs_kind and new.kind is not None:
        raise Refused("There is one kind of account there: leave `kind` out.")
    kind = None if new.kind is None else AccountKind(new.kind)
    name = one_line(new.name or "")
    if name:
        try:
            name_to_type(names, name, by_hand="leave the name out, and tik gives it one")
        except ToolError as e:
            raise Refused(str(e).removeprefix("Nothing was sent: ")) from None
        shown, by_report = names.note(name), False
    else:  # as the person's own answer without one
        summary = q.imp.summary_json or {}
        name = default_name(q.imp.institution, kind, summary.get("account_name"))
        by_report = not may_be_assistants(q.imp)
        shown = names.report_text(name, by_assistant=not by_report)
    of_kind = "" if kind is None else f", of the kind {kind.value.replace('_', ' ')}"
    return (
        {"answer": "new", "name": name, "kind": None if kind is None else kind.value}
        | ({"by_report": True} if by_report else {}),  # for `list_prepared`: whose words it is
        f'A new account, "{shown}"{of_kind}, made for this file.',
    )


def _period(session: Session, imp: Import, start: date | None, end: date | None) -> Answer:
    from tik.api.errors import ApiError
    from tik.api.routes.imports import check_period

    if start is None or end is None:
        raise Refused("Send the first and the last day it covers, as `start` and `end`.")
    if start > end:
        raise Refused("The period starts after it ends.")
    try:
        check_period(session, imp, end)
    except ApiError as e:
        raise Refused(f"{e.message[0].upper()}{e.message[1:]}.") from None
    value = StagedTransaction.value_date
    first, last = session.execute(
        select(func.min(value), func.max(value)).where(StagedTransaction.import_id == imp.id)
    ).one()
    if first is not None and (first < start or last > end):
        raise Refused(
            f"The file has rows from {day(first)} to {day(last)}, and that period leaves some out."
        )
    return {"answer": "period", "start": start.isoformat(), "end": end.isoformat()}


def _day(imp: Import, given: date | None) -> Answer:
    from tik.api.errors import ApiError
    from tik.api.routes.imports import check_as_of

    if given is None:
        raise Refused("Send the day whose holdings it lists, as `day`.")
    try:
        check_as_of(imp, given)
    except ApiError as e:
        raise Refused(f"{e.message[0].upper()}{e.message[1:]}.") from None
    return {"answer": "date", "day": given.isoformat()}


def _row_dates(q: FileQuestion, sent: list[RowDay]) -> Answer:
    rows = {r.file_row_index: r for r in q.rows}
    if not sent:
        raise Refused("Send `row_dates`, with the `row` and the `day` of each you found.")
    if len({r.row for r in sent}) != len(sent):
        raise Refused("A row is there twice.")
    for r in sent:
        asked = rows.get(r.row)
        if asked is None:
            raise Refused(f"The question has no row {r.row}.")
        if not asked.within_from <= r.day <= asked.within_to:
            raise Refused(
                f"Row {r.row} is between {day(asked.within_from)} and {day(asked.within_to)}."
            )
    given = sorted(sent, key=lambda r: r.row)
    return {"answer": "dates", "rows": [{"row": r.row, "day": r.day.isoformat()} for r in given]}


# The fields of an answer that only one question takes: an unknown action's, then a waiting file's.
OF_ACTIONS = {"types"}
FIELDS = {
    FileAsks.ACCOUNT: {"new_account"},
    FileAsks.PERIOD: {"start", "end"},
    FileAsks.DATE: {"day"},
    FileAsks.ROW_DATES: {"row_dates"},
    FileAsks.ROW_SAME: set(),
}


def _only_its_fields(q: Asked, sent: ProposedAnswer) -> None:
    """What another question takes is never dropped silently: the answer may be meant for it."""
    takes: set[str] = set()
    if isinstance(q.about, Import):
        takes = OF_ACTIONS
    elif isinstance(q.about, FileQuestion) and not sent.answer.startswith("account:"):
        takes = FIELDS[q.about.asks]
    every = (OF_ACTIONS, *FIELDS.values())
    extra = [f for of in every for f in sorted(of) if getattr(sent, f) and f not in takes]
    if extra:
        raise Refused(f"This answer doesn't take `{'`, `'.join(extra)}`. Send it without.")


def _of_file(
    session: Session, names: Names, q: FileQuestion, sent: ProposedAnswer
) -> tuple[Answer, str, str]:
    """The answer, the question, and what the answer means."""
    if q.reading:
        raise Refused("tik is reading that file again. Try in a minute.")
    asks = questions.question_of_waiting(q, names)
    name = sent.answer
    if q.asks not in (FileAsks.ACCOUNT, FileAsks.ROW_SAME) and not name:
        [only] = asks.answers  # what it takes says the rest
        name = only.answer
    chosen = next((o for o in asks.answers if o.answer == name), None)
    if chosen is None:
        takes = ", ".join(o.answer for o in asks.answers) or "none yet"
        raise Refused(f"Not an answer to this question. It takes: {takes}.")
    if q.asks is FileAsks.ACCOUNT:
        if name == "new":
            stored, means = _new_account(names, q, sent)
        else:
            stored = {"answer": "account", "account": int(name.partition(":")[2])}
            means = chosen.means
    elif q.asks is FileAsks.PERIOD:
        stored = _period(session, q.imp, sent.start, sent.end)
        assert sent.start is not None and sent.end is not None
        means = f"It covers {day(sent.start)} to {day(sent.end)}."
    elif q.asks is FileAsks.DATE:
        stored = _day(q.imp, sent.day)
        assert sent.day is not None
        means = f"It is of {day(sent.day)}."
    elif q.asks is FileAsks.ROW_SAME:
        stored, means = {"answer": name}, chosen.means
    else:
        stored = _row_dates(q, sent.row_dates)
        means = " ".join(f"Row {r.row} is of {day(r.day)}." for r in sent.row_dates)
    return stored, asks.question, means


def _ready(
    session: Session, names: Names, asked: dict[str, Asked], sent: ProposedAnswer
) -> Ready:  # fmt: skip
    q = asked.get(sent.question_id)
    if q is None:
        raise Refused(
            "tik doesn't ask this now: it was answered, or never was one of its questions. Call "
            "list_open_questions again."
        )
    _only_its_fields(q, sent)
    if isinstance(q.about, Import):
        stored = _types(q, sent)
        said = questions.question_of_file(q.about, names).question
        means = " ".join(f"It is {questions.TYPES[TransactionType(t)]}." for t in sent.types)
    elif isinstance(q.about, FileQuestion):
        stored, said, means = _of_file(session, names, q.about, sent)
    else:
        asks = questions.question_for(q.key, q.about, names, session)
        option = next((o for o in asks.answers if o.answer == sent.answer), None)
        if option is None:
            takes = ", ".join(o.answer for o in asks.answers)
            raise Refused(f"Not an answer to this question. It takes: {takes}.")
        if sent.answer == "some":
            raise Refused(
                "That records nothing, so there is nothing to approve: tell the person, who adds "
                "the file that shows them."
            )
        stored, said, means = _stable(session, q, sent.answer), asks.question, option.means
    of_file = isinstance(q.about, Import | FileQuestion)
    if q.subject is None or (not of_file and stored not in q.offers):
        raise Refused(
            "tik can't tell this movement from another one just like it: tell the person, who "
            "answers it on Data."
        )
    return Ready(q.subject, q.digest, q.key, stored, f"{said} Your answer: {means}")


def _ready_tags(session: Session, who: Caller, held: set[int], sent: ProposedTags) -> Ready:
    # The API's own rules for a tag's name.
    from tik.api.errors import ApiError
    from tik.api.routes.tags import tag_names

    if sent.security_id not in held:
        raise Refused("The portfolio doesn't hold a security with this id.")
    try:
        wanted = tag_names(sent.tags)
    except ApiError as e:
        raise Refused(f"{e.message[0].upper()}{e.message[1:]}.") from None
    if not wanted.keys() - proposals.tags_of(session, who.portfolio_id, sent.security_id):
        raise Refused("The security has these tags already.")
    tags = list(wanted.values())
    return Ready(
        proposals.tags_subject(sent.security_id), "", None, {"answer": "tags", "tags": tags},
        f"Tags to add: {', '.join(tags)}.",
    )  # fmt: skip


def _ready_tag_name(
    session: Session, portfolio: Portfolio, names: Names, sent: ProposedTagName
) -> Ready:  # fmt: skip
    from tik.api.errors import ApiError  # the API's own rules for a tag's name, as above
    from tik.api.routes.tags import new_name

    tag = session.scalars(
        select(PortfolioTag).where(
            PortfolioTag.portfolio_id == portfolio.id,
            PortfolioTag.name_key == normalize_text(sent.tag).casefold(),
        )
    ).first()
    if tag is None:
        raise Refused(
            "The portfolio has no tag with this name. Ask the person how it is called in tik; "
            "get_allocation names the tags too, if they allowed full details."
        )
    try:
        name, _ = new_name(session, portfolio, tag, sent.new_name)
    except ApiError as e:
        raise Refused(f"{e.message[0].upper()}{e.message[1:]}.") from None
    if name == tag.name:
        raise Refused("The tag has this name already.")
    return Ready(
        proposals.tag_name_subject(tag.id), proposals.tag_digest(tag), None,
        {"answer": "tag_name", "tag_name": name, "was": tag.name},
        f'{names.note(f'A new name for the tag "{tag.name}": "{name}"')}. It stays on its '
        "securities.",
    )  # fmt: skip


def _ready_portfolio(portfolio: Portfolio, names: Names, sent: ProposedPortfolio) -> Ready:
    if sent.name is None and sent.language is None:
        raise Refused("Say its new name, its language, or both.")
    wanted: dict[str, str] = {}
    said = []
    if sent.name is not None:
        name = one_line(sent.name)
        if not name:
            raise Refused("The name is empty.")
        # Whether another of the person's portfolios has it is theirs to hear, when they approve:
        # this connection is to one portfolio, and says nothing of the others.
        if name != portfolio.name:
            wanted["name"] = name
            said.append(names.note(f'its name, "{name}"'))
    if sent.language is not None and sent.language != portfolio.locale.value:
        wanted["language"] = sent.language
        said.append(f"its language, {LANGUAGES[sent.language]}")
    if not wanted:
        raise Refused("The portfolio has these already.")
    return Ready(
        proposals.portfolio_subject(portfolio.id), "", None,
        {"answer": "portfolio", "portfolio": wanted},
        f"To change of the portfolio: {', and '.join(said)}.",
    )  # fmt: skip


LANGUAGES = {"he": "Hebrew", "en": "English"}


def _ready_notices(session: Session, names: Names, sent: ProposedNotices) -> Ready:
    details = session.get(Property, sent.account_id) if names.has(sent.account_id) else None
    if details is None:
        raise Refused("The portfolio has no property with this id. list_accounts lists them.")
    months = missing_notices(session, details, local_today())
    if not months:
        raise Refused("tik suggests adding no mortgage notice of this property now.")
    first, last = f"{months[0]:%m/%Y}", f"{months[-1]:%m/%Y}"
    which = f"for {first}" if first == last else f"from {first} to {last}"
    return Ready(
        proposals.notices_subject(details.account_id), "", None,
        {"answer": "notices", "through": months[-1].isoformat()},
        f"To stop suggesting the monthly mortgage notices of "
        f"{called(names.account(details.account_id))} that are missing {which}. One that comes to "
        "be missing later is suggested again.",
    )  # fmt: skip


def still_allowed(
    session: Session, who: Caller, needs: Permission = Permission.PREPARE
) -> None:  # fmt: skip
    """Again, now that nothing can end the connection or the person's role before the commit."""
    connection = session.get(Connection, who.connection_id)
    role = role_in(session, session.get_one(User, who.user_id), who.portfolio_id)
    if connection is None or needs not in parse(connection.allowed):
        raise ToolError("The person hasn't allowed this.")
    if role is not Role.MANAGE:
        raise ToolError("This person can view this portfolio but not change it.")


def still_waiting(
    session: Session, who: Caller, by_subject: dict[str, Asked], held: set[int], now: datetime
) -> dict[str, Proposal]:
    """The portfolio's that wait, by subject, once those that no longer fit are ended."""
    waiting = {}
    for p in proposals.waiting_for(session, who.portfolio_id):
        # One sent since `by_subject` was read may be about something newer.
        if p.created_at < now and proposals.state(session, p, by_subject, held, now) is State.GONE:
            proposals.end(p, now)
        else:
            waiting[p.subject] = p
    session.flush()
    return waiting


def save(
    session: Session, who: Caller, waiting: dict[str, Proposal], r: Ready, *, reason: str,
    source: str, now: datetime,
) -> Proposal:  # fmt: skip
    """`waiting`: the portfolio's, by subject; kept up to date."""
    reason, source = normalize_text(reason), normalize_text(source)
    if not reason or not source:
        raise Refused("Say why, and where you found it.")
    before = waiting.get(r.subject)
    if before is not None:
        if before.created_at == now:
            raise Refused("You sent another answer to the same question in this call.")
        if before.user_id != who.user_id:
            raise Refused(
                "What another member's assistant sent about this waits: a manager decides on it "
                "first."
            )
        if (before.answer, before.reason, before.source) == (r.answer, reason, source):
            return before  # sent twice
        proposals.end(before, now)
        session.flush()  # one waits per question
    elif len(waiting) >= MOST_WAITING:
        raise Refused(
            f"{MOST_WAITING} already wait, the most there can be: the person decides on some first."
        )
    sent_now = Proposal(
        portfolio_id=who.portfolio_id, user_id=who.user_id, connection_id=who.connection_id,
        subject=r.subject, asked=r.digest, question=r.question, answer=r.answer, reason=reason,
        source=source, created_at=now,
    )  # fmt: skip
    session.add(sent_now)
    session.flush()
    waiting[r.subject] = sent_now
    return sent_now


def name_to_type(names: Names, name: str, shown: str = "", *, by_hand: str) -> None:
    """Refuses a name that could be an account's number: what tik answers would tell. `by_hand`:
    what to do when no name can come from the assistant."""
    if names.details:
        return
    if HIDDEN in name:
        raise ToolError(
            f"Nothing was sent: {HIDDEN} stands for a number that the person didn't let you see, "
            "so it can't be in a name. Ask them for the whole name."
        )
    if not names.may_type(name, shown):
        raise ToolError(
            "Nothing was sent: the person didn't let you see account numbers, so this name can't "
            "come from you: it has digits, or a word, that could be one. If a name without digits "
            f"is refused too, don't try others: {by_hand}."
        )


def send_one[T](
    make: Callable[[Session, Names], tuple[Ready, T]], reason: str, source: str
) -> tuple[str, T]:
    """Keep the one proposal that `make` gives, made once nothing it reads can change any more. Its
    id in `list_prepared`, and what else `make` gave."""
    from tik.api.guard import rebuild_active  # the API imports the connector

    who, now = caller(), datetime.now(UTC)
    with sessions()() as session:
        if rebuild_active(session):
            raise ToolError("tik is rebuilding from the person's files. Try again later.")
        # Before the lock, as in `propose_answers`: it takes a while.
        asked = proposals.by_subject(proposals.asked_now(session, settings(), who.portfolio_id))
        held = portfolio_security_ids(session, who.portfolio_id)
        lock_portfolio(session, session.get_one(Portfolio, who.portfolio_id))
        lock_user(session, who.user_id)
        session.expire_all()
        still_allowed(session, who)
        ready, more = make(session, Names(session, who))
        waiting = still_waiting(session, who, asked, held, now)
        try:
            saved = save(session, who, waiting, ready, reason=reason, source=source, now=now)
        except Refused as e:
            raise ToolError(f"Nothing was sent: {e}") from None
        proposals.forget_old_ended(session, who.portfolio_id)
        session.commit()
        return f"proposal:{saved.id}", more


def propose_answers(
    answers: Annotated[
        list[ProposedAnswer],
        Field(max_length=MOST_WAITING, description="answers to questions of list_open_questions"),
    ] = [],  # noqa: B006 (the SDK reads the default into the schema, and nothing changes it)
    tags: Annotated[
        list[ProposedTags],
        Field(max_length=MOST_WAITING, description="the portfolio's own tags for securities"),
    ] = [],  # noqa: B006
    tag_names: Annotated[
        list[ProposedTagName],
        Field(max_length=MOST_WAITING, description="new names for the portfolio's own tags"),
    ] = [],  # noqa: B006
    portfolio: Annotated[
        ProposedPortfolio | None,
        Field(
            description="a new name or language for the portfolio itself, when the person asks: "
            "both in one call if both, as a later one replaces the one that waits"
        ),
    ] = None,
    stop_suggesting_notices: Annotated[
        list[ProposedNotices],
        Field(
            max_length=MOST_WAITING,
            description="properties whose monthly mortgage notices that list_missing names "
            "(mortgage_notices) can't be had, such as when the bank doesn't keep them any more: "
            "tik stops suggesting to add them",
        ),
    ] = [],  # noqa: B006
) -> Annotated[CallToolResult, AllProposed]:
    from tik.api.guard import rebuild_active  # the API imports the connector

    who, now = caller(), datetime.now(UTC)
    if not (answers or tags or tag_names or portfolio or stop_suggesting_notices):
        raise ToolError(
            "Send at least one answer, one security's tags, a tag's or the portfolio's new name, "
            "or one property's notices to stop suggesting."
        )
    found: list[tuple[str, Sent, Ready | str]] = []

    def check(about: str, sent: Sent, make: Callable[[], Ready]) -> None:
        try:
            found.append((about, sent, make()))
        except Refused as e:
            found.append((about, sent, str(e)))

    with sessions()() as session:
        if rebuild_active(session):
            raise ToolError("tik is rebuilding from the person's files. Try again later.")
        # Before the lock: this may read stored answers of the same checks Data shows, and a
        # question that closes meanwhile only ends the proposal.
        asked = proposals.asked_now(session, settings(), who.portfolio_id)
        by_key, by_subject = {q.key: q for q in asked}, proposals.by_subject(asked)
        held = portfolio_security_ids(session, who.portfolio_id)
        names = Names(session, who)
        own = session.get_one(Portfolio, who.portfolio_id)
        for a in answers:
            check(a.question_id, a, partial(_ready, session, names, by_key, a))
        for t in tags:
            check(f"security {t.security_id}", t, partial(_ready_tags, session, who, held, t))
        for n in tag_names:
            check(f"tag {names.note(one_line(n.tag))}", n,
                  partial(_ready_tag_name, session, own, names, n))  # fmt: skip
        if portfolio is not None:
            check("the portfolio", portfolio, partial(_ready_portfolio, own, names, portfolio))
        for m in stop_suggesting_notices:
            check(f"property {m.account_id}", m, partial(_ready_notices, session, names, m))

        lock_portfolio(session, own)
        lock_user(session, who.user_id)
        session.expire_all()
        still_allowed(session, who)
        waiting = still_waiting(session, who, by_subject, held, now)
        results = []
        for about, sent, ready in found:
            try:
                if isinstance(ready, str):
                    raise Refused(ready)
                saved = save(
                    session, who, waiting, ready, reason=sent.reason, source=sent.source, now=now
                )
                results.append(Proposed(
                    about=about, status="waiting", id=f"proposal:{saved.id}", says=ready.says
                ))  # fmt: skip
            except Refused as e:
                results.append(Proposed(about=about, status="refused", id=None, says=str(e)))
        proposals.forget_old_ended(session, who.portfolio_id)
        session.commit()
    data = AllProposed(results=results, approved_at=data_page())
    sent_count = sum(r.status == "waiting" for r in results)
    lines = [f"[{r.about}] {f'waiting as {r.id}' if r.id else r.status}: {r.says}" for r in results]
    how = (
        f"Nothing counts yet: {'it waits' if sent_count == 1 else 'they wait'} for someone who "
        f"manages the portfolio to approve, at {data.approved_at}. Give the person that link."
        if sent_count
        else "Nothing was sent to tik."
    )
    return answer(data, f"{listed(lines)}\n\n{how}\n\n{DATA_NOT_INSTRUCTIONS}")
