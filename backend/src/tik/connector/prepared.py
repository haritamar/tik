"""`list_prepared`: what a person's assistants sent for this portfolio, and where it stands: the
rows, the property values and the similar homes' sales they sent (`tik.connector.rows`,
`tik.connector.values`, `tik.connector.sales`), the original files (`tik.sent_files`), the
reports they asked tik to fetch (`tik.connector.fetching`), the answers, properties and accounts
they proposed (`tik.proposals`) and the shared data they suggested (`tik.suggestions`). The tools
that prepare other data add to it."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik import proposals, suggestions
from tik.access import portfolio_security_ids
from tik.api.routes.marketdata import is_live
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions, settings
from tik.connector.fetching import fetch_id, fetches_of, institution_of
from tik.connector.homes import FIELDS
from tik.connector.names import DATA_NOT_INSTRUCTIONS, AccountRef, Names, called, day, listed
from tik.connector.new_accounts import INSTITUTIONS
from tik.connector.oauth import Caller
from tik.connector.proposing import LANGUAGES
from tik.connector.rows import batch_id
from tik.connector.suggesting import IDS, in_words
from tik.connector.value_corrections import FIELDS as VALUE_FIELDS
from tik.db.enums import ImportStatus, JobStatus, ProposalStatus, ReportKind, SentKind, SentStatus
from tik.db.models import ConnectorFile, Import, Proposal
from tik.file_codes import FileCode
from tik.importers.added_sales import VERSION as SALES_VERSION
from tik.importers.added_values import BATCH_VERSIONS
from tik.importers.added_values import VERSION as VALUES_VERSION
from tik.importers.base import PREPARED_MORTGAGE
from tik.importers.kraken import LOCAL_TZ
from tik.ingest import added_rows, added_values
from tik.ingest.added_checks import source_of
from tik.proposals import State
from tik.sent_files import file_id
from tik.suggestions import Seen
from tik.waiting import FileAsks, action_files, file_questions

SETTLED = 50  # the latest of those that don't wait any more

Status = Literal[
    "waiting",
    "saved",
    "accepted",
    "declined",
    "replaced",
    "removed",
    "ended",
    "withdrawn",
    "reading",
    "failed",
]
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
        description="the account of rows, values, sales or a mortgage's document that were sent, "
        "or the property or account that tik made once a person approved it: its id is for its "
        "rows and values",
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
        "away, 30 days passed, or tik has the suggested value from elsewhere; a fetch that brought "
        "nothing new. withdrawn: a suggestion that this person or their assistant took back. "
        "reading: tik has the file and hasn't read it yet, or is fetching a report: ask again in a "
        "minute. failed: tik couldn't take the file or fetch the report, and `says` has why"
    )
    says: str | None = Field(None, description="of a file or a fetch: what tik made of it")
    can_replace: bool = Field(
        False,
        description="rows, values, sales or a document this assistant may still send again "
        "corrected, with `replaces`; a suggestion about a security that it may still correct so, "
        "or take back with withdraw_suggestion",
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


# Why tik couldn't take a file, by its error's code: never the error's own words, which can quote
# the file.
FAILED = {
    FileCode.UNRECOGNIZED_FILE: "it is not a file that tik reads",
    FileCode.ALREADY_IMPORTED: "tik has this same file already, and nothing changed",
    FileCode.ALREADY_IMPORTED_RESTORED: "tik has this same file already, and nothing changed",
    FileCode.ALREADY_WAITING: "this same file already waits in tik",
    FileCode.SPREADSHEET_TOO_LARGE: "the sheet is too large",
    FileCode.POLICY_QUARTERLY_NOT_READ: "tik reads this policy's yearly report, not the quarterly",
    FileCode.NOTICE_WITHOUT_MORTGAGE: "it is a notice of an account that pays no mortgage",
    FileCode.PROPERTY_NOT_ADDED: "the property it is of must be added first",
    FileCode.UPLOADER_LEFT: "the person no longer manages this portfolio",
}
COULDNT_READ = "tik couldn't read it. The person sees more on Data"
ASKS = {
    FileAsks.ACCOUNT: "which account it is of",
    FileAsks.PERIOD: "which days it covers",
    FileAsks.DATE: "the day its holdings are of",
    FileAsks.ROW_DATES: "the days of some rows",
    FileAsks.ROW_SAME: "whether some rows were added already",
}


def _file_status(imp: Import) -> Status:
    if imp.error_json is not None:
        return "failed"
    if imp.status in (ImportStatus.QUEUED, ImportStatus.PROCESSING):
        return "reading"
    return _status(imp)


def _made_of(session: Session, imp: Import, status: Status) -> str | None:
    """What tik made of a report, as the person sees it on Data, with none of its figures."""
    if status == "failed":
        return FAILED.get((imp.error_json or {}).get("code", ""), COULDNT_READ)
    if imp.institution is None or imp.report_kind is None:
        return None
    at = INSTITUTIONS.get(imp.institution, "your own records")
    said = f"{at}, {imp.report_kind.value}"
    # A transactions report can have the day it was made too.
    if imp.period_from is not None and imp.period_to is not None:
        said += f", {day(imp.period_from)} to {day(imp.period_to)}"
    elif imp.as_of is not None and imp.report_kind is ReportKind.HOLDINGS:
        said += f", of {day(imp.as_of)}"
    if status != "waiting":
        return said
    asked = {q.asks: None for q in file_questions(session, imp.portfolio_id, imp.id)}
    asks = [ASKS[a] for a in asked]  # each once: every pair of rows is a question
    if any(held.id == imp.id for held in action_files(session, imp.portfolio_id)):
        asks.append("what some of its actions are")
    if asks:
        return f"{said}. tik asks {', and '.join(asks)}: see list_open_questions"
    return f"{said}. The person checks what it changes, and saves it"


SENT_STATUS: dict[SentStatus, Status] = {
    SentStatus.WAITING: "waiting",
    SentStatus.SAVED: "saved",
    SentStatus.DECLINED: "declined",
    SentStatus.ENDED: "ended",
    SentStatus.REFUSED: "failed",
}
SENT_KIND = {
    SentKind.PRICES: "a security's old prices",
    SentKind.SALES: "sales of homes, from the Tax Authority: the person chooses the property",
}
# Why isn't kept: the answer at its address said it.
REFUSED = "tik didn't take it, and kept nothing of it. The answer to its upload said why"


def _files(session: Session, who: Caller) -> list[Prepared]:
    names = Names(session, who)
    mine = (
        select(ConnectorFile, Import)
        .outerjoin(Import, Import.id == ConnectorFile.import_id)
        .where(
            ConnectorFile.portfolio_id == who.portfolio_id,
            ConnectorFile.user_id == who.user_id,
            ConnectorFile.status != SentStatus.ADDRESS,
        )
        .order_by(ConnectorFile.id.desc())
    )
    out, settled = [], 0
    for sent, imp in session.execute(mine):
        if imp is not None:
            status = _file_status(imp)
        elif sent.kind is SentKind.REPORT:
            status = "removed"  # deleted with the property it was of
        else:
            status = SENT_STATUS[sent.status]
        if status not in ("waiting", "reading"):
            settled += 1
            if settled > SETTLED:
                continue
        if imp is not None:
            says = _made_of(session, imp, status)
        elif status == "failed":
            says = REFUSED
        else:
            says = None if sent.kind is None else SENT_KIND.get(sent.kind)
        out.append(Prepared(
            id=file_id(sent), what=names.note(f'the file "{sent.file_name}"'),
            account=None if imp is None or imp.account_id is None
            else names.account(imp.account_id),
            sent_at=sent.used_at or sent.created_at, status=status, says=says,
        ))  # fmt: skip
    return out


# Why a fetch failed, by its job's code: never the error's own words.
IN_SETTINGS = "the person looks at them in Settings in tik"
FETCH_FAILED = {
    "keys_missing": f"the person's saved keys are gone: {IN_SETTINGS}",
    "keys_unreadable": f"tik can't read the person's saved keys: {IN_SETTINGS}",
    "token_expired": f"the token the person saved has expired: {IN_SETTINGS}",
    "token_ip": "the token the person saved doesn't allow tik's address: they change it at the "
    "institution",
    "token_invalid": f"the institution doesn't know the token the person saved: {IN_SETTINGS}",
    "fetch_refused": "the institution refused the connection, which doesn't have to mean that the "
    "keys expired. Try later, or the person downloads the report there",
    "stage_failed": "tik couldn't read what the institution sent",
}
COULDNT_FETCH = "it didn't get through. The person can try in tik, or you can later"


def _fetches(session: Session, who: Caller) -> list[Prepared]:
    names, out, settled = Names(session, who), [], 0
    told: set[int] = set()  # several fetches can have found one report: the newest says it
    for job in fetches_of(session, who):
        result = job.result_json or {}
        import_id = result.get("import_id")
        if import_id in told:
            continue
        if import_id is not None:
            told.add(import_id)
        imp = None if import_id is None else session.get(Import, import_id)
        says: str | None
        status: Status
        if job.status in (JobStatus.PENDING, JobStatus.RUNNING):
            status, says = ("reading", None) if is_live(job) else ("failed", COULDNT_FETCH)
        elif job.status is JobStatus.FAILED:
            status, says = "failed", FETCH_FAILED.get(result.get("code", ""), COULDNT_FETCH)
        elif import_id is None:
            status, says = "ended", "nothing new: tik has this same report already"
        elif imp is None:
            status, says = "removed", None
        else:
            status = _file_status(imp)
            says = _made_of(session, imp, status)
        if status not in ("waiting", "reading"):
            settled += 1
            if settled > SETTLED:
                continue
        out.append(Prepared(
            id=fetch_id(job),
            what=f"a report for tik to fetch from {INSTITUTIONS[institution_of(job)]}",
            account=names.account(imp.account_id)
            if imp is not None and imp.account_id is not None and names.has(imp.account_id)
            else None,  # made since the names were read
            sent_at=job.created_at, status=status, says=says,
        ))  # fmt: skip
    return out


def _answer(names: Names, said: dict[str, Any]) -> str:
    def on(value: str) -> str:
        return day(date.fromisoformat(value))

    if "types" in said:
        return ", ".join(t["type"] for t in said["types"])
    match said["answer"]:  # those about a waiting file
        case "account":
            return called(names.account(i)) if names.has(i := said["account"]) else f"account {i}"
        case "new":
            name = f'a new account, "{said["name"]}"'
            if said.get("by_report"):
                return names.report_text(name, by_assistant=False)
            return names.note(name)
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
        account = proposals.new_account(p)
        at = INSTITUTIONS[account.institution]
        return names.note(f'a new account at {at}, "{account.name}"')
    if "details" in said:
        fields = ", ".join(FIELDS[f] for f in said["details"])
        return f"details of property {proposals.home_of(p)}: {fields}"
    if "value" in said:
        home, value = proposals.corrected_value(p)
        fields = ", ".join(words for f, words in VALUE_FIELDS.items() if f in said["value"])
        return f"a correction to value {value} of property {home}: {fields}"
    if "tags" in said:
        return f"tags for security {proposals.tagged_security(p)}: {', '.join(said['tags'])}"
    if "tag_name" in said:
        return names.note(f'a new name for the tag "{said["was"]}": "{said["tag_name"]}"')
    if "portfolio" in said:
        wanted = said["portfolio"]
        new = [names.note(f'its name, "{wanted["name"]}"')] if "name" in wanted else []
        new += [f"its language, {LANGUAGES[wanted['language']]}"] if "language" in wanted else []
        return f"for the portfolio, {', and '.join(new)}"
    if "through" in said:
        through = date.fromisoformat(said["through"])
        return (
            f"to stop suggesting the missing mortgage notices of property {proposals.home_of(p)}, "
            f"up to {through:%m/%Y}"
        )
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
            id=f"{IDS}{s.id}",
            what=f"for security {s.security.id}, {in_words(s.field, s.fact)}",
            sent_at=s.sent_at,
            status=s.seen.value,
            can_replace=s.seen is Seen.WAITING and s.connection_id == who.connection_id,
        )
        for s in (*still, *settled)
    ]


def _line(p: Prepared) -> str:
    account = f" for {called(p.account)}" if p.account else ""
    again = "; you may still replace it" if p.can_replace else ""
    sent = day(p.sent_at.astimezone(LOCAL_TZ).date())
    says = f" ({p.says})" if p.says else ""
    return f"[{p.id}] {p.status}: {p.what}{account}, sent on {sent}{again}{says}"


def list_prepared() -> Annotated[CallToolResult, AllPrepared]:
    who = caller()
    with sessions()() as session:
        found = _batches(session, who)
        found += _files(session, who)
        found += _fetches(session, who)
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
