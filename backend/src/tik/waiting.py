"""What waits for a person, for the morning's summary (`tik.notify`;
docs/plan/13-storage-backup-and-hosting-readiness.md, "Notifications on a device"): the questions
Data asks and the files that wait on it. Counted like Data's badge, from the same checks.

Each has a key that stays the same while it waits: of what it is about (an account, a day), not of a
transaction's id, which a rebuild changes. Missing prices and fund metadata aren't here: more files
are never required, so those may stay open for good."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik import suggestions
from tik.config import Settings
from tik.db.enums import ImportStatus
from tik.db.models import Import, Portfolio, Transaction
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


def files(session: Session, portfolio_id: int, now: datetime) -> list[Waiting]:
    """The portfolio's staged files that have waited about a day (but for one that is approved and
    being saved), and those that couldn't be read. One that waits for an action's type is a question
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
    return out
