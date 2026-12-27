"""What people's assistants proposed, on Data (docs/plan/21-connector-for-ai-assistants.md,
"Proposed answers"): a manager reads each beside its question, and approves or declines it here,
signed in to the app. The connector's token opens none of these routes.

Approving records the answer through the function the question's own route uses, so whatever that
route checks is checked here too, and the answer is the approver's. A property or an account is
added, and a property's details or a value of it are changed, through the functions behind the
app's own routes."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks
from pydantic import Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik import proposals
from tik.access import lock_portfolio, portfolio_security_ids, still_manages
from tik.accounts import AccountError, add_account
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
from tik.api.routes import datahealth, imports, portfolios, properties, tags
from tik.api.schemas import (
    AlikeOut,
    Id,
    ImportPatch,
    In,
    Money,
    NewAccountIn,
    Out,
    PeriodIn,
    PortfolioPatch,
    RowDateIn,
    UnknownActionOut,
)
from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import (
    AccountKind,
    Institution,
    Occupancy,
    PropertyValueKind,
    ProposalStatus,
    ReportKind,
    SecurityKind,
    TransactionType,
    TransferOutcome,
)
from tik.db.models import Account, Import, Portfolio, Property, Proposal, Security, User
from tik.db.session import Database
from tik.importers.base import ParseError
from tik.ingest import same_fund
from tik.ingest.errors import ImportError_
from tik.ingest.merge_securities import MergeConflictError
from tik.ingest.queue import mark_previews_due
from tik.ingest.staging import PreviewChangedError
from tik.marketdata.house_places import index_name
from tik.properties import (
    CURRENCIES,
    PropertyError,
    Value,
    add_property,
    after_added,
    index_of,
    nadlan_url,
    set_details,
    set_value,
)
from tik.proposals import Asked, Kind, State
from tik.reconcile.closed import ClosedError, answer_closed
from tik.reconcile.freshness import local_today
from tik.reconcile.health import AccountHealth, account_health
from tik.reconcile.kind_questions import KindClosedError, answer_kind
from tik.reconcile.quiet import confirm_quiet
from tik.reconcile.track_link import TrackLinkError, answer_track
from tik.reconcile.transfers import DepositError, healths_of, set_outcome
from tik.waiting import AddressQuestion, FileAsks, FileQuestion, TransferOut

router = APIRouter(prefix="/proposals", tags=["proposals"])


class ActionsAskedOut(Out):
    """The actions a file that waits has, which tik doesn't know."""

    import_id: int
    actions: list[UnknownActionOut]


class FilePairOut(Out):
    """A row of a manual file, and the row of a saved batch that it looks like."""

    number: int = Field(description="the row's in the file")
    row: AlikeOut
    other: AlikeOut


class FileAskedOut(Out):
    """What else a file that waits asks. `answer` has an account (or a new one's `name` and
    `account_kind`), a period (`start` and `end`), a `day` or `row_days`."""

    import_id: int
    file_name: str
    institution: Institution | None
    report_kind: ReportKind | None
    asks: FileAsks
    of_property: bool = Field(description="account: it is a mortgage's file, of a property")
    number: str | None = Field(
        description="account: the number the file states, which the account chosen gets"
    )
    pair: FilePairOut | None = Field(description="row_same: the two it is asked about")


class TagsAskedOut(Out):
    """No question of tik's: tags the assistant suggests putting on a security."""

    security_id: int
    security_name: str


class AddressAskedOut(Out):
    """Whether the address that was found is the property's, or whether to look it up."""

    account_id: int
    name: str
    address: str = Field(description="as the property has it")
    matched: str | None = Field(description="what was found for it. null: it isn't looked up")


class TagNameOut(Out):
    """No question of tik's: another name for one of the portfolio's tags."""

    tag_id: int
    now: str
    proposed: str


class PortfolioChangeOut(Out):
    field: Literal["name", "language"]
    now: str
    proposed: str


class PortfolioAskedOut(Out):
    """Nor this: the portfolio's own name or language."""

    name: str
    changes: list[PortfolioChangeOut]


class NoticesAskedOut(Out):
    """Nor this: missing mortgage notices that tik would stop suggesting."""

    account_id: int
    name: str
    months: list[date] = Field(description="the first day of each")


class ActionTypeOut(Out):
    raw_action: str
    description: str | None
    type: TransactionType


class RowDayOut(Out):
    raw_action: str
    amount: Money
    day: date


class HomeValueOut(Out):
    date: date
    month_only: bool
    amount: Money
    kind: PropertyValueKind


class AlikePropertyOut(Out):
    account_id: int
    name: str
    same_name: bool
    same_address: bool


class NewHomeOut(Out):
    """No question of tik's: a property the assistant suggests adding."""

    name: str
    country: str
    currency: str
    occupancy: Occupancy
    first_value: HomeValueOut
    city: str | None
    street: str | None
    area_sqm: Money | None
    has_mortgage: bool | None = Field(description="null: not said")
    house_price_index: str | None = Field(
        description="the one suggested for it: an American metropolitan area's name, or "
        "`national`. null: its city's in Israel, else none"
    )
    nadlan_url: str | None = Field(
        description="the page of deals of its address, street or neighbourhood on nadlan.gov.il"
    )
    land_parcel: str | None = Field(
        description="its block, parcel and sub-parcel, such as 10001-20-3; null: not said"
    )
    alike: list[AlikePropertyOut] = Field(
        description="the portfolio's properties with its name or address: ask whether it is another"
    )


class AlikeAccountOut(Out):
    account_id: int
    name: str
    number: str | None
    same_name: bool
    like_number: bool = Field(
        description="its number is the same, or the same but for dashes, spaces or a branch"
    )
    taken: bool = Field(
        description="its number is exactly the same, so the new one can't be added with it"
    )


class NewAccountOut(Out):
    """Nor this: an account the assistant suggests adding."""

    institution: Institution
    name: str
    kind: AccountKind
    number: str | None = Field(description="null: not said")
    alike: list[AlikeAccountOut] = Field(
        description="the portfolio's accounts at the institution with its name or number: ask "
        "whether it is another"
    )


class DetailChangeOut(Out):
    field: Literal["name", "occupancy", "city", "street", "area_sqm", "has_mortgage",
                   "index_series", "nadlan_page", "land_parcel"]  # fmt: skip
    now: str | None = Field(
        description="null: not known. A yes or no is true or false. index_series: an American "
        "metropolitan area's name, `national`, or `district` for that of an Israeli town's "
        "district. nadlan_page: its link. land_parcel: its block, parcel and sub-parcel"
    )
    proposed: str


class HomeDetailsOut(Out):
    """Nor this: details of a property that the assistant suggests changing."""

    account_id: int
    name: str
    country: str
    changes: list[DetailChangeOut]
    house_price_index: str | None = Field(
        description="the index that approving gives it, as in `changes`, also when it has it now. "
        "null: none was suggested, so a new city in Israel chooses it"
    )


class ValueCorrectionOut(Out):
    """Nor this: a property's saved value that the assistant suggests correcting."""

    account_id: int
    name: str
    currency: str
    now: HomeValueOut
    proposed: HomeValueOut = Field(description="the whole value as it would be")


class ProposedAnswerOut(Out):
    answer: str = Field(
        description="none (quiet) · split, trade · pair, not_a_transfer, arrival, sold, given, "
        "elsewhere (transfers) · track, none_of_these · closed, kept_open · same, different · a "
        "security's kind · types (a file's actions) · tags · new_property · "
        "details (a property's) · correct_value · new_account · of a waiting file: "
        "account, new, period, date, dates, same, different (row_same) · of a property's "
        "address: yes, no, look_up · tag_name · portfolio · notices"
    )
    account_id: int | None = Field(
        None, description="arrival: where the units arrived. account: whose the file is"
    )
    name: str | None = Field(None, description="new: the account's name")
    account_kind: AccountKind | None = Field(None, description="new: null where there is one kind")
    start: date | None = Field(None, description="period")
    end: date | None = None
    day: date | None = Field(None, description="date: the day the holdings are of")
    row_days: list[RowDayOut] | None = Field(None, description="dates: of the rows it names")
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
    file: FileAskedOut | None = None
    tags: TagsAskedOut | None = None
    new_property: NewHomeOut | None = None
    details: HomeDetailsOut | None = None
    value_correction: ValueCorrectionOut | None = None
    new_account: NewAccountOut | None = None
    address: AddressAskedOut | None = None
    tag_name: TagNameOut | None = None
    portfolio: PortfolioAskedOut | None = None
    notices: NoticesAskedOut | None = None


class ApproveProposalIn(In):
    id: Id
    seen: Annotated[str, Field(max_length=64, description="`seen` of the proposal as shown")]
    another: bool = Field(
        False,
        description="a new property or account is another one than those in its `alike`",
    )


class ApproveProposalsIn(In):
    proposals: list[ApproveProposalIn] = Field(min_length=1, max_length=proposals.MOST_WAITING)


class NotApprovedOut(Out):
    id: int
    code: str = Field(
        description="why: proposal_gone (it ended, or was decided on), proposal_changed (its "
        "question reads otherwise than was shown), value_changed (the saved value it corrects "
        "was changed or deleted), same_property (the portfolio has one with "
        "its name or address, and `another` wasn't said), same_account (the same of an account's "
        "name or number), or what the question's own route answers"
    )


class ApprovedOut(Out):
    approved: list[int]
    not_approved: list[NotApprovedOut]


def _value(v: Value) -> HomeValueOut:
    return HomeValueOut(date=v.day, month_only=v.month_only, amount=v.amount, kind=v.kind)


def _correction(session: Session, p: Proposal) -> ValueCorrectionOut:
    found = proposals.correction_now(session, p)
    assert found is not None  # `state` found it
    account = session.get_one(Account, found.value.account_id)
    return ValueCorrectionOut(
        account_id=account.id, name=account.display_name, currency=account.base_currency,
        now=_value(found.now), proposed=_value(found.proposed),
    )  # fmt: skip


def _new_home(session: Session, p: Proposal) -> NewHomeOut:
    home = proposals.new_home(p)
    return NewHomeOut(
        name=home.name, country=home.country, currency=CURRENCIES[home.country],
        occupancy=home.occupancy, city=home.city, street=home.street, area_sqm=home.area_sqm,
        has_mortgage=home.has_mortgage,
        house_price_index=None if home.index_series is None else index_name(home.index_series),
        nadlan_url=nadlan_url(home.nadlan_page), land_parcel=home.land_parcel,
        first_value=_value(home.first),
        alike=[AlikePropertyOut.model_validate(a) for a in proposals.alike_now(session, p)],
    )  # fmt: skip


def _new_account(session: Session, p: Proposal) -> NewAccountOut:
    new = proposals.new_account(p)
    found = proposals.accounts_alike_now(session, p)
    return NewAccountOut(
        institution=new.institution, name=new.name, kind=new.kind, number=new.number,
        alike=[AlikeAccountOut.model_validate(a) for a in found],
    )  # fmt: skip


def _written(field: str, value: proposals.Detail) -> str | None:
    if isinstance(value, str) and field == "index_series":
        return index_name(value)
    if isinstance(value, str) and field == "nadlan_page":
        return nadlan_url(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return f"{value:f}" if isinstance(value, Decimal) else value


def _details(session: Session, p: Proposal) -> HomeDetailsOut:
    account_id = proposals.home_of(p)
    index = p.answer["details"].get("index_series")
    return HomeDetailsOut(
        account_id=account_id, name=session.get_one(Account, account_id).display_name,
        country=session.get_one(Property, account_id).country,
        changes=[DetailChangeOut.model_validate(
            {"field": c.field, "now": _written(c.field, c.now),
             "proposed": _written(c.field, c.proposed)}
        ) for c in proposals.changes_now(session, p)],
        house_price_index=None if index is None else index_name(index),
    )  # fmt: skip


def _question(session: Session, p: Proposal, q: Asked | None) -> dict[str, Any]:
    kind = proposals.kind_of(p.subject)
    if kind is Kind.HOME:
        return {"new_property": _new_home(session, p)}
    if kind is Kind.DETAILS:
        return {"details": _details(session, p)}
    if kind is Kind.VALUE:
        return {"value_correction": _correction(session, p)}
    if kind is Kind.ACCOUNT:
        return {"new_account": _new_account(session, p)}
    if kind is Kind.TAG_NAME:
        tag = proposals.renamed_tag(session, p)
        assert tag is not None  # `state` found it
        return {"tag_name": TagNameOut(tag_id=tag.id, now=tag.name,
                                       proposed=p.answer["tag_name"])}  # fmt: skip
    if kind is Kind.PORTFOLIO:
        return {"portfolio": PortfolioAskedOut(
            name=session.get_one(Portfolio, p.portfolio_id).name,
            changes=[PortfolioChangeOut.model_validate(
                {"field": c.field, "now": c.now, "proposed": c.proposed}
            ) for c in proposals.portfolio_changes(session, p)],
        )}  # fmt: skip
    if kind is Kind.NOTICES:
        account = session.get_one(Account, proposals.home_of(p))
        return {"notices": NoticesAskedOut(account_id=account.id, name=account.display_name,
                                           months=proposals.notices_now(session, p))}  # fmt: skip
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
    if isinstance(about, AddressQuestion):
        return {"address": AddressAskedOut(
            account_id=about.account_id, name=about.name,
            address=f"{about.street}, {about.city}", matched=about.matched,
        )}  # fmt: skip
    if isinstance(about, FileQuestion):
        imp = about.imp
        return {"file": FileAskedOut(
            import_id=imp.id, file_name=imp.file_name, institution=imp.institution,
            report_kind=imp.report_kind, asks=about.asks,
            of_property=about.account is not None and not about.account.may_create,
            number=None if about.account is None else about.account.number,
            pair=None if about.pair is None else FilePairOut(
                number=about.pair.row.number, row=about.pair.row.row, other=about.pair.other
            ),
        )}  # fmt: skip
    fields = {
        Kind.QUIET: "quiet", Kind.SPLIT: "split", Kind.TRACK: "track", Kind.CLOSED: "closed",
        Kind.FUND: "same_fund", Kind.SECURITY: "security_kind",
    }  # fmt: skip
    return {fields[proposals.kind_of(p.subject)]: about}


def _answer(p: Proposal, q: Asked | None) -> ProposedAnswerOut:
    a = p.answer
    about = None if q is None else q.about
    if isinstance(about, FileQuestion):
        rows = {r.file_row_index: r for r in about.rows}
        return ProposedAnswerOut(
            answer=a["answer"], account_id=a.get("account"), name=a.get("name"),
            account_kind=a.get("kind"), start=a.get("start"), end=a.get("end"), day=a.get("day"),
            row_days=[RowDayOut(raw_action=rows[r["row"]].raw_action, amount=rows[r["row"]].amount,
                                day=r["day"]) for r in a["rows"]] if "rows" in a else None,
        )  # fmt: skip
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
            id=p.id, seen=proposals.token(session, p, q),
            mine=sender is not None and sender.id == user_id,
            sender=None if sender is None else sender.name or sender.email,
            reason=p.reason, source=p.source, created_at=p.created_at, answer=_answer(p, q),
            **_question(session, p, q),
        ))  # fmt: skip
    return out


# Those that say more about the accounts come first (quiet days before transfers, as in the CLI's
# questions), and joining two entries last, as it changes which security the others are about. Whose
# a file is comes before what else it asks, and before new accounts, which it could be of. Tags are
# added before one gets another name, as they are named by the old one (those named by the new one:
# `_in_order`), and an address is answered before another one takes its place.
ORDER = (Kind.QUIET, Kind.SPLIT, Kind.TRANSFER, Kind.TRACK, Kind.CLOSED, Kind.SECURITY,
         Kind.TAGS, Kind.TAG_NAME, Kind.PORTFOLIO, Kind.NOTICES, Kind.ADDRESS, Kind.VALUE,
         Kind.DETAILS, Kind.FILE_ACCOUNT, Kind.FILE_PERIOD, Kind.FILE_DATE, Kind.FILE_ROW_DATES,
         Kind.FILE_ROW_SAME, Kind.HOME, Kind.ACCOUNT, Kind.ACTIONS, Kind.FUND)  # fmt: skip


def _in_order(chosen: list[Proposal]) -> list[Proposal]:
    """The order to record them in. Tags named by a name that one of the others gives a tag come
    after it: before it they would make another tag of that name, and the tag couldn't have it."""
    renames = [p for p in chosen if proposals.kind_of(p.subject) is Kind.TAG_NAME]
    given = tags.tag_names([p.answer["tag_name"] for p in renames]).keys()

    def place(p: Proposal) -> tuple[int, bool, int]:
        kind = proposals.kind_of(p.subject)
        if kind is Kind.TAGS and given & tags.tag_names(p.answer["tags"]).keys():
            return ORDER.index(Kind.TAG_NAME), True, p.id
        return ORDER.index(kind), False, p.id

    return sorted(chosen, key=place)


def _add_home(session: Session, portfolio: Portfolio, p: Proposal) -> None:
    home = proposals.new_home(p)
    details = add_property(
        session, portfolio, name=home.name, country=home.country, occupancy=home.occupancy,
        first=home.first, today=local_today(),
        index_series=home.index_series or index_of(home.country, home.city),
        city=home.city, street=home.street, area_sqm=home.area_sqm,
        has_mortgage=home.has_mortgage,
    )  # fmt: skip
    details.nadlan_page = home.nadlan_page
    details.land_parcel = home.land_parcel
    after_added(session, details)
    # For the assistant, which goes on with its rows and values (`list_prepared`).
    p.answer = p.answer | {"account": details.account_id}


def _correct_value(session: Session, p: Proposal) -> None:
    found = proposals.correction_now(session, p)
    assert found is not None  # `state` found it, under the same lock
    details = session.get_one(Property, found.value.account_id)
    set_value(session, details, found.proposed, local_today(), found.value)
    # As its form does: the property's first day may move, and its waiting files go by it.
    account = session.get_one(Account, details.account_id)
    mark_previews_due(session, account.portfolio_id, accounts=[account.id])


def _add_account(session: Session, portfolio: Portfolio, p: Proposal) -> None:
    new = proposals.new_account(p)
    account = add_account(
        session, portfolio.id, institution=new.institution, name=new.name, kind=new.kind,
        number=new.number,
    )  # fmt: skip
    p.answer = p.answer | {"account": account.id}  # as a property's


def _asks_if_same(session: Session, p: Proposal) -> str | None:
    """Why it isn't added unless the person said that it is another one. An account whose number is
    taken can't be added even so: `add_account` says it."""
    kind = proposals.kind_of(p.subject)
    if kind is Kind.HOME and proposals.alike_now(session, p):
        return "same_property"
    if kind is Kind.ACCOUNT:
        found = proposals.accounts_alike_now(session, p)
        if found and not any(a.taken for a in found):
            return "same_account"
    return None


def _file_answer(p: Proposal) -> ImportPatch:
    """As the person's own answer on the file's card."""
    a = p.answer
    match a["answer"]:
        case "account":
            return ImportPatch(account_id=a["account"])
        case "new":
            kind = None if a["kind"] is None else AccountKind(a["kind"])
            return ImportPatch(new_account=NewAccountIn(display_name=a["name"], account_kind=kind))
        case "period":
            start, end = date.fromisoformat(a["start"]), date.fromisoformat(a["end"])
            return ImportPatch(period=PeriodIn(start=start, end=end))
        case "date":
            return ImportPatch(as_of=date.fromisoformat(a["day"]))
    return ImportPatch(row_dates=[
        RowDateIn(file_row_index=r["row"], date=date.fromisoformat(r["day"])) for r in a["rows"]
    ])  # fmt: skip


def _rename_tag(session: Session, portfolio: Portfolio, p: Proposal) -> None:
    tag = proposals.renamed_tag(session, p)
    assert tag is not None  # `state` found it, under the same lock
    tag.name, tag.name_key = tags.new_name(session, portfolio, tag, p.answer["tag_name"])
    session.flush()


def _tags_renamed(p: Proposal, renamed: dict[str, str]) -> list[str]:
    """The tags it names, one that was just given another name by that one: by its old name, it
    would be made again."""
    named = tags.tag_names(p.answer["tags"])
    return [renamed.get(key, name) for key, name in named.items()]


def _change_portfolio(session: Session, portfolio: Portfolio, user: User, p: Proposal) -> None:
    wanted = {"name": None, "language": None} | p.answer["portfolio"]
    body = PortfolioPatch(name=wanted["name"], locale=wanted["language"])
    portfolios.set_portfolio(session, user, portfolio, body)


def _stop_suggesting(session: Session, p: Proposal) -> None:
    details = session.get_one(Property, proposals.home_of(p))
    details.notices_dismissed_to = proposals.notices_now(session, p)[-1]


def _answer_address(
    session: Session, settings: Settings, about: AddressQuestion, answer: str
) -> None:
    details = session.get_one(Property, about.account_id)
    if about.matched is None:
        properties.look_up_address(settings, details)
        return
    if not properties.settle_address(session, details, about.matched, answer == "yes"):
        raise properties.address_changed()
    session.refresh(details)


def _record(
    session: Session, settings: Settings, portfolio: Portfolio, user: User, p: Proposal,
    q: Asked | None, healths: dict[int, AccountHealth], renamed: dict[str, str],
) -> None:  # fmt: skip
    """The answer, as the approver's own. What an admin alone may answer is never among them.
    `healths`: the accounts' health now, for an answer about a transfer. `renamed`: the names that
    tags were just given, by the key of the old one."""
    answer, kind = p.answer["answer"], proposals.kind_of(p.subject)
    if kind is Kind.HOME:
        _add_home(session, portfolio, p)
        return
    if kind is Kind.DETAILS:
        details = session.get_one(Property, proposals.home_of(p))
        set_details(session, details, proposals.as_details(p.answer["details"]))
        return
    if kind is Kind.VALUE:
        _correct_value(session, p)
        return
    if kind is Kind.ACCOUNT:
        _add_account(session, portfolio, p)
        return
    if kind is Kind.TAG_NAME:
        _rename_tag(session, portfolio, p)
        return
    if kind is Kind.PORTFOLIO:
        _change_portfolio(session, portfolio, user, p)
        return
    if kind is Kind.NOTICES:
        _stop_suggesting(session, p)
        return
    if q is None:
        tags.add_tags(session, portfolio, proposals.tagged_security(p), _tags_renamed(p, renamed))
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
    elif isinstance(about, AddressQuestion):
        _answer_address(session, settings, about, answer)
    elif isinstance(about, FileQuestion) and about.pair is not None:
        imports.answer_file_row(session, settings, portfolio, user, about.imp.id,
                                about.pair.row.number, about.pair.other.key, p)  # fmt: skip
    elif isinstance(about, FileQuestion):
        imports.answer_file(session, settings, portfolio, user, about.imp.id, _file_answer(p))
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
    except (DepositError, TrackLinkError, ClosedError, PropertyError, AccountError) as e:
        return e.code
    except (same_fund.QuestionClosedError, KindClosedError):
        return "question_closed"
    except PreviewChangedError:  # the pair isn't there any more, and the preview is behind
        return "proposal_changed"
    except (ImportError_, ParseError):
        return "import_error"
    except IntegrityError:  # another request made the same tag, say
        return "proposal_changed"
    except MergeConflictError:
        return "question_closed"
    except ValueError:
        return "not_suggested"
    return None


def _gone(session: Session, portfolio_id: int, proposal_id: int) -> str:
    changed = proposals.value_changed(session, portfolio_id, proposal_id)
    return "value_changed" if changed else "proposal_gone"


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
    ids = {c.id for c in body.proposals}
    names = any(
        p.id in ids and proposals.kind_of(p.subject) is Kind.PORTFOLIO
        for p in proposals.waiting_for(session, portfolio.id)
    )
    # A portfolio's name is checked and kept under one lock until the commit, taken before the
    # portfolio's own as the route that renames one does.
    with portfolios.names_lock(session) if names else nullcontext():
        return _approve(body, session, portfolio, settings, user, db, tasks)


def _approve(
    body: ApproveProposalsIn, session: Session, portfolio: Portfolio, settings: Settings,
    user: User, db: Database, tasks: BackgroundTasks,
) -> ApprovedOut:  # fmt: skip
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
    renamed: dict[str, str] = {}  # the names tags were just given, by the key of the old one
    with uncached(session):  # what is checked is what the lock holds
        found = {p.id: p for p in proposals.waiting_for(session, portfolio.id)}
        chosen = {c.id: c for c in body.proposals}
        refused |= {i: _gone(session, portfolio.id, i) for i in chosen.keys() - found.keys()}
        asked = proposals.by_subject(proposals.asked_now(session, settings, portfolio.id))
        held = portfolio_security_ids(session, portfolio.id)
        open_tags = {
            i for i in chosen.keys() & found.keys()
            if proposals.kind_of(found[i].subject) is Kind.TAGS
            and proposals.state(session, found[i], asked, held, now) is State.OPEN
        }  # fmt: skip
        for p in _in_order([found[i] for i in chosen.keys() & found.keys()]):
            id_ = p.id
            kind = proposals.kind_of(p.subject)
            if kind is Kind.TRANSFER:
                # After the quiet days and splits (ORDER), which change it.
                if not healths and (approved or p.answer["answer"] == "arrival"):
                    healths.update(healths_of(session, portfolio.id))
                if approved:  # an answer just recorded may change the question
                    asked.pop(p.subject, None)
                    asked |= proposals.transfer_now(session, portfolio.id, p.subject, healths)
            elif kind in proposals.OF_A_FILE.values() and approved:
                # An account made for another file, or anything else just recorded.
                before = asked.pop(p.subject, None)
                fresh = proposals.file_now(session, portfolio.id, p.subject)
                if kind is not Kind.FILE_ACCOUNT and before is not None and not before.reading:
                    # Its preview is due only because of those: they change whose it may be, never
                    # its days or its rows (and a pair is looked for again as its answer is
                    # recorded). Recording this one makes the preview again.
                    fresh = {s: replace(q, reading=False) for s, q in fresh.items()}
                asked |= fresh
            held = portfolio_security_ids(session, portfolio.id)
            state = proposals.state(session, p, asked, held, now)
            q = asked.get(p.subject)
            # A new name just given to a tag the security has can be all that its tags asked for:
            # that is done, not gone.
            if state is State.GONE and not (renamed and id_ in open_tags):
                refused[id_] = _gone(session, portfolio.id, id_)
                continue
            if state is State.READING or proposals.token(session, p, q) != chosen[id_].seen:
                refused[id_] = "proposal_changed"
                continue
            if not chosen[id_].another and (same := _asks_if_same(session, p)) is not None:
                refused[id_] = same
                continue
            renaming = proposals.renamed_tag(session, p) if kind is Kind.TAG_NAME else None
            old_key = None if renaming is None else renaming.name_key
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
                            session, settings, portfolio, user, p, q, healths, renamed
                        )
                    )
                    if code is not None:
                        refused[id_] = code
                        raise _Refused
                    proposals.decide(p, ProposalStatus.APPROVED, user.id, now)
            except _Refused:
                continue  # nothing of it is kept
            approved.append(id_)
            if renaming is not None and old_key is not None:
                renamed[old_key] = renaming.name
                renamed.pop(renaming.name_key, None)  # that name is this tag's now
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
