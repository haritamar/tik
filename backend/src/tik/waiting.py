"""What waits for a person, for the morning's summary (`tik.notify`;
docs/plan/13-storage-backup-and-hosting-readiness.md, "Notifications on a device"): the questions
Data asks and the files that wait on it. Counted like Data's badge, from the same checks.

Each has a key that stays the same while it waits: of what it is about (an account, a day), not of a
transaction's id, which a rebuild changes. Missing prices and fund metadata aren't here: more files
are never required, so those may stay open for good."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik import sent_files, suggestions
from tik.config import Settings
from tik.db.enums import AddressCheck, ImportStatus, ReportKind
from tik.db.models import Account, Import, Portfolio, Property, Transaction
from tik.importers.added_values import BATCH_VERSIONS
from tik.ingest import claims, same_fund
from tik.ingest.staging import held_files, staged_since
from tik.reconcile.kind_questions import shared_open

if TYPE_CHECKING:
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
    from tik.api.schemas import AccountQuestionOut, AlikeOut, EstimatedRowOut, FileRowOut
    from tik.reconcile.health import AccountHealth

    type About = (
        QuietOut | SplitQuestionOut | TrackLinkOut | ClosedOut | SameFundOut | KindQuestionOut
        | TransferOut
    )  # fmt: skip

QUESTION = "question"
FILE = "file"

# A staged file counts once it has waited about a day, so one that is dealt with at once never does.
# Less than 24 hours: what was added yesterday morning counts this morning, not the next.
FILE_WAITS = timedelta(hours=20)


@dataclass(frozen=True)
class TransferOut:
    """A transfer out that waits for an answer, with everything the checks say of it."""

    row: Transaction
    pairs: list[PairOut]
    cash_pairs: list[CashPairOut]
    arrivals: list[ArrivalOut]
    unmatched: list[UnmatchedOut]


@dataclass(frozen=True)
class Waiting:
    code: str
    key: str  # what it is, within the code
    at: datetime | None = None  # since when it waits; None: nothing says (a question)
    portfolio_id: int | None = None  # None: it is asked in any portfolio
    account_id: int | None = None
    # A question of the portfolio: what the check that asks it says (for the connector's list).
    about: About | None = field(default=None, compare=False, repr=False)


def questions(session: Session, settings: Settings, portfolio_id: int) -> list[Waiting]:
    """The questions Data asks about the portfolio, but for its files' (`files`) and those only an
    admin answers (`admin_questions`): one per question `count_open` counts."""
    # Not at the top: the API imports `tik.notify`, which imports this module.
    from tik.api.routes import datahealth as data

    portfolio = session.get_one(Portfolio, portfolio_id)
    found: list[tuple[str, int | None, About]] = []
    for q in data.quiet_check(session, portfolio, settings):
        # Not its end, which a later holdings report moves: the same gap.
        found.append((f"quiet:{q.account_id}:{q.start}", q.account_id, q))
    for s in data.splits_check(session, portfolio).questions:
        key = f"split:{s.account_id}:{s.security_id}:{s.start}:{s.end}"
        found.append((key, s.account_id, s))
    for t in data.tracks_check(session, portfolio):
        if t.open:
            found.append((f"track:{t.account_id}:{t.report_year}", t.account_id, t))
    for c in data.closed_check(session, portfolio):
        if c.open:
            found.append((f"closed:{c.account_id}:{c.data_as_of}", c.account_id, c))
    found += _transfers(session, portfolio)
    for f in data.same_funds_check(session, portfolio, False):
        found.append((_fund_key(f.survivor_id, f.duplicate_id), None, f))
    for k in data.kinds_check(session, portfolio, False):
        if k.answer is None:
            found.append((_kind_key(k.security_id), None, k))
    return _questions(portfolio_id, found)


def _transfers(
    session: Session, portfolio: Portfolio, healths: dict[int, AccountHealth] | None = None
) -> list[tuple[str, int | None, About]]:
    """One per transfer out that waits for an answer."""
    from tik.api.routes import datahealth as data  # as in `questions`

    found: list[tuple[str, int | None, About]] = []
    moved = (
        data.transfers_check(session, portfolio)
        if healths is None
        else data.transfers_open(session, portfolio, healths)
    )
    sent = data.waiting_outflows(moved)
    rows = select(Transaction).where(Transaction.id.in_(sent)).order_by(Transaction.id)
    for row in session.scalars(rows):
        what = row.security_id or row.currency
        out = TransferOut(
            row,
            [p for p in moved.pairs if p.out_id == row.id],
            [p for p in moved.cash_pairs if p.out_id == row.id],
            [a for a in moved.arrivals if a.out_id == row.id],
            [u for u in moved.unmatched if u.out_id == row.id],
        )
        found.append((f"transfer:{row.account_id}:{what}:{row.value_date}", row.account_id, out))
    return found


def _questions(portfolio_id: int, found: Iterable[tuple[str, int | None, About]]) -> list[Waiting]:
    return [
        Waiting(QUESTION, key, portfolio_id=portfolio_id, account_id=account_id, about=about)
        for key, account_id, about in _numbered(found)
    ]


def transfers(
    session: Session, portfolio_id: int, healths: dict[int, AccountHealth]
) -> list[Waiting]:
    """The questions about transfers alone, given the accounts' health now."""
    portfolio = session.get_one(Portfolio, portfolio_id)
    return _questions(portfolio_id, _transfers(session, portfolio, healths))


def _fund_key(one: int, other: int) -> str:
    return f"fund:{min(one, other)}:{max(one, other)}"


def _kind_key(security_id: int) -> str:
    return f"kind:{security_id}"


def _numbered(
    found: Iterable[tuple[str, int | None, About]],
) -> list[tuple[str, int | None, About]]:
    """Keys that are the same (two transfers of one security on one day) told apart by a number."""
    seen: Counter[str] = Counter()
    out = []
    for key, account_id, about in found:
        seen[key] += 1
        out.append((key if seen[key] == 1 else f"{key}#{seen[key]}", account_id, about))
    return out


def admin_questions(session: Session) -> list[Waiting]:
    """What an admin is asked in any portfolio: what reports say about securities that others hold
    too, what people suggest for a security, the currency of one that has none, pairs others hold
    too that look like one fund, and what a security of unknown kind is that several portfolios
    hold."""
    from tik.api.routes import admin

    return [
        Waiting(QUESTION, key)
        for key in (
            *(f"claim:{q.id}" for q in claims.open_claims(session)),
            *(f"suggestion:{a.id}" for a in suggestions.open_suggestions(session)),
            *(f"currency:{s.id}" for s in admin.currency_questions(session)),
            *(
                _fund_key(f.survivor_id, f.duplicate_id)
                for f in same_fund.asked(session, None, is_admin=True)
            ),
            *(_kind_key(i) for i in shared_open(session)),
        )
    ]


def action_files(session: Session, portfolio_id: int) -> list[Import]:
    """The portfolio's staged files that wait for an action's type, which Data asks: one with no
    account yet by its preview, as Data counts them. Not one being saved."""
    held = held_files(session, portfolio_id)
    staged = select(Import).where(
        Import.portfolio_id == portfolio_id,
        Import.status == ImportStatus.STAGED,
        Import.commit_run_id.is_(None),
    )
    return [
        imp
        for imp in session.scalars(staged.order_by(Import.id))
        if imp.id in held
        or (imp.account_id is None and (imp.preview_json or {}).get("unknown_actions"))
    ]


def action_key(import_id: int) -> str:
    return f"labels:{import_id}"


class FileAsks(StrEnum):
    """What the card of a waiting file asks, besides its actions' types."""

    ACCOUNT = "account"
    PERIOD = "period"
    DATE = "date"  # the day a holdings report is of
    ROW_DATES = "row_dates"  # of rows it gives only a period for: tik uses an estimate meanwhile
    ROW_SAME = "row_same"  # whether a manual file's row is one that a saved batch added


@dataclass(frozen=True)
class AlikePair:
    """A row of a manual file, and the added row it looks like."""

    row: FileRowOut
    other: AlikeOut


@dataclass(frozen=True)
class FileQuestion:
    imp: Import
    asks: FileAsks
    # ACCOUNT: as the file's preview has it. None: that preview isn't there to read.
    account: AccountQuestionOut | None = None
    rows: tuple[EstimatedRowOut, ...] = ()  # ROW_DATES
    pair: AlikePair | None = None  # ROW_SAME: one question for each pair

    @property
    def key(self) -> str:
        i = self.imp.id
        if self.pair is not None:
            # Short, as an assistant repeats it: the added row's key is a long one.
            other = hashlib.sha256(self.pair.other.key.encode()).hexdigest()[:12]
            return f"file_row_same:{i}:{self.pair.row.number}:{other}"
        return {
            FileAsks.ACCOUNT: f"file_account:{i}",
            FileAsks.PERIOD: f"file_period:{i}",
            FileAsks.DATE: f"file_date:{i}",
            FileAsks.ROW_DATES: f"file_row_dates:{i}",
        }[self.asks]

    @property
    def reading(self) -> bool:
        """The file's preview is being made again: what it asks may be old."""
        unread = self.asks is FileAsks.ACCOUNT and self.account is None
        return self.imp.preview_due is not None or unread

    @property
    def accounts(self) -> list[int]:
        """Those the file may be of, the one tik thinks it is included."""
        q = self.account
        if q is None:
            return []
        found = [c.account_id for c in q.candidates]
        if q.suggested_account_id is not None and q.suggested_account_id not in found:
            found.append(q.suggested_account_id)
        return found


def file_questions(
    session: Session, portfolio_id: int, import_id: int | None = None
) -> list[FileQuestion]:
    """What the cards of the portfolio's staged files ask (as `importFlow.ts` has it), and the rows
    dated by an estimate or that look like added ones; `action_files` has their actions. Not of
    one being saved, nor of what an assistant prepared, which names its own account and days."""
    staged = select(Import).where(
        Import.portfolio_id == portfolio_id,
        Import.status == ImportStatus.STAGED,
        Import.commit_run_id.is_(None),
    )
    if import_id is not None:
        staged = staged.where(Import.id == import_id)
    out: list[FileQuestion] = []
    for imp in session.scalars(staged.order_by(Import.id)):
        if imp.parser_version not in BATCH_VERSIONS:
            out += _asked_of(imp)
    return out


def _asked_of(imp: Import) -> list[FileQuestion]:
    from tik.api.schemas import AccountQuestionOut, EstimatedRowOut, FileRowOut  # as in `questions`

    preview, summary = imp.preview_json or {}, imp.summary_json or {}
    out = []
    try:
        asked = preview.get("account_question")
        account = None if asked is None else AccountQuestionOut.model_validate(asked)
        rows = tuple(EstimatedRowOut.model_validate(r) for r in preview.get("estimated_rows") or [])
        beside = [FileRowOut.model_validate(r) for r in preview.get("file_rows") or []]
    except ValidationError:  # an older release's: it is made again
        preview, account, rows, beside = {}, None, (), []
    # A preview that couldn't be made says nothing of the account, and asks nothing.
    if imp.account_id is None and (account is not None or not preview):
        out.append(FileQuestion(imp, FileAsks.ACCOUNT, account=account))
    if imp.report_kind is ReportKind.HOLDINGS:
        if imp.as_of is None or summary.get("as_of_source") == "file":
            out.append(FileQuestion(imp, FileAsks.DATE))
    elif imp.report_kind is ReportKind.TRANSACTIONS and (
        imp.period_from is None
        or imp.period_to is None
        or summary.get("period_source") == "suggested"
        or any(c["code"] == "rows_outside_period" for c in preview.get("conflicts") or [])
    ):
        out.append(FileQuestion(imp, FileAsks.PERIOD))
    if rows:
        out.append(FileQuestion(imp, FileAsks.ROW_DATES, rows=rows))
    out += [
        FileQuestion(imp, FileAsks.ROW_SAME, pair=AlikePair(row, other))
        for row in beside
        for other in row.alike
    ]
    return out


@dataclass(frozen=True)
class AddressQuestion:
    """What a property's card asks of its address."""

    account_id: int
    name: str
    street: str
    city: str
    matched: str | None  # what the lookup found, which reads otherwise. None: to be looked up
    failed: bool = False  # it was looked up, and that didn't work

    @property
    def key(self) -> str:
        return f"address:{self.account_id}"


def address_questions(
    session: Session, settings: Settings, portfolio_id: int
) -> list[AddressQuestion]:
    """Whether the address that was found is the property's, and one that isn't looked up, as the
    cards on Real estate have them (`Location.tsx`). Not among `questions`: Data doesn't ask them,
    and only the map waits for the answer."""
    found = session.execute(
        select(Property, Account.display_name)
        .join(Account, Account.id == Property.account_id)
        .where(Account.portfolio_id == portfolio_id)
        .order_by(Property.account_id)
    )
    out = []
    for p, name in found:
        if not p.street or not p.city:
            continue
        if p.address_check is AddressCheck.SUGGESTED and p.matched_address is not None:
            out.append(AddressQuestion(p.account_id, name, p.street, p.city, p.matched_address))
        elif settings.address_lookup and p.address_check in (None, AddressCheck.FAILED):
            failed = p.address_check is AddressCheck.FAILED
            out.append(AddressQuestion(p.account_id, name, p.street, p.city, None, failed))
    return out


def files(session: Session, portfolio_id: int, now: datetime) -> list[Waiting]:
    """The portfolio's staged files that have waited about a day (but for one that is approved and
    being saved), those that couldn't be read, and the price files and lists of sales that an
    assistant sent. One that waits for an action's type is a question
    on Data, and so here; once that is answered, it is a file that waits to be saved."""
    asked = {imp.id for imp in action_files(session, portfolio_id)}
    found = session.scalars(
        select(Import)
        .where(
            Import.portfolio_id == portfolio_id,
            Import.status.in_((ImportStatus.STAGED, ImportStatus.FAILED)),
            Import.commit_run_id.is_(None),
        )
        .order_by(Import.id)
    )
    out = []
    for imp in found:
        at, code = staged_since(imp), FILE
        if imp.status is ImportStatus.STAGED:
            at += FILE_WAITS
            if imp.id in asked:
                code = QUESTION
        if at <= now:
            key = action_key(imp.id) if code == QUESTION else f"import:{imp.id}"
            out.append(Waiting(code, key, at, portfolio_id, imp.account_id))
    for sent in sent_files.waits_here(session, portfolio_id):
        at = (sent.used_at or sent.created_at) + FILE_WAITS
        if at <= now:
            out.append(Waiting(FILE, f"sent:{sent.id}", at, portfolio_id))
    return out
