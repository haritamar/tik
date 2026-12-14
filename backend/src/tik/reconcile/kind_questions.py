"""What a TASE security is, when nothing says (#36): its number is in none of TASE's lists in the
catalogs (a bond that matured, a share or a fund that was delisted) and no source prices it. Data
asks "What is NAME?" instead of keeping a default fund kind in silence.

The portfolio is asked only about securities it has rows of. A security is shared, so its managers
answer while no other portfolio has rows of it; once one does, only an admin is asked, and still
only in a portfolio that has rows of it (docs/plan/13-storage-backup-and-hosting-readiness.md,
"Reports and shared securities"). The answer is the security's kind with the source MANUAL, which
the kind rule never changes (`tik.marketdata.kinds`); no import says it, so a rebuild keeps it.
Reads the DB and the committed catalogs only."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.access import demo_ids
from tik.db.enums import ClaimField, KindSource, PriceSource, SecurityKind
from tik.db.models import Account, HoldingsSnapshot, Price, Security, Transaction
from tik.ingest.claims import lock_securities, open_claims, others_hold
from tik.marketdata import catalog, fund_catalog
from tik.marketdata.funder import FUNDER
from tik.marketdata.kinds import reclassify
from tik.marketdata.tase import tase_number
from tik.notes import Note
from tik.reconcile.early_reports import early_cuts, is_early

# What the user may say it is. Not money market: only the fund catalog says that of a fund.
ANSWERS = (SecurityKind.BOND, SecurityKind.MUTUAL_FUND, SecurityKind.STOCK, SecurityKind.ETF)
DEFAULTS = (SecurityKind.ETF, SecurityKind.MUTUAL_FUND)  # what it has while nothing says
# Prices some source gave for it: not a report's, a trade's or one entered by hand.
SOURCES = (PriceSource.YFINANCE, PriceSource.FUNDER, PriceSource.GSHEET,
           PriceSource.OTHER_LISTING, PriceSource.MAYA_FILE)  # fmt: skip


class KindClosedError(RuntimeError):
    """It isn't asked (of this user) any more, or there is no answer of theirs to take back."""


class KindNotAManagerError(RuntimeError):
    """A security nobody else holds is the portfolio's own: only its managers answer."""


@dataclass(frozen=True)
class KindQuestion:
    security_id: int
    name: str
    tase_number: str
    shared: bool  # another portfolio has rows of it, so only an admin is asked
    answer: SecurityKind | None  # None: open

    @property
    def note(self) -> Note:
        return Note("what_kind", f"What is {self.name} (security number {self.tase_number})?",
                    security_id=self.security_id, security_name=self.name,
                    number=self.tase_number)  # fmt: skip


def listed(number: str) -> bool:
    """Whether a TASE list in the catalogs has the number."""
    return (
        fund_catalog.lookup(number) is not None
        or catalog.listing_kind(number) is not None
        or number.strip().lstrip("0") in catalog.catalog()
    )


def unknown_kind(session: Session, security: Security) -> bool:
    """Whether nothing says what the security is: it has the default kind, a TASE number in no
    list, and no price from a source (nor Funder as its own ticker: whoever set it says a fund)."""
    number = tase_number(security)
    if (
        number is None
        or security.kind not in DEFAULTS
        or security.kind_source is not None
        or security.ticker == FUNDER
        or listed(number)
    ):
        return False
    priced = select(Price.security_id).where(
        Price.security_id == security.id, Price.source.in_(SOURCES)
    )
    return session.scalar(priced.limit(1)) is None


def _counted_ids(session: Session, portfolio_id: int) -> set[int]:
    """The securities in the portfolio's transactions and holdings reports, but for those that only
    reports from before an account's transactions have: they count at their own values."""
    mine = select(Account.id).where(Account.portfolio_id == portfolio_id)
    traded = select(Transaction.security_id).where(
        Transaction.account_id.in_(mine), Transaction.security_id.is_not(None)
    )
    held = select(HoldingsSnapshot.security_id).where(
        HoldingsSnapshot.account_id.in_(mine), ~is_early(early_cuts(session, portfolio_id))
    )
    ids = {*session.scalars(traded.distinct()), *session.scalars(held.distinct())}
    return {i for i in ids if i is not None}


def kind_questions(session: Session, portfolio_id: int, is_admin: bool) -> list[KindQuestion]:
    """The portfolio's open questions and the answers that can be changed back, by name, as far as
    this user is the one who decides. None in the demo: nothing is answered there, and no list has
    its invented securities."""
    if portfolio_id in demo_ids(session):
        return []
    # A report that says it is a bond is asked about as that, by the admin's own question.
    claimed = {c.security_id for c in open_claims(session) if c.field is ClaimField.KIND}
    found = []
    ids = _counted_ids(session, portfolio_id)
    for security in session.scalars(select(Security).where(Security.id.in_(ids))).all():
        answered = security.kind_source is KindSource.MANUAL
        if security.tase_number is None or not (
            answered or (security.id not in claimed and unknown_kind(session, security))
        ):
            continue
        shared = others_hold(session, security.id, portfolio_id)
        if shared and not is_admin:
            continue
        found.append(KindQuestion(security.id, security.name, security.tase_number, shared,
                                  security.kind if answered else None))  # fmt: skip
    return sorted(found, key=lambda q: (q.name, q.security_id))


def _mine(
    session: Session, portfolio_id: int, is_admin: bool, can_manage: bool, security_id: int,
    answered: bool,
) -> Security:  # fmt: skip
    """The security, held until the transaction ends, when the user decides this now."""
    lock_securities(session, security_id)
    session.expire_all()
    found = next(
        (
            q
            for q in kind_questions(session, portfolio_id, is_admin)
            if q.security_id == security_id and (q.answer is not None) is answered
        ),
        None,
    )
    if found is None:
        raise KindClosedError
    if not found.shared and not can_manage:
        raise KindNotAManagerError
    return session.get_one(Security, security_id)


def answer_kind(
    session: Session, portfolio_id: int, is_admin: bool, can_manage: bool, security_id: int,
    kind: SecurityKind,
) -> None:  # fmt: skip
    """Record what the security is, for everyone who holds it. Doesn't commit."""
    if kind not in ANSWERS:
        raise ValueError(f"not an answer: {kind}")
    security = _mine(session, portfolio_id, is_admin, can_manage, security_id, answered=False)
    security.kind, security.kind_source = kind, KindSource.MANUAL
    session.flush()


def undo_kind(
    session: Session, portfolio_id: int, is_admin: bool, can_manage: bool, security_id: int
) -> None:
    """Take the answer back: the kind is the default or the rule's again, and the question
    returns while nothing says what the security is. Doesn't commit."""
    security = _mine(session, portfolio_id, is_admin, can_manage, security_id, answered=True)
    security.kind, security.kind_source = SecurityKind.ETF, None
    reclassify(session, security)
    session.flush()


def shared_open(session: Session, portfolio_ids: list[int]) -> list[int]:
    """The securities an admin is asked about in these portfolios because others hold them too."""
    return sorted({
        q.security_id
        for portfolio_id in portfolio_ids
        for q in kind_questions(session, portfolio_id, is_admin=True)
        if q.shared and q.answer is None
    })  # fmt: skip
