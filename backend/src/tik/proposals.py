"""Answers that a person's assistant proposed to tik's questions, tags for a security, a tag's or
the portfolio's new name, mortgage notices to stop suggesting, a new property, an existing one's
details or a correction to its saved value, and a new account
(docs/plan/21-connector-for-ai-assistants.md, "Proposed answers" and the sections after it): what
each is about, whether it still fits, and storing them. `tik.connector.proposing`,
`tik.connector.homes`, `tik.connector.value_corrections` and `tik.connector.new_accounts` take them
from an assistant;
`tik.api.routes.proposals` shows them on Data and applies those that a manager approves. A proposal
counts nowhere until then.

What a proposal is about (`subject`) and what it answers are kept by what survives a rebuild: an
account and a fingerprint (`transfers.row_key`), an account and a day, a file's id, a security's
id. Never by a transaction's id, which a rebuild changes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import astuple, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from tik import accounts, waiting
from tik.analytics.property_value import missing_notices
from tik.config import Settings
from tik.db.enums import (
    AccountKind,
    Institution,
    Occupancy,
    PropertyValueKind,
    ProposalStatus,
    TransferOutcome,
)
from tik.db.models import (
    Account,
    Import,
    Portfolio,
    PortfolioTag,
    Property,
    PropertyValue,
    Proposal,
    SecurityTag,
    Transaction,
)
from tik.properties import Alike, Value, alike, name_key
from tik.reconcile.freshness import local_today
from tik.reconcile.kind_questions import ANSWERS
from tik.reconcile.transfers import row_key
from tik.text import normalize_text
from tik.waiting import AddressQuestion, AlikePair, FileAsks, FileQuestion, TransferOut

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
        | TransferOut | Import | FileQuestion | AddressQuestion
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
    FILE_ACCOUNT = "file_account"  # what else a waiting file asks
    FILE_PERIOD = "file_period"
    FILE_DATE = "file_date"
    FILE_ROW_DATES = "file_row_dates"
    FILE_ROW_SAME = "file_row_same"
    ADDRESS = "address"  # whether the address found is a property's, or to have it looked up
    TAGS = "tags"  # no question: tags the assistant suggests
    TAG_NAME = "tag_name"  # nor these: another name for a tag,
    PORTFOLIO = "portfolio"  # for the portfolio, or its language,
    NOTICES = "notices"  # a mortgage's notices to stop suggesting,
    HOME = "home"  # a new property,
    DETAILS = "details"  # what to change in one,
    VALUE = "value"  # a correction to a value it has,
    ACCOUNT = "account"  # and a new account


OF_A_FILE = {
    FileAsks.ACCOUNT: Kind.FILE_ACCOUNT,
    FileAsks.PERIOD: Kind.FILE_PERIOD,
    FileAsks.DATE: Kind.FILE_DATE,
    FileAsks.ROW_DATES: Kind.FILE_ROW_DATES,
    FileAsks.ROW_SAME: Kind.FILE_ROW_SAME,
}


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


def file_subject(import_id: int, asks: FileAsks) -> str:
    return f"{OF_A_FILE[asks]}:{import_id}"


def row_subject(import_id: int, number: int, other: str) -> str:
    """Whether a manual file's row is the added row that has the fingerprint `other`."""
    return f"{file_subject(import_id, FileAsks.ROW_SAME)}:{number}:{other}"


def address_subject(account_id: int) -> str:
    return f"{Kind.ADDRESS}:{account_id}"


def notices_subject(account_id: int) -> str:
    return f"{Kind.NOTICES}:{account_id}"


def tag_name_subject(tag_id: int) -> str:
    return f"{Kind.TAG_NAME}:{tag_id}"


def portfolio_subject(portfolio_id: int) -> str:
    return f"{Kind.PORTFOLIO}:{portfolio_id}"


def tags_subject(security_id: int) -> str:
    return f"{Kind.TAGS}:{security_id}"


def home_subject(name: str) -> str:
    """A new property, by its name: sent again under the same name, it replaces the one that
    waits."""
    return f"{Kind.HOME}:{_hash(name_key(name))}"


def details_subject(account_id: int) -> str:
    return f"{Kind.DETAILS}:{account_id}"


def value_subject(account_id: int, value_id: int) -> str:
    return f"{Kind.VALUE}:{account_id}:{value_id}"


def account_subject(institution: Institution, name: str) -> str:
    """A new account, by its institution and name, as a new property goes by its name."""
    return f"{Kind.ACCOUNT}:{_hash([institution.value, accounts.name_key(name)])}"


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


def _pair_reads(pair: AlikePair) -> list[object]:
    """The two movements but for their securities' names, which can change with nothing else."""
    return [
        [str(a.day), a.type, a.currency, f"{a.amount.normalize():f}",
         None if a.quantity is None else f"{a.quantity.normalize():f}", a.property_item]
        for a in (pair.row.row, pair.other)
    ]  # fmt: skip


def _of_file(session: Session, q: FileQuestion) -> Asked:
    """What a file asks stays the same while its other questions are answered: what tik suggests (a
    period that follows the account's saved data, say) isn't in it."""
    reads: list[object] = []
    if q.asks is FileAsks.ACCOUNT and q.account is not None:
        # With their names: an id can come to be another account's.
        known = [(i, session.get(Account, i)) for i in q.accounts]
        reads = [[[i, a.display_name] for i, a in known if a is not None],
                 q.account.may_create, q.account.needs_kind]  # fmt: skip
    elif q.asks is FileAsks.ROW_DATES:
        reads = [[r.file_row_index, r.raw_action, f"{r.amount.normalize():f}", str(r.within_from),
                  str(r.within_to)] for r in q.rows]  # fmt: skip
    subject = file_subject(q.imp.id, q.asks)
    shown: list[object] = [q.imp.file_name, reads, None if q.account is None else q.account.number]
    if q.pair is not None:
        subject = row_subject(q.imp.id, q.pair.row.number, q.pair.other.key)
        reads = _pair_reads(q.pair)
        # Not the row's own fingerprint: leaving out an equal row above it changes that.
        shown = [q.imp.file_name, q.pair.row.row.model_dump(mode="json", exclude={"key"}),
                 q.pair.other.model_dump(mode="json")]  # fmt: skip
    return Asked(q.key, subject, _hash([subject, reads]), shown, q, reading=q.reading)


def _of_address(q: AddressQuestion) -> Asked:
    subject = address_subject(q.account_id)
    offers: tuple[Answer, ...] = ({"answer": "look_up"},)
    if q.matched is not None:
        offers = ({"answer": "yes"}, {"answer": "no"})
    return Asked(
        q.key, subject, _hash([subject, q.street, q.city, q.matched]), astuple(q), q, offers
    )  # fmt: skip


def file_now(session: Session, portfolio_id: int, subject: str) -> dict[str, Asked]:
    """The question about one file as it is asked now, by its subject (empty: it isn't asked): an
    answer about another file can change it, by making an account."""
    import_id = int(subject.split(":")[1])
    found = by_subject(
        _of_file(session, q) for q in waiting.file_questions(session, portfolio_id, import_id)
    )
    return {subject: found[subject]} if subject in found else {}


def asked_now(session: Session, settings: Settings, portfolio_id: int) -> list[Asked]:
    """The questions Data asks a manager of the portfolio who isn't an admin: one about a security
    that others hold too isn't here, and nothing says why."""
    return [
        *(_asked(session, w) for w in waiting.questions(session, settings, portfolio_id)),
        *(_of_file(session, q) for q in waiting.file_questions(session, portfolio_id)),
        *(_actions(imp) for imp in waiting.action_files(session, portfolio_id)),
        *(_of_address(q) for q in waiting.address_questions(session, settings, portfolio_id)),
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
    return _about_id(p)


@dataclass(frozen=True)
class NewHome:
    """A proposed property, as `tik.properties.add_property` takes it."""

    name: str
    country: str
    occupancy: Occupancy
    first: Value
    city: str | None = None
    street: str | None = None
    area_sqm: Decimal | None = None
    has_mortgage: bool | None = None
    index_series: str | None = None  # None: its city's
    nadlan_page: str | None = None
    land_parcel: str | None = None

    def stored(self) -> Answer:
        v = self.first
        return {"answer": "new_property", "property": {
            "name": self.name, "country": self.country, "occupancy": self.occupancy.value,
            "city": self.city, "street": self.street, "area_sqm": _plain(self.area_sqm),
            "has_mortgage": self.has_mortgage, "index_series": self.index_series,
            "nadlan_page": self.nadlan_page, "land_parcel": self.land_parcel,
            "date": v.day.isoformat(),
            "month_only": v.month_only, "amount": _plain(v.amount), "kind": v.kind.value,
        }}  # fmt: skip


def _plain(value: Decimal | None) -> str | None:
    return None if value is None else f"{value:f}"


def new_home(p: Proposal) -> NewHome:
    a = p.answer["property"]
    first = Value(date.fromisoformat(a["date"]), Decimal(a["amount"]),
                  PropertyValueKind(a["kind"]), a["month_only"])  # fmt: skip
    return NewHome(
        name=a["name"], country=a["country"], occupancy=Occupancy(a["occupancy"]), first=first,
        city=a["city"], street=a["street"],
        area_sqm=None if a["area_sqm"] is None else Decimal(a["area_sqm"]),
        has_mortgage=a["has_mortgage"],
        # Not in one that was sent before tik took them.
        index_series=a.get("index_series"), nadlan_page=a.get("nadlan_page"),
        land_parcel=a.get("land_parcel"),
    )  # fmt: skip


def alike_now(session: Session, p: Proposal) -> list[Alike]:
    """The portfolio's properties that the proposed one may be: the approver says it is another."""
    home = new_home(p)
    return alike(session, p.portfolio_id, name=home.name, country=home.country, city=home.city,
                 street=home.street)  # fmt: skip


@dataclass(frozen=True)
class NewAccount:
    """A proposed account, as `tik.accounts.add_account` takes it."""

    institution: Institution
    name: str
    kind: AccountKind
    number: str | None

    def stored(self) -> Answer:
        return {"answer": "new_account", "new_account": {
            "institution": self.institution.value, "name": self.name, "kind": self.kind.value,
            "number": self.number,
        }}  # fmt: skip


def new_account(p: Proposal) -> NewAccount:
    a = p.answer["new_account"]
    return NewAccount(Institution(a["institution"]), a["name"], AccountKind(a["kind"]), a["number"])


def accounts_alike_now(session: Session, p: Proposal) -> list[accounts.Alike]:
    """The portfolio's accounts that the proposed one may be: the approver says it is another."""
    new = new_account(p)
    return accounts.alike(session, p.portfolio_id, institution=new.institution, name=new.name,
                          number=new.number)  # fmt: skip


def tag_digest(tag: PortfolioTag) -> str:
    """Which tag it is, whatever its name: its id alone could come to be a later tag's."""
    return _hash([tag.id, tag.created_at.isoformat()])


def renamed_tag(session: Session, p: Proposal) -> PortfolioTag | None:
    """The tag that a new name is proposed for; None once it was deleted."""
    tag = session.get(PortfolioTag, _about_id(p))
    if tag is None or tag.portfolio_id != p.portfolio_id or tag_digest(tag) != p.asked:
        return None
    return tag


def notices_now(session: Session, p: Proposal) -> list[date]:
    """The months to stop suggesting: of those it was about, the ones still missing. A month that
    came to be missing since isn't among them, and goes on being suggested."""
    account = session.get(Account, home_of(p))
    details = session.get(Property, home_of(p))
    if account is None or details is None or account.portfolio_id != p.portfolio_id:
        return []
    through = date.fromisoformat(p.answer["through"])
    return [m for m in missing_notices(session, details, local_today()) if m <= through]


type Detail = str | bool | Decimal | None


@dataclass(frozen=True)
class Change:
    """A property's detail, as it is now and as it is proposed."""

    field: str
    now: Detail
    proposed: Detail


def as_details(stored: Answer) -> dict[str, Any]:
    """Proposed details as `tik.properties.set_details` takes them."""
    read = {"area_sqm": Decimal, "occupancy": Occupancy}
    return {field: read.get(field, lambda v: v)(value) for field, value in stored.items()}


def changes_to(session: Session, account_id: int, wanted: dict[str, Any]) -> list[Change]:
    """Which of these details differ from the property's own now."""
    details, account = session.get_one(Property, account_id), session.get_one(Account, account_id)
    found = []
    for field, value in wanted.items():
        now = account.display_name if field == "name" else getattr(details, field)
        if now != value:
            found.append(Change(field, now, value))
    return found


def portfolio_changes(session: Session, p: Proposal) -> list[Change]:
    """What of the portfolio itself approving would change."""
    portfolio = session.get_one(Portfolio, p.portfolio_id)
    now = {"name": portfolio.name, "language": portfolio.locale.value}
    wanted: dict[str, str] = p.answer["portfolio"]
    return [Change(f, now[f], value) for f, value in wanted.items() if now[f] != value]


def _about_id(p: Proposal) -> int:
    return int(p.subject.partition(":")[2])


def home_of(p: Proposal) -> int:
    return _about_id(p)


def changes_now(session: Session, p: Proposal) -> list[Change]:
    """What approving the proposed details would change: nothing once the property is gone."""
    account = session.get(Account, home_of(p))
    if account is None or account.portfolio_id != p.portfolio_id:
        return []
    if session.get(Property, account.id) is None:
        return []
    return changes_to(session, account.id, as_details(p.answer["details"]))


def as_saved(v: PropertyValue) -> Value:
    return Value(v.date, v.amount, v.kind, v.month_only)


def value_digest(v: PropertyValue) -> str:
    """The value as it was when the correction was sent: one to another value than that isn't
    applied. Its id alone could come to be a later value's."""
    return _hash([v.account_id, v.id, v.date, v.month_only, v.kind, f"{v.amount.normalize():f}"])


@dataclass(frozen=True)
class Correction:
    """A property's saved value, and as it is proposed."""

    value: PropertyValue
    now: Value
    proposed: Value


def corrected_value(p: Proposal) -> tuple[int, int]:
    """The property, and its value that a correction is about."""
    _, account_id, value_id = p.subject.split(":")
    return int(account_id), int(value_id)


def correction_now(session: Session, p: Proposal) -> Correction | None:
    """None once the value was changed or deleted."""
    account_id, value_id = corrected_value(p)
    account, value = session.get(Account, account_id), session.get(PropertyValue, value_id)
    if account is None or account.portfolio_id != p.portfolio_id:
        return None
    if value is None or value.account_id != account_id or value_digest(value) != p.asked:
        return None
    a, now = p.answer["value"], as_saved(value)
    return Correction(value, now, Value(
        day=date.fromisoformat(a["date"]) if "date" in a else now.day,
        amount=Decimal(a["amount"]) if "amount" in a else now.amount,
        kind=PropertyValueKind(a["kind"]) if "kind" in a else now.kind,
        month_only=a.get("month_only", now.month_only),
    ))  # fmt: skip


def end_changed_corrections(session: Session, portfolio_id: int) -> None:
    """A person changed or deleted a property's value: a correction to it ends, and doesn't come
    back with the value."""
    now = datetime.now(UTC)
    for p in waiting_for(session, portfolio_id):
        if kind_of(p.subject) is Kind.VALUE and correction_now(session, p) is None:
            end(p, now)


def value_changed(session: Session, portfolio_id: int, proposal_id: int) -> bool:
    """Whether it was a correction that ended because its value is no longer what it was."""
    p = session.get(Proposal, proposal_id)
    return (
        p is not None
        and p.portfolio_id == portfolio_id
        and p.status in (ProposalStatus.WAITING, ProposalStatus.ENDED)
        and kind_of(p.subject) is Kind.VALUE
        and correction_now(session, p) is None
    )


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
    if kind_of(p.subject) is Kind.TAG_NAME:  # renamed since: shown with the name it has now
        tag = renamed_tag(session, p)
        return State.GONE if tag is None or tag.name == p.answer["tag_name"] else State.OPEN
    if kind_of(p.subject) is Kind.PORTFOLIO:
        return State.OPEN if portfolio_changes(session, p) else State.GONE
    if kind_of(p.subject) is Kind.NOTICES:
        return State.OPEN if notices_now(session, p) else State.GONE
    if kind_of(p.subject) in (Kind.HOME, Kind.ACCOUNT):
        return State.OPEN
    if kind_of(p.subject) is Kind.DETAILS:  # one that changed since is shown as it is now
        return State.OPEN if changes_now(session, p) else State.GONE
    if kind_of(p.subject) is Kind.VALUE:
        # Also when it is what is saved already: `list_prepared` would tell the amount otherwise.
        return State.GONE if correction_now(session, p) is None else State.OPEN
    q = asked.get(p.subject)
    if q is None:
        return State.GONE
    if kind_of(p.subject) in (Kind.ACTIONS, *OF_A_FILE.values()):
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


def token(session: Session, p: Proposal, q: Asked | None) -> str:
    """What a person is shown: the proposal, and everything its question says, or what the property
    it is about is like now."""
    said = [p.id, p.subject, p.answer, p.reason, p.source, p.created_at.isoformat()]
    shown = None if q is None else q.shown
    if kind_of(p.subject) is Kind.HOME:
        shown = [astuple(a) for a in alike_now(session, p)]
    elif kind_of(p.subject) is Kind.ACCOUNT:
        shown = [astuple(a) for a in accounts_alike_now(session, p)]
    elif kind_of(p.subject) is Kind.TAG_NAME and (tag := renamed_tag(session, p)) is not None:
        shown = [tag.name]
    elif kind_of(p.subject) is Kind.PORTFOLIO:
        shown = [astuple(c) for c in portfolio_changes(session, p)]
    elif kind_of(p.subject) is Kind.NOTICES:
        shown = [session.get_one(Account, home_of(p)).display_name, notices_now(session, p)]
    elif kind_of(p.subject) is Kind.DETAILS:
        shown = [session.get_one(Account, home_of(p)).display_name,
                 [astuple(c) for c in changes_now(session, p)]]  # fmt: skip
    elif kind_of(p.subject) is Kind.VALUE and (found := correction_now(session, p)) is not None:
        shown = [session.get_one(Account, corrected_value(p)[0]).display_name,
                 astuple(found.now), astuple(found.proposed)]  # fmt: skip
    return _hash([said, shown])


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


def row_answered(
    session: Session, portfolio_id: int, import_id: int, number: int, other: str | None = None,
    but: Proposal | None = None,
) -> None:  # fmt: skip
    """A person answered about a manual file's row: what was proposed for the same pair ends, or
    without `other` (the row is left out) for every pair of the row, but for the one they
    approved."""
    row = row_subject(import_id, number, "")
    now = datetime.now(UTC)
    for p in waiting_for(session, portfolio_id):
        if p is not but and (
            p.subject.startswith(row) if other is None else p.subject == row + other
        ):
            end(p, now)


def forget_property(session: Session, portfolio_id: int, account_id: int) -> None:
    """A property was deleted: what was proposed for it ends, and the proposal that made it no
    longer names it, as another account can get its id."""
    now = datetime.now(UTC)
    for p in waiting_for(session, portfolio_id):
        kind = kind_of(p.subject)
        of_one = kind in (Kind.DETAILS, Kind.ADDRESS, Kind.NOTICES)
        if (of_one and home_of(p) == account_id) or (
            kind is Kind.VALUE and corrected_value(p)[0] == account_id
        ):
            end(p, now)
    made = select(Proposal).where(
        Proposal.portfolio_id == portfolio_id,
        Proposal.status == ProposalStatus.APPROVED,
        Proposal.subject.startswith(f"{Kind.HOME}:"),
    )
    for p in session.scalars(made):
        if p.answer.get("account") == account_id:
            p.answer = p.answer | {"account": None}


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
