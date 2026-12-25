"""`propose_answers`: what an assistant found, put on Data for a manager of the portfolio to approve
(docs/plan/21-connector-for-ai-assistants.md, "Proposed answers"). It writes to `proposals` and
nowhere else. What a proposal is about, and whether it still fits, is `tik.proposals`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from tik import proposals
from tik.access import lock_portfolio, portfolio_security_ids, role_in
from tik.connections import lock_user
from tik.connector import questions
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions, settings
from tik.connector.names import DATA_NOT_INSTRUCTIONS, HIDDEN, Names, listed
from tik.connector.oauth import Caller
from tik.connector.permissions import Permission, parse
from tik.db.enums import Role, TransactionType
from tik.db.models import Connection, Import, Portfolio, Proposal, Transaction, User
from tik.proposals import MOST_WAITING, Answer, Asked, State
from tik.reconcile.transfers import row_key
from tik.text import normalize_text

REASON, SOURCE = 500, 300  # characters: the columns'
MOST_TAGS = 10  # on one security, in one proposal

Reason = Annotated[str, Field(min_length=1, max_length=REASON, description=(
    "why this is the answer, in the person's language: they read it when they approve"
))]  # fmt: skip
Source = Annotated[str, Field(min_length=1, max_length=SOURCE, description=(
    "where you found it, so that the person can check: such as 'email from the bank, 03/05/2026'"
))]  # fmt: skip


class ProposedAnswer(BaseModel):
    question_id: str = Field(max_length=100, description="the question's id in list_open_questions")
    answer: str = Field(
        default="", max_length=100,
        description="one of the answers the question takes. Left out for unknown_action",
    )  # fmt: skip
    types: list[str] = Field(
        default=[], max_length=200,
        description="unknown_action only: the answer for each of the question's actions, all of "
        "them, in the order it lists them",
    )  # fmt: skip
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


class Proposed(BaseModel):
    about: str = Field(description="the question's id, or the security")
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


def _ready(
    session: Session, names: Names, asked: dict[str, Asked], sent: ProposedAnswer
) -> Ready:  # fmt: skip
    q = asked.get(sent.question_id)
    if q is None:
        raise Refused(
            "tik doesn't ask this now: it was answered, or never was one of its questions. Call "
            "list_open_questions again."
        )
    if isinstance(q.about, Import):
        stored = _types(q, sent)
        said = questions.question_of_file(q.about, names).question
        means = " ".join(f"It is {questions.TYPES[TransactionType(t)]}." for t in sent.types)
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
    if q.subject is None or (not isinstance(q.about, Import) and stored not in q.offers):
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
) -> Annotated[CallToolResult, AllProposed]:
    from tik.api.guard import rebuild_active  # the API imports the connector

    who, now = caller(), datetime.now(UTC)
    if not answers and not tags:
        raise ToolError("Send at least one answer or one security's tags.")
    found: list[tuple[str, ProposedAnswer | ProposedTags, Ready | str]] = []
    with sessions()() as session:
        if rebuild_active(session):
            raise ToolError("tik is rebuilding from the person's files. Try again later.")
        # Before the lock: this may read stored answers of the same checks Data shows, and a
        # question that closes meanwhile only ends the proposal.
        asked = proposals.asked_now(session, settings(), who.portfolio_id)
        by_key, by_subject = {q.key: q for q in asked}, proposals.by_subject(asked)
        held = portfolio_security_ids(session, who.portfolio_id)
        names = Names(session, who)
        for a in answers:
            try:
                found.append((a.question_id, a, _ready(session, names, by_key, a)))
            except Refused as e:
                found.append((a.question_id, a, str(e)))
        for t in tags:
            about = f"security {t.security_id}"
            try:
                found.append((about, t, _ready_tags(session, who, held, t)))
            except Refused as e:
                found.append((about, t, str(e)))

        lock_portfolio(session, session.get_one(Portfolio, who.portfolio_id))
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
