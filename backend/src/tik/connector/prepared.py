"""`list_prepared`: what a person's assistants sent for this portfolio, and where it stands: the
answers they proposed (`tik.proposals`) and the shared data they suggested (`tik.suggestions`). The
tools that prepare other data add to it."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik import proposals, suggestions
from tik.access import portfolio_security_ids
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions, settings
from tik.connector.names import day, listed
from tik.connector.oauth import Caller
from tik.connector.suggesting import in_words
from tik.db.enums import ProposalStatus
from tik.db.models import Proposal
from tik.proposals import State
from tik.suggestions import Seen

SETTLED = 50  # the latest of those that don't wait any more

Status = Literal["waiting", "saved", "accepted", "declined", "ended"]
STATUS: dict[ProposalStatus, Status] = {
    ProposalStatus.WAITING: "waiting",
    ProposalStatus.APPROVED: "accepted",
    ProposalStatus.DECLINED: "declined",
    ProposalStatus.ENDED: "ended",
}


class Prepared(BaseModel):
    id: str
    what: str = Field(description="what was sent, in words")
    sent_at: datetime
    status: Status = Field(
        description="waiting: for a person, in tik. Nothing that waits counts in any figure. "
        "ended: another answer replaced it, its question was answered otherwise, changed or went "
        "away, 30 days passed, or tik has the suggested value from elsewhere"
    )


class AllPrepared(ToolAnswer):
    prepared: list[Prepared]


def _what(p: Proposal) -> str:
    said: dict[str, Any] = p.answer
    if "tags" in said:
        return f"tags for security {proposals.tagged_security(p)}: {', '.join(said['tags'])}"
    words = ", ".join(t["type"] for t in said["types"]) if "types" in said else said["answer"]
    for field in ("account", "track"):
        if field in said:
            words += f" ({field} {said[field]})"
    return f"an answer to question [{p.question}]: {words}"


def _proposals(session: Session, who: Caller) -> list[tuple[Proposal, Status]]:
    mine = select(Proposal).where(
        Proposal.portfolio_id == who.portfolio_id, Proposal.user_id == who.user_id
    )
    still = mine.where(Proposal.status == ProposalStatus.WAITING).order_by(Proposal.id.desc())
    settled = mine.where(Proposal.status != ProposalStatus.WAITING)
    out: list[tuple[Proposal, Status]] = []
    if session.scalars(still.limit(1)).first() is not None:
        now = datetime.now(UTC)
        asked = proposals.by_subject(proposals.asked_now(session, settings(), who.portfolio_id))
        held = portfolio_security_ids(session, who.portfolio_id)
        for p in session.scalars(still).all():
            gone = proposals.state(session, p, asked, held, now) is State.GONE
            out.append((p, "ended" if gone else "waiting"))
    for p in session.scalars(settled.order_by(Proposal.id.desc()).limit(SETTLED)):
        out.append((p, STATUS[p.status]))
    return out


def _suggestions(session: Session, who: Caller) -> list[Prepared]:
    sent = suggestions.sent_by(
        session, who.user_id, datetime.now(UTC), portfolio_id=who.portfolio_id
    )
    still = [s for s in sent if s.seen is Seen.WAITING]
    settled = [s for s in sent if s.seen is not Seen.WAITING][:SETTLED]
    return [
        Prepared(
            id=f"suggestion:{s.id}",
            what=f"for security {s.security.id}, {in_words(s.field, s.fact)}",
            sent_at=s.sent_at,
            status=s.seen.value,
        )
        for s in (*still, *settled)
    ]


def list_prepared() -> Annotated[CallToolResult, AllPrepared]:
    who = caller()
    with sessions()() as session:
        found = [
            Prepared(id=f"proposal:{p.id}", what=_what(p), sent_at=p.created_at, status=status)
            for p, status in _proposals(session, who)
        ] + _suggestions(session, who)
        found.sort(key=lambda f: f.status != "waiting")  # what waits first, in the same order
    if not found:
        return answer(
            AllPrepared(prepared=[]),
            "Nothing was sent to tik for approval in this portfolio, by this person or their "
            "assistants.",
        )
    lines = [f"[{f.id}] {f.status}: {f.what}, sent on {day(f.sent_at.date())}" for f in found]
    return answer(
        AllPrepared(prepared=found),
        f"What this person's assistants sent, and what the person suggested about securities in "
        f"tik itself: what waits first, then the latest {SETTLED} "
        f"of each kind that don't wait any more:\n{listed(lines)}\n\nWhat waits counts "
        "nowhere until someone who "
        f"manages the portfolio approves it, at {data_page()}; a suggestion about a security "
        "waits for tik's admin.",
    )
