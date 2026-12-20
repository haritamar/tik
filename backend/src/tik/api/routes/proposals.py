"""What people's assistants proposed, on Data (docs/plan/21-connector-for-ai-assistants.md,
"Proposed answers"): a manager reads each beside its question, and approves or declines it here,
signed in to the app. The connector's token opens none of these routes.

Approving records the answer through the function the question's own route uses, so whatever that
route checks is checked here too, and the answer is the approver's."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks
from pydantic import Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik import proposals
from tik.access import lock_portfolio, portfolio_security_ids, still_manages
from tik.analytics.early import answer_split
from tik.api.analytics_schemas import (
    ArrivalOut,
    CashPairOut,
    ClosedOut,
    KindQuestionOut,
    PairOut,
    QuietOut,
    SameFundOut,
    SplitQuestionOut,
    TrackLinkOut,
    UnmatchedOut,
)
from tik.api.deps import (
    DatabaseDep,
    PortfolioDep,
    SessionDep,
    SettingsDep,
    UserDep,
    WritablePortfolioDep,
    WritableSessionDep,
    WritableUserDep,
)
from tik.api.errors import ApiError, not_found
from tik.api.figures_cache import uncached
from tik.api.guard import NoRebuild
from tik.api.import_queue import kick_if_work
from tik.api.routes import datahealth, imports, tags
from tik.api.schemas import Id, In, Out, UnknownActionOut
from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import ProposalStatus, SecurityKind, TransactionType, TransferOutcome
from tik.db.models import Account, Import, Portfolio, Proposal, Security, User
from tik.importers.base import ParseError
from tik.ingest import same_fund
from tik.ingest.errors import ImportError_
from tik.ingest.merge_securities import MergeConflictError
from tik.proposals import Asked, Kind, State
from tik.reconcile.closed import ClosedError, answer_closed
from tik.reconcile.freshness import local_today
from tik.reconcile.health import AccountHealth, account_health
from tik.reconcile.kind_questions import KindClosedError, answer_kind
from tik.reconcile.quiet import confirm_quiet
from tik.reconcile.track_link import TrackLinkError, answer_track
from tik.reconcile.transfers import DepositError, healths_of, set_outcome
from tik.waiting import TransferOut

router = APIRouter(prefix="/proposals", tags=["proposals"])


class ActionsAskedOut(Out):
    """The actions a file that waits has, which tik doesn't know."""

    import_id: int
    actions: list[UnknownActionOut]


class TagsAskedOut(Out):
    """No question of tik's: tags the assistant suggests putting on a security."""

    security_id: int
    security_name: str


class ActionTypeOut(Out):
    raw_action: str
    description: str | None
    type: TransactionType


class ProposedAnswerOut(Out):
    answer: str = Field(
        description="none (quiet) · split, trade · pair, not_a_transfer, arrival, sold, given, "
        "elsewhere (transfers) · track, none_of_these · closed, kept_open · same, different · a "
        "security's kind · types (a file's actions) · tags"
    )
    account_id: int | None = Field(None, description="arrival: where the units arrived")
    track_id: int | None = None
    types: list[ActionTypeOut] = Field(default=[], description="one for each of the actions")
    tags: list[str] = Field(default=[], description="added to the security's own")


class ProposalOut(Out):
    """One of the questions below is set: the one it answers, as Data's own routes give it."""

    id: int
    seen: str = Field(description="names what is shown here: sent back when approving it")
    mine: bool = Field(description="the signed-in person's own assistant sent it")
    sender: str | None = Field(description="whose assistant sent it, where that is known")
    reason: str
    source: str
    created_at: datetime
    answer: ProposedAnswerOut
    quiet: QuietOut | None = None
    split: SplitQuestionOut | None = None
    pair: PairOut | None = None
    cash_pair: CashPairOut | None = None
    arrivals: list[ArrivalOut] = Field(default=[], description="one for each account that fits")
    unmatched: UnmatchedOut | None = None
    track: TrackLinkOut | None = None
    closed: ClosedOut | None = None
    same_fund: SameFundOut | None = None
    security_kind: KindQuestionOut | None = None
    actions: ActionsAskedOut | None = None
    tags: TagsAskedOut | None = None


class ApproveProposalIn(In):
    id: Id
    seen: Annotated[str, Field(max_length=64, description="`seen` of the proposal as shown")]


class ApproveProposalsIn(In):
    proposals: list[ApproveProposalIn] = Field(min_length=1, max_length=proposals.MOST_WAITING)


class NotApprovedOut(Out):
    id: int
    code: str = Field(
        description="why: proposal_gone (it ended, or was decided on), proposal_changed (its "
        "question reads otherwise than was shown), or what the question's own route answers"
    )


class ApprovedOut(Out):
    approved: list[int]
    not_approved: list[NotApprovedOut]


def _question(session: Session, p: Proposal, q: Asked | None) -> dict[str, Any]:
    if q is None:
        security_id = proposals.tagged_security(p)
        name = session.get_one(Security, security_id).name
        return {"tags": TagsAskedOut(security_id=security_id, security_name=name)}
    about = q.about
    if isinstance(about, TransferOut):
        if "row" in p.answer:  # one of the rows it may be a pair with: that pair's question
            arrived = proposals.row_of(session, p.answer["row"])
            in_id = None if arrived is None else arrived.id
            return {
                "pair": next((x for x in about.pairs if x.in_id == in_id), None),
                "cash_pair": next((x for x in about.cash_pairs if x.in_id == in_id), None),
            }
        return {
            "arrivals": about.arrivals,
            "unmatched": None if about.arrivals else next(iter(about.unmatched), None),
        }
    if isinstance(about, Import):
        actions = [UnknownActionOut(**a) for a in proposals.unknown_actions(about)]
        return {"actions": ActionsAskedOut(import_id=about.id, actions=actions)}
    fields = {
        Kind.QUIET: "quiet", Kind.SPLIT: "split", Kind.TRACK: "track", Kind.CLOSED: "closed",
        Kind.FUND: "same_fund", Kind.SECURITY: "security_kind",
    }  # fmt: skip
    return {fields[proposals.kind_of(p.subject)]: about}


def _answer(p: Proposal) -> ProposedAnswerOut:
    a = p.answer
    return ProposedAnswerOut(
        answer=a["answer"], account_id=a.get("account"), track_id=a.get("track"),
        types=[ActionTypeOut(**t) for t in a.get("types", [])], tags=a.get("tags", []),
    )  # fmt: skip


@router.get("", operation_id="listProposals")
def list_proposals(
    session: SessionDep, portfolio: PortfolioDep, settings: SettingsDep, user: UserDep
) -> list[ProposalOut]:
    """The answers that wait for a manager, each with its question as it is asked now. One whose
    question was answered, changed or went away isn't listed, nor one older than 30 days."""
    now, portfolio_id, user_id = datetime.now(UTC), portfolio.id, user.id
    if not proposals.waiting_for(session, portfolio_id):
        return []
    asked = proposals.by_subject(proposals.asked_now(session, settings, portfolio_id))
    held = portfolio_security_ids(session, portfolio_id)
    out = []
    for p in proposals.waiting_for(session, portfolio_id):
        if proposals.state(session, p, asked, held, now) is not State.OPEN:
            continue
        q = asked.get(p.subject)
        sender = session.get(User, p.user_id) if p.user_id is not None else None
        out.append(ProposalOut(
            id=p.id, seen=proposals.token(p, q), mine=sender is not None and sender.id == user_id,
            sender=None if sender is None else sender.name or sender.email,
            reason=p.reason, source=p.source, created_at=p.created_at, answer=_answer(p),
            **_question(session, p, q),
        ))  # fmt: skip
    return out


# Those that say more about the accounts come first (quiet days before transfers, as in the CLI's
# questions), and joining two entries last, as it changes which security the others are about.
ORDER = (Kind.QUIET, Kind.SPLIT, Kind.TRANSFER, Kind.TRACK, Kind.CLOSED, Kind.SECURITY,
         Kind.TAGS, Kind.ACTIONS, Kind.FUND)  # fmt: skip


def _record(
    session: Session, settings: Settings, portfolio: Portfolio, user: User, p: Proposal,
    q: Asked | None, healths: dict[int, AccountHealth],
) -> None:  # fmt: skip
    """The answer, as the approver's own. What an admin alone may answer is never among them.
    `healths`: the accounts' health now, for an answer about a transfer."""
    answer = p.answer["answer"]
    if q is None:
        tags.add_tags(session, portfolio, proposals.tagged_security(p), p.answer["tags"])
        return
    about = q.about
    if isinstance(about, TransferOut):
        out = about.row.id
        if answer == "arrival":
            account_id = p.answer["account"]
            datahealth.add_arrival(session, portfolio.id, out, account_id, healths=healths)
            return
        arrived = proposals.row_of(session, p.answer["row"]) if "row" in p.answer else None
        if answer == "pair":
            assert arrived is not None  # `state` found it among the answers
            datahealth.link_pair(session, portfolio.id, out, arrived.id)
        else:
            set_outcome(
                session,
                portfolio.id,
                out,
                TransferOutcome(answer),
                None if arrived is None else arrived.id,
            )
    elif isinstance(about, QuietOut):
        confirm_quiet(session, settings, portfolio.id, about.account_id, about.start, about.end)
    elif isinstance(about, SplitQuestionOut):
        answer_split(session, portfolio.id, about.account_id, about.security_id, about.start,
                     about.end, answer == "split")  # fmt: skip
    elif isinstance(about, TrackLinkOut):
        answer_track(session, settings, portfolio.id, about.account_id, p.answer.get("track"))
    elif isinstance(about, ClosedOut):
        account = session.get_one(Account, about.account_id)
        answer_closed(session, account, account_health(session, account), local_today(),
                      answer == "closed", about.data_as_of)  # fmt: skip
    elif isinstance(about, SameFundOut):
        same_fund.answer(session, portfolio.id, False, True, about.survivor_id,
                         about.duplicate_id, answer == "same")  # fmt: skip
    elif isinstance(about, KindQuestionOut):
        answer_kind(session, portfolio.id, False, True, about.security_id, SecurityKind(answer))
    else:
        imports.answer_actions(session, settings, portfolio, user, about.id, [
            (t["raw_action"], t["description"], TransactionType(t["type"]))
            for t in p.answer["types"]
        ])  # fmt: skip


def _refusal(record: Callable[[], None]) -> str | None:
    """The code of why the answer can't be recorded, as the question's own route has it."""
    try:
        record()
    except ApiError as e:
        return e.code
    except (DepositError, TrackLinkError, ClosedError) as e:
        return e.code
    except (same_fund.QuestionClosedError, KindClosedError):
        return "question_closed"
    except (ImportError_, ParseError):
        return "import_error"
    except IntegrityError:  # another request made the same tag, say
        return "proposal_changed"
    except MergeConflictError:
        return "question_closed"
    except ValueError:
        return "not_suggested"
    return None


class _Refused(Exception):
    pass


@router.post("/approve", dependencies=[NoRebuild], operation_id="approveProposals")
def approve_proposals(
    body: ApproveProposalsIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    user: WritableUserDep,
    db: DatabaseDep,
    tasks: BackgroundTasks,
) -> ApprovedOut:
    """Record the chosen answers, each if its question is still open and reads as it was shown.
    One that doesn't, or that can't be recorded any more, is left as it is and listed; the others
    are recorded all the same."""
    lock_portfolio(session, portfolio)
    session.expire_all()
    if not still_manages(session, user, portfolio):
        raise ApiError(403, "forbidden", "you can view this portfolio but not change it")
    now = datetime.now(UTC)
    approved: list[int] = []
    backed_up = False
    refused: dict[int, str] = {}
    typed: list[tuple[Proposal, Import]] = []  # files whose actions were just given types
    # Every account's health, read once for all the transfers: it takes most of the time.
    healths: dict[int, AccountHealth] = {}
    with uncached(session):  # what is checked is what the lock holds
        found = {p.id: p for p in proposals.waiting_for(session, portfolio.id)}
        chosen = {c.id: c.seen for c in body.proposals}
        refused |= dict.fromkeys(chosen.keys() - found.keys(), "proposal_gone")
        asked = proposals.by_subject(proposals.asked_now(session, settings, portfolio.id))
        order = sorted(
            chosen.keys() & found.keys(),
            key=lambda i: (ORDER.index(proposals.kind_of(found[i].subject)), i),
        )
        for id_ in order:
            p = found[id_]
            kind = proposals.kind_of(p.subject)
            if kind is Kind.TRANSFER:
                # After the quiet days and splits (ORDER), which change it.
                if not healths and (approved or p.answer["answer"] == "arrival"):
                    healths.update(healths_of(session, portfolio.id))
                if approved:  # an answer just recorded may change the question
                    asked.pop(p.subject, None)
                    asked |= proposals.transfer_now(session, portfolio.id, p.subject, healths)
            held = portfolio_security_ids(session, portfolio.id)
            state = proposals.state(session, p, asked, held, now)
            q = asked.get(p.subject)
            if state is State.GONE:
                refused[id_] = "proposal_gone"
                continue
            if state is State.READING or proposals.token(p, q) != chosen[id_]:
                refused[id_] = "proposal_changed"
                continue
            about = None if q is None else q.about
            if isinstance(about, Import) and not proposals.types_agree(p, about, typed):
                refused[id_] = "proposal_changed"
                continue
            if not backed_up:
                backup_database(session, settings, "answer")
                backed_up = True
            try:
                with session.begin_nested():
                    code = _refusal(
                        lambda p=p, q=q: _record(  # type: ignore[misc]
                            session, settings, portfolio, user, p, q, healths
                        )
                    )
                    if code is not None:
                        refused[id_] = code
                        raise _Refused
                    proposals.decide(p, ProposalStatus.APPROVED, user.id, now)
            except _Refused:
                continue  # nothing of it is kept
            approved.append(id_)
            if kind is Kind.TRANSFER and p.answer["answer"] == "arrival":
                receiver = session.get_one(Account, p.answer["account"])
                healths[receiver.id] = account_health(session, receiver)
            if isinstance(about, Import):
                typed.append((p, about))
    session.commit()
    if approved:
        kick_if_work(tasks, db, settings)
    return ApprovedOut(
        approved=approved,
        not_approved=[NotApprovedOut(id=i, code=code) for i, code in sorted(refused.items())],
    )


@router.post(
    "/{proposal_id}/decline",
    dependencies=[NoRebuild],
    operation_id="declineProposal",
    status_code=204,
)
def decline_proposal(
    proposal_id: Id,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    user: WritableUserDep,
) -> None:
    """Turn a suggestion down: its question stays open, and the assistant sees that it was
    declined. 409 `proposal_gone` when it doesn't wait any more."""
    lock_portfolio(session, portfolio)
    session.expire_all()
    p = session.get(Proposal, proposal_id)
    if p is None or p.portfolio_id != portfolio.id:
        raise not_found("proposal", proposal_id)
    if p.status is not ProposalStatus.WAITING:
        raise ApiError(409, "proposal_gone", "it was decided on, or ended")
    proposals.decide(p, ProposalStatus.DECLINED, user.id, datetime.now(UTC))
    session.commit()
