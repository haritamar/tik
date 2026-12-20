"""Answers that a person's assistant proposed to tik's questions, and tags for a security
(docs/plan/21-connector-for-ai-assistants.md, "Proposed answers"): what each is about, whether it
still fits, and storing them. `tik.connector.proposing` takes them from an assistant;
`tik.api.routes.proposals` shows them on Data and applies those that a manager approves. A proposal
counts nowhere until then.

What a proposal is about (`subject`) and what it answers are kept by what survives a rebuild: an
account and a fingerprint (`transfers.row_key`), an account and a day, a file's id, a security's
id. Never by a transaction's id, which a rebuild changes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from tik import waiting
from tik.config import Settings
from tik.db.enums import ProposalStatus, TransferOutcome
from tik.db.models import Import, PortfolioTag, Proposal, SecurityTag, Transaction
from tik.reconcile.kind_questions import ANSWERS
from tik.reconcile.transfers import row_key
from tik.text import normalize_text
from tik.waiting import TransferOut

if TYPE_CHECKING:
    from tik.api.analytics_schemas import (
        ClosedOut,
        KindQuestionOut,
        QuietOut,
        SameFundOut,
        SplitQuestionOut,
        TrackLinkOut,
    )
    from tik.reconcile.health import AccountHealth

    type About = (
        QuietOut | SplitQuestionOut | TrackLinkOut | ClosedOut | SameFundOut | KindQuestionOut
        | TransferOut | Import
    )  # fmt: skip

MOST_WAITING = 50  # per portfolio
WAITS = timedelta(days=30)
KEPT_ENDED = (
    200  # per portfolio: those that nobody decided on, so an assistant can't fill the table
)

type Answer = dict[str, Any]


class Kind(StrEnum):
    """What a question is, as the first word of its subject."""

    QUIET = "quiet"
    SPLIT = "split"
    TRANSFER = "transfer"
    TRACK = "track"
    CLOSED = "closed"
    FUND = "fund"
    SECURITY = "kind"
    ACTIONS = "labels"
    TAGS = "tags"  # no question: tags the assistant suggests


@dataclass(frozen=True)
class Asked:
    """A question that Data asks now."""

    key: str  # `tik.waiting`'s, which `list_open_questions` gives
    subject: str | None  # None: nothing that survives a rebuild tells it from another one
    digest: str  # of what it asks, by what survives a rebuild
    shown: object  # everything a person is shown of it
    about: About
    offers: tuple[Answer, ...] = ()  # the answers it takes, where they depend on the data
    reading: bool = False  # a file whose preview is being made again: what it says may be old


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def quiet_subject(account_id: int, start: object) -> str:
    return f"{Kind.QUIET}:{account_id}:{start}"


def split_subject(account_id: int, security_id: int, start: object, end: object) -> str:
    return f"{Kind.SPLIT}:{account_id}:{security_id}:{start}:{end}"


def transfer_subject(out: Transaction) -> str:
    return f"{Kind.TRANSFER}:{row_key(out)}"


def track_subject(account_id: int) -> str:
    return f"{Kind.TRACK}:{account_id}"


def closed_subject(account_id: int) -> str:
    return f"{Kind.CLOSED}:{account_id}"


def fund_subject(one: int, other: int) -> str:
    return f"{Kind.FUND}:{min(one, other)}:{max(one, other)}"


def security_subject(security_id: int) -> str:
    return f"{Kind.SECURITY}:{security_id}"


def actions_subject(import_id: int) -> str:
    return f"{Kind.ACTIONS}:{import_id}"


def tags_subject(security_id: int) -> str:
    return f"{Kind.TAGS}:{security_id}"


def kind_of(subject: str) -> Kind:
    return Kind(subject.partition(":")[0])


def row_of(session: Session, key: str) -> Transaction | None:
    """The one row a `row_key` names; None when none has it, or more than one."""
    account, _, fingerprint = key.partition(":")
    rows = session.scalars(
        select(Transaction)
        .where(Transaction.account_id == int(account), Transaction.fingerprint == fingerprint)
        .limit(2)
    ).all()
    return rows[0] if len(rows) == 1 else None


# --- what is asked -------------------------------------------------------------------------------


def _transfer(session: Session, w: waiting.Waiting, t: TransferOut) -> Asked:
    key = row_key(t.row)
    offers: list[Answer] = []
    cash = [p.in_id for p in t.cash_pairs]
    for in_id in [p.in_id for p in t.pairs] + cash:
        arrived = row_key(session.get_one(Transaction, in_id))
        if row_of(session, arrived) is not None:
            offers.append({"answer": "pair", "row": arrived})
            if in_id in cash:
                offers.append({"answer": "not_a_transfer", "row": arrived})
    offers += [{"answer": "arrival", "account": i} for a in t.arrivals for i in a.accounts]
    if t.arrivals or t.unmatched:
        offers += [{"answer": o.value} for o in TransferOutcome
                   if o is not TransferOutcome.NOT_A_TRANSFER]  # fmt: skip
    distinct = {json.dumps(o, sort_keys=True): o for o in offers}
    moved = [str(t.row.value_date), t.row.security_id, t.row.currency,
             f"{t.row.amount_ccy.normalize():f}",
             None if t.row.quantity is None else f"{t.row.quantity.normalize():f}"]  # fmt: skip
    shown = [t.row.id, moved] + [
        [x.model_dump(mode="json") for x in found]
        for found in (t.pairs, t.cash_pairs, t.arrivals, t.unmatched)
    ]
    return Asked(
        w.key, transfer_subject(t.row) if row_of(session, key) is not None else None,
        _hash([key, moved, sorted(distinct)]), shown, t, tuple(distinct.values()),
    )  # fmt: skip


def _asked(session: Session, w: waiting.Waiting) -> Asked:
    from tik.api import analytics_schemas as out  # the API imports this module

    q = w.about
    if isinstance(q, TransferOut):
        return _transfer(session, w, q)
    assert q is not None
    shown = q.model_dump(mode="json")
    offers: list[Answer] = []
    if isinstance(q, out.QuietOut):
        subject = quiet_subject(q.account_id, q.start)
        reads: list[object] = [q.end]
        offers = [{"answer": "none"}]  # "some" records nothing: there is nothing to approve
    elif isinstance(q, out.SplitQuestionOut):
        subject = split_subject(q.account_id, q.security_id, q.start, q.end)
        reads = [q.units_before, q.units_after]
        offers = [{"answer": "split"}, {"answer": "trade"}]
    elif isinstance(q, out.TrackLinkOut):
        subject = track_subject(q.account_id)
        reads = [q.report_name, q.report_year, q.answered, q.linked_id]
        offers = [*({"answer": "track", "track": c.track_id} for c in q.candidates),
                  {"answer": "none_of_these"}]  # fmt: skip
    elif isinstance(q, out.ClosedOut):
        subject = closed_subject(q.account_id)
        reads = [q.data_as_of]
        offers = [{"answer": "closed"}, {"answer": "kept_open"}]
    elif isinstance(q, out.SameFundOut):
        subject = fund_subject(q.survivor_id, q.duplicate_id)
        reads = [q.survivor_id]
        offers = [{"answer": "same"}, {"answer": "different"}]
    else:
        assert isinstance(q, out.KindQuestionOut)
        subject = security_subject(q.security_id)
        reads = []
        offers = [{"answer": kind.value} for kind in ANSWERS]
    return Asked(w.key, subject, _hash([subject, reads]), shown, q, tuple(offers))


def unknown_actions(imp: Import) -> list[dict[str, Any]]:
    found = (imp.preview_json or {}).get("unknown_actions") or []
    return [{"raw_action": a["raw_action"], "description": a["description"]} for a in found]


def _actions(imp: Import) -> Asked:
    subject, actions = actions_subject(imp.id), unknown_actions(imp)
    return Asked(
        waiting.action_key(imp.id), subject, _hash([subject, actions]),
        [actions, imp.account_id, imp.period_from, imp.period_to], imp,
        reading=imp.preview_due is not None or not actions,
    )  # fmt: skip


def asked_now(session: Session, settings: Settings, portfolio_id: int) -> list[Asked]:
    """The questions Data asks a manager of the portfolio who isn't an admin: one about a security
    that others hold too isn't here, and nothing says why."""
    return [
        *(_asked(session, w) for w in waiting.questions(session, settings, portfolio_id)),
        *(_actions(imp) for imp in waiting.action_files(session, portfolio_id)),
    ]


def transfer_now(
    session: Session, portfolio_id: int, subject: str, healths: dict[int, AccountHealth]
) -> dict[str, Asked]:
    """The question about one transfer as it is asked now, by its subject (empty: it isn't asked):
    an answer to another question can change it (a quiet period makes an account's opening known,
    say). `healths`: the accounts' health now (`transfers.healths_of`)."""
    return by_subject(
        _asked(session, w)
        for w in waiting.transfers(session, portfolio_id, healths)
        if isinstance(w.about, TransferOut) and transfer_subject(w.about.row) == subject
    )


def by_subject(found: Iterable[Asked]) -> dict[str, Asked]:
    return {a.subject: a for a in found if a.subject is not None}


# --- whether a proposal still fits ---------------------------------------------------------------


class State(StrEnum):
    OPEN = "open"  # shown on Data
    READING = "reading"  # its file is being read again: it waits, and isn't shown meanwhile
    GONE = "gone"  # it ended: too old, or its question was answered, changed or went away


def tags_of(session: Session, portfolio_id: int, security_id: int) -> set[str]:
    """The keys (`name_key`) of the portfolio's tags on the security."""
    return set(
        session.scalars(
            select(PortfolioTag.name_key)
            .join(SecurityTag, SecurityTag.portfolio_tag_id == PortfolioTag.id)
            .where(
                PortfolioTag.portfolio_id == portfolio_id, SecurityTag.security_id == security_id
            )
        )
    )


def tagged_security(p: Proposal) -> int:
    return int(p.subject.partition(":")[2])


def state(
    session: Session, p: Proposal, asked: dict[str, Asked], held: set[int], now: datetime
) -> State:
    """`held`: the securities the portfolio has rows of."""
    if p.created_at <= now - WAITS:
        return State.GONE
    if kind_of(p.subject) is Kind.TAGS:
        security_id = tagged_security(p)
        wanted = {normalize_text(name).casefold() for name in p.answer["tags"]}
        have = tags_of(session, p.portfolio_id, security_id)
        return State.OPEN if security_id in held and wanted - have else State.GONE
    q = asked.get(p.subject)
    if q is None:
        return State.GONE
    if kind_of(p.subject) is Kind.ACTIONS:
        if q.reading:
            return State.READING
        return State.OPEN if q.digest == p.asked else State.GONE
    return State.OPEN if q.digest == p.asked and p.answer in q.offers else State.GONE


def types_agree(p: Proposal, imp: Import, others: Iterable[tuple[Proposal, Import]]) -> bool:
    """Whether the types it gives a file's actions agree with those just recorded for other files:
    a type is for every file of the institution, so a second one would undo the first."""

    def rules(p: Proposal) -> list[tuple[str, str | None, str]]:
        return [
            (
                normalize_text(t["raw_action"]),
                normalize_text(t["description"]) if t["description"] else None,
                t["type"],
            )
            for t in p.answer["types"]
        ]

    return not any(
        action == a and type_ != t and (description == d or None in (description, d))
        for other, theirs in others
        if theirs.institution == imp.institution
        for a, d, t in rules(other)
        for action, description, type_ in rules(p)
    )


def waiting_for(session: Session, portfolio_id: int) -> list[Proposal]:
    """Those nobody decided on and nothing ended yet, oldest first. `state` says which still fit."""
    return list(
        session.scalars(
            select(Proposal)
            .where(Proposal.portfolio_id == portfolio_id, Proposal.status == ProposalStatus.WAITING)
            .order_by(Proposal.id)
        )
    )


def token(p: Proposal, q: Asked | None) -> str:
    """What a person is shown: the proposal, and everything its question says."""
    said = [p.id, p.subject, p.answer, p.reason, p.source, p.created_at.isoformat()]
    return _hash([said, None if q is None else q.shown])


# --- changing them -------------------------------------------------------------------------------


def end(p: Proposal, now: datetime) -> None:
    p.status, p.decided_at = ProposalStatus.ENDED, now


def decide(p: Proposal, status: ProposalStatus, user_id: int | None, now: datetime) -> None:
    p.status, p.decided_at, p.decided_by = status, now, user_id


def answered(session: Session, portfolio_id: int, subject: str) -> None:
    """A person answered the question themselves: what was proposed for it ends, and doesn't come
    back if they take the answer back."""
    session.execute(
        update(Proposal)
        .where(
            Proposal.portfolio_id == portfolio_id,
            Proposal.subject == subject,
            Proposal.status == ProposalStatus.WAITING,
        )
        .values(status=ProposalStatus.ENDED, decided_at=datetime.now(UTC))
    )


def forget_old_ended(session: Session, portfolio_id: int) -> None:
    newest = (
        select(Proposal.id)
        .where(Proposal.portfolio_id == portfolio_id, Proposal.status == ProposalStatus.ENDED)
        .order_by(Proposal.id.desc())
        .limit(KEPT_ENDED)
    )
    kept = session.scalars(newest).all()
    if len(kept) == KEPT_ENDED:
        session.execute(
            delete(Proposal).where(
                Proposal.portfolio_id == portfolio_id,
                Proposal.status == ProposalStatus.ENDED,
                Proposal.id < kept[-1],
            )
        )
