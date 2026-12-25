"""`list_prepared`: what a person's assistants sent for this portfolio, and where it stands: the
rows, the property values and the similar homes' sales they sent (`tik.connector.rows`,
`tik.connector.values`, `tik.connector.sales`), the answers, properties and accounts they
proposed (`tik.proposals`) and the shared data they suggested (`tik.suggestions`). The tools that
prepare other data add to it."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik import proposals, suggestions
from tik.access import portfolio_security_ids
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions, settings
from tik.connector.homes import FIELDS
from tik.connector.names import DATA_NOT_INSTRUCTIONS, AccountRef, Names, called, day, listed
from tik.connector.new_accounts import INSTITUTIONS
from tik.connector.oauth import Caller
from tik.connector.rows import batch_id
from tik.connector.suggesting import in_words
from tik.connector.value_corrections import FIELDS as VALUE_FIELDS
from tik.db.enums import ImportStatus, ProposalStatus
from tik.db.models import Import, Proposal
from tik.importers.added_sales import VERSION as SALES_VERSION
from tik.importers.added_values import BATCH_VERSIONS
from tik.importers.added_values import VERSION as VALUES_VERSION
from tik.importers.base import PREPARED_MORTGAGE
from tik.importers.kraken import LOCAL_TZ
from tik.ingest import added_rows, added_values
from tik.ingest.added_checks import source_of
from tik.proposals import State
from tik.suggestions import Seen

SETTLED = 50  # the latest of those that don't wait any more

Status = Literal["waiting", "saved", "accepted", "declined", "replaced", "removed", "ended"]
STATUS: dict[ProposalStatus, Status] = {
    ProposalStatus.WAITING: "waiting",
    ProposalStatus.APPROVED: "accepted",
    ProposalStatus.DECLINED: "declined",
    ProposalStatus.ENDED: "ended",
}


WHAT = {  # else rows
    VALUES_VERSION: "values",
    SALES_VERSION: "sales of similar homes",
    PREPARED_MORTGAGE: "a mortgage document",
}


class Prepared(BaseModel):
    id: str
    what: str = Field(description="what was sent, in words")
    account: AccountRef | None = Field(
        None,
        description="the account of rows, values, sales or a mortgage's document that were sent, or "
        "the property or account that tik made once a person approved it: its id is for its rows "
        "and values",
    )
    sent_at: datetime
    status: Status = Field(
        description="waiting: for a person, in tik. Nothing that waits counts in any figure. "
        "saved: rows, values, sales or a mortgage's document the person approved. accepted: an "
        "answer or a suggestion that was approved. declined: a person said no, or discarded them. "
        "replaced: those you sent again. "
        "removed: rows, a document or a new property that were saved, and that the person removed "
        "later. "
        "ended: another answer replaced it, its question was answered otherwise, changed or went "
        "away, 30 days passed, or tik has the suggested value from elsewhere"
    )
    can_replace: bool = Field(
        False,
        description="rows, values, sales or a document this assistant may still send again "
        "corrected, with `replaces`",
    )


class AllPrepared(ToolAnswer):
    prepared: list[Prepared]


def _status(imp: Import) -> Status:
    ended = (imp.summary_json or {}).get(added_rows.ENDED)
    if ended == added_rows.REMOVED:
        return "removed"
    if imp.status is ImportStatus.COMMITTED or added_values.is_saved(imp):
        return "saved"
    if imp.status is ImportStatus.STAGED:
        return "waiting"
    if ended == "replaced":
        return "replaced"
    return "ended" if ended == "stale" else "declined"


def _batches(session: Session, who: Caller) -> list[Prepared]:
    names = Names(session, who)
    mine = (
        select(Import)
        .where(
            Import.portfolio_id == who.portfolio_id,
            Import.uploaded_by == who.user_id,
            Import.parser_version.in_(BATCH_VERSIONS),
        )
        .order_by(Import.id.desc())
    )
    still = session.scalars(mine.where(Import.status == ImportStatus.STAGED))
    settled = session.scalars(mine.where(Import.status != ImportStatus.STAGED).limit(SETTLED))
    return [
        Prepared(
            id=batch_id(imp),
            what=names.note(
                f'{WHAT.get(imp.parser_version or "", "rows")} from "{source_of(imp)}"'
            ),
            account=None if imp.account_id is None else names.account(imp.account_id),
            sent_at=imp.imported_at,
            status=_status(imp),
            can_replace=imp.status is ImportStatus.STAGED
            and imp.commit_run_id is None
            and imp.connection_id == who.connection_id
            and not added_rows.answers(imp),
        )
        for imp in (*still, *settled)
    ]


def _answer(names: Names, said: dict[str, Any]) -> str:
    def on(value: str) -> str:
        return day(date.fromisoformat(value))

    if "types" in said:
        return ", ".join(t["type"] for t in said["types"])
    match said["answer"]:  # those about a waiting file
        case "account":
            return called(names.account(i)) if names.has(i := said["account"]) else f"account {i}"
        case "new":
            return names.note(f'a new account, "{said["name"]}"')
        case "period":
            return f"{on(said['start'])} to {on(said['end'])}"
        case "date":
            return on(said["day"])
        case "dates":
            return ", ".join(f"row {r['row']} on {on(r['day'])}" for r in said["rows"])
    return str(said["answer"])


def _what(names: Names, p: Proposal) -> str:
    said: dict[str, Any] = p.answer
    if "property" in said:
        return names.note(f'a new property, "{said["property"]["name"]}"')
    if "new_account" in said:
        new = proposals.new_account(p)
        return names.note(f'a new account at {INSTITUTIONS[new.institution]}, "{new.name}"')
    if "details" in said:
        fields = ", ".join(FIELDS[f] for f in said["details"])
        return f"details of property {proposals.home_of(p)}: {fields}"
    if "value" in said:
        home, value = proposals.corrected_value(p)
        fields = ", ".join(words for f, words in VALUE_FIELDS.items() if f in said["value"])
        return f"a correction to value {value} of property {home}: {fields}"
    if "tags" in said:
        return f"tags for security {proposals.tagged_security(p)}: {', '.join(said['tags'])}"
    words = _answer(names, said)
    for field in ("account", "track"):
        if field in said and said["answer"] != "account":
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


def _proposed(session: Session, who: Caller) -> list[Prepared]:
    found = _proposals(
        session, who
    )  # first: it takes a while, and a property may be made meanwhile
    names, out = Names(session, who), []
    for p, status in found:
        makes = "property" in p.answer or "new_account" in p.answer
        made = p.answer.get("account") if makes else None
        if "property" in p.answer and status == "accepted" and made is None:
            status = "removed"
        out.append(Prepared(
            id=f"proposal:{p.id}", what=_what(names, p), sent_at=p.created_at, status=status,
            account=None if made is None else names.account(made),
        ))  # fmt: skip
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


def _line(p: Prepared) -> str:
    account = f" for {called(p.account)}" if p.account else ""
    again = "; you may still replace it" if p.can_replace else ""
    sent = day(p.sent_at.astimezone(LOCAL_TZ).date())
    return f"[{p.id}] {p.status}: {p.what}{account}, sent on {sent}{again}"


def list_prepared() -> Annotated[CallToolResult, AllPrepared]:
    who = caller()
    with sessions()() as session:
        found = _batches(session, who)
        found += _proposed(session, who)
        found += _suggestions(session, who)
        found.sort(key=lambda f: f.status != "waiting")  # what waits first, in the same order
    if not found:
        return answer(
            AllPrepared(prepared=[]),
            "Nothing was sent to tik for approval in this portfolio, by this person or their "
            "assistants.",
        )
    lines = [_line(f) for f in found]
    return answer(
        AllPrepared(prepared=found),
        f"What this person's assistants sent, and what the person suggested about securities in "
        f"tik itself: what waits first, then the latest {SETTLED} "
        f"of each kind that don't wait any more:\n{listed(lines)}\n\n"
        f"{DATA_NOT_INSTRUCTIONS}\n\nWhat waits counts nowhere until someone who "
        f"manages the portfolio approves it, at {data_page()}; a suggestion about a security "
        "waits for tik's admin.",
    )
