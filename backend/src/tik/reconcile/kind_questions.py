"""What a TASE security is, when nothing says (#36): its number is in none of TASE's lists in the
catalogs (a bond that matured, a share or a fund that was delisted) and no source prices it. Data
asks "What is NAME?" instead of keeping a default fund kind in silence.

A security is shared, so a portfolio's managers are asked only about one that no other portfolio has
rows of; once several have, only an admin is asked, in any portfolio, by its name and number and
never whose it is (#265; docs/plan/13-storage-backup-and-hosting-readiness.md, "Reports and shared
securities"). The answer (bond, mutual fund, money market, share or ETF) is the
security's kind with the source MANUAL, which the kind rule never changes (`tik.marketdata.kinds`);
no import says it, so a rebuild keeps it. A money market answer counts the whole value as money
market and has its prices' gaps judged as a money market fund's, as one the fund catalog lists.
A foreign security that the refresh found to be a bond (#38) is never an open question, but an
admin finds it among the answers, in case the lookup was wrong (#494).
Reads the DB and the committed catalogs only."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.access import demo_ids
from tik.db.enums import ClaimField, KindSource, PriceSource, SecurityKind
from tik.db.models import Account, HoldingsSnapshot, Price, Security, Transaction
from tik.ingest.claims import holders, lock_securities, open_claims
from tik.marketdata import catalog, fund_catalog
from tik.marketdata.funder import FUNDER
from tik.marketdata.kinds import from_bond_page
from tik.marketdata.tase import tase_number
from tik.notes import Note
from tik.reconcile.early_reports import early_cuts, is_early
from tik.reconcile.fund_questions import asks_ticker

# What the user may say it is. Money market too (#280): a fixed-term money market fund leaves
# TASE's list when it ends, and as a mutual fund it would count whole as unclassified.
ANSWERS = (SecurityKind.BOND, SecurityKind.MUTUAL_FUND, SecurityKind.MONEY_MARKET,
           SecurityKind.STOCK, SecurityKind.ETF)  # fmt: skip
DEFAULTS = (SecurityKind.ETF, SecurityKind.MUTUAL_FUND)  # what it has while nothing says
# Prices some source gave for it: not a report's, a trade's or one entered by hand. Nor a file from
# TASE's site or from Funder's bond page: they are read only for a security already known as a bond,
# so they settle nothing.
SOURCES = (PriceSource.YFINANCE, PriceSource.FUNDER, PriceSource.GSHEET,
           PriceSource.OTHER_LISTING, PriceSource.MAYA_FILE)  # fmt: skip


class KindClosedError(RuntimeError):
    """It isn't asked (of this user) any more, or has another answer than the one they saw."""


class KindNotAManagerError(RuntimeError):
    """A security nobody else holds is the portfolio's own: only its managers answer."""


@dataclass(frozen=True)
class KindQuestion:
    security_id: int
    name: str
    tase_number: str | None  # None: a foreign security's, whose number is a bank's own
    shared: bool  # several portfolios have rows of it, so only an admin is asked
    answer: SecurityKind | None  # None: open
    here: bool  # the portfolio it is asked in has rows of it, so its details open there
    found: bool = False  # nobody's answer: the refresh found the bond, and an admin may correct it

    @property
    def note(self) -> Note:
        if self.tase_number is None:
            return Note("what_kind_foreign", f"What is {self.name}?",
                        security_id=self.security_id if self.here else None,
                        security_name=self.name)  # fmt: skip
        return Note("what_kind", f"What is {self.name} (security number {self.tase_number})?",
                    security_id=self.security_id if self.here else None,
                    security_name=self.name, number=self.tase_number)  # fmt: skip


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
    priced = select(Price.source).where(Price.security_id == security.id, Price.source.in_(SOURCES))
    sources = set(session.scalars(priced.distinct()))
    if sources == {PriceSource.FUNDER}:
        return from_bond_page(session, security)
    return not sources


def found_by_refresh(security: Security) -> bool:
    """Whether it is a bond only because the refresh found that (`marketdata/foreign_bonds.py`)."""
    return (
        security.found_bond
        and security.kind is SecurityKind.BOND
        and security.kind_source is KindSource.CATALOG
        and tase_number(security) is None  # else TASE's lists said it
    )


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


def kind_questions(
    session: Session, portfolio_id: int | None, is_admin: bool
) -> list[KindQuestion]:
    """The open questions and the answers that can be changed, by name, as far as this user is the
    one who decides: the portfolio's own, that nobody else holds, and for an admin also those that
    several portfolios hold, whichever they are (one that a single other portfolio holds is its
    managers' to answer), and the bonds that the refresh found, with `found` (#494). With no
    portfolio: only those that several hold. None in the demo: nothing is answered
    there, and no list has its invented securities."""
    if portfolio_id in demo_ids(session):
        return []
    held = holders(session)
    ids = [i for i, owners in held.items()
           if (is_admin and len(owners) > 1) or owners == {portfolio_id}]  # fmt: skip
    # A report that says it is a bond is asked about as that, by the admin's own question.
    claimed = {c.security_id for c in open_claims(session) if c.field is ClaimField.KIND}
    counted: dict[int, set[int]] = {}

    def counts(security_id: int, owner: int) -> bool:
        if owner not in counted:
            counted[owner] = _counted_ids(session, owner)
        return security_id in counted[owner]

    found = []
    for security in session.scalars(select(Security).where(Security.id.in_(ids))).all():
        answered = security.kind_source is KindSource.MANUAL
        number = tase_number(security)
        if number is None:
            # Asked in the ticker question (`fund_questions`), so only its answer is listed here,
            # also of one in early statements alone.
            # And for an admin what the refresh found, to correct.
            if answered or (is_admin and found_by_refresh(security)):
                found.append(_question(security, None, held[security.id], True, portfolio_id))
            continue
        if not (answered or (security.id not in claimed and unknown_kind(session, security))):
            continue
        owners = held[security.id]
        if any(counts(security.id, owner) for owner in sorted(owners)):
            found.append(_question(security, number, owners, answered, portfolio_id))
    return sorted(found, key=lambda q: (q.name, q.security_id))


def _question(
    security: Security, number: str | None, owners: Collection[int], settled: bool,
    portfolio_id: int | None,
) -> KindQuestion:  # fmt: skip
    return KindQuestion(security.id, security.name, number, len(owners) > 1,
                        security.kind if settled else None, portfolio_id in owners,
                        found_by_refresh(security))  # fmt: skip


def _foreign_bond(session: Session, portfolio_id: int, security_id: int) -> bool:
    """Whether this portfolio is asked the security's ticker, whose other answer is that it is a
    bond (#38). One that only others hold answers as an unknown one. Never in the demo."""
    security = session.get(Security, security_id)
    return (
        security is not None
        and portfolio_id not in demo_ids(session)
        and portfolio_id in holders(session).get(security_id, ())
        and asks_ticker(session, security)
    )


def enter_kind(session: Session, security: Security, kind: SecurityKind) -> None:
    """Keep a person's answer, for everyone who holds the security: also one that an admin
    accepted as a suggestion (`tik.shared_facts`). Doesn't commit."""
    security.kind, security.kind_source = kind, KindSource.MANUAL
    session.flush()


def answer_kind(
    session: Session, portfolio_id: int, is_admin: bool, can_manage: bool, security_id: int,
    kind: SecurityKind, replaces: SecurityKind | None = None,
    before: Callable[[], object] = lambda: None,
) -> None:  # fmt: skip
    """Record what the security is, for everyone who holds it: the first answer, or another one in
    place of `replaces`, the answer the user was shown. An answer is only ever replaced, never
    taken back: by then nothing else may say what the security is, nor ask again (a source prices
    it, say). That a foreign security is a bond is the ticker question's answer too, and an admin's
    like its others; so is correcting a bond that the refresh found, whatever their role.
    `before` runs once the user may do it (the backup). Doesn't commit."""
    if kind not in ANSWERS:
        raise ValueError(f"not an answer: {kind}")
    lock_securities(session, security_id)
    session.expire_all()
    found = next(
        (
            q
            for q in kind_questions(session, portfolio_id, is_admin)
            if q.security_id == security_id and q.answer is replaces
        ),
        None,
    )
    bond = is_admin and kind is SecurityKind.BOND and replaces is None
    if found is None and not (bond and _foreign_bond(session, portfolio_id, security_id)):
        raise KindClosedError
    if found is not None and not (found.shared or found.found or can_manage):
        raise KindNotAManagerError
    before()
    enter_kind(session, session.get_one(Security, security_id), kind)


def shared_open(session: Session) -> list[int]:
    """The securities an admin is asked about, in any portfolio, because several hold them."""
    return [q.security_id for q in kind_questions(session, None, is_admin=True) if q.answer is None]
