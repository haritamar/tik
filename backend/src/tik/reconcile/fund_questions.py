"""Funds the portfolio holds now that have no fee figure from any source: Data's question "no fee
figure for X", answered in the security's drawer (a manual entry). Reads the DB only; never blocks
anything (see docs/plan/09-fund-metadata.md, "Fund metadata")."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import ZERO, AccountData, AnalyticsError
from tik.analytics.fund_metadata import FUND_KINDS, FundFacts
from tik.db.enums import PriceUnit, SecurityKind
from tik.db.models import Account, FundMetadata, HoldingsSnapshot, Security, Transaction
from tik.marketdata import catalog, fund_catalog
from tik.marketdata.funder import FUNDER
from tik.marketdata.prices import TICKER_RE
from tik.marketdata.report_tickers import default_ticker
from tik.marketdata.tase import is_tase_number
from tik.notes import Note


@dataclass(frozen=True)
class FundFeeQuestion:
    security_id: int
    name: str
    tase_number: str | None
    kind: SecurityKind
    note: Note


def listed_on_tase(security: Security, ticker: str | None) -> bool:
    """Whether the security's number is TASE's: a shekel security whose number the catalogs
    know (the ticker catalog or its TASE lists, or the fund catalog), or one priced by a Tel Aviv
    ticker. A foreign security held through an Israeli bank carries the bank's own number, which
    TASE doesn't know (old#573) but which may equal a TASE one: in a foreign currency it takes both,
    a number the catalogs know and a Tel Aviv ticker, the number's own where the ticker catalog has
    one (#44)."""
    number = (security.tase_number or "").strip().lstrip("0")
    if not number.isdigit():
        return False
    tel_aviv = ticker is not None and ticker.endswith(".TA")
    known = (
        number in catalog.catalog()
        or catalog.listing_kind(number) is not None
        or fund_catalog.lookup(number) is not None
    )
    if is_tase_number(number, security.currency):
        return known or tel_aviv
    return known and tel_aviv and catalog.catalog().get(number, ticker) == ticker


def yahoo_ticker(security: Security, ticker: str | None) -> str | None:
    """`ticker` (the security's `default_ticker`: its own, a report's or one the refresh found and
    checked, old#547) when the security isn't one TASE lists (`listed_on_tase`), else None: so too
    for Funder's mark or no ticker at all."""
    if ticker in (None, FUNDER) or not TICKER_RE.match(ticker) or listed_on_tase(security, ticker):
        return None
    return ticker


def fee_note(security_id: int, name: str) -> Note:
    return Note("fund_no_fee", f"No fee figure for {name}", security_id=security_id,
                security_name=name)  # fmt: skip


def held_security_ids(session: Session, portfolio_id: int, today: date) -> set[int]:
    """Securities with units in one of the portfolio's accounts on `today`."""
    accounts = session.scalars(select(Account).where(Account.portfolio_id == portfolio_id))
    held: set[int] = set()
    for account in accounts:
        try:
            data = AccountData.load(session, account)
            if data.start > today:
                continue
            quantities = data.position(today).quantities
        except AnalyticsError:  # an account whose data isn't complete says so elsewhere
            continue
        held |= {s for s, q in quantities.items() if q > ZERO}
    return held


def fee_questions(session: Session, portfolio_id: int, today: date) -> list[FundFeeQuestion]:
    facts = FundFacts(session, portfolio_id)
    out = []
    for security_id in held_security_ids(session, portfolio_id, today):
        security = session.get(Security, security_id)
        if security is None or security.kind not in FUND_KINDS:
            continue
        if facts.fee(security_id, today) is not None:
            continue
        note = fee_note(security.id, security.name)
        out.append(FundFeeQuestion(security.id, security.name, security.tase_number,
                                   security.kind, note))  # fmt: skip
    return sorted(out, key=lambda q: (q.name, q.security_id))


def _has_manual_fee(session: Session, security_id: int) -> bool:
    entry = session.get(FundMetadata, security_id)
    return (
        entry is not None
        and entry.is_manual
        and (entry.ter_pct is not None or entry.mgmt_fee_pct is not None)
    )


def ticker_note(security_id: int, name: str) -> Note:
    return Note("fund_no_ticker", f"What is {name}'s ticker?", security_id=security_id,
                security_name=name)  # fmt: skip


def asks_ticker(session: Session, security: Security) -> bool:
    """Whether it is a foreign-currency fund (or a security with that default kind) that has no
    ticker by any means, and nobody said that it has none."""
    return not (
        security.no_ticker
        or security.kind not in FUND_KINDS
        or security.price_unit is PriceUnit.CRYPTO
        or security.currency in (None, "ILS")
        or default_ticker(session, security) is not None
    )


def ticker_questions(session: Session, portfolio_id: int, today: date) -> list[FundFeeQuestion]:
    """Foreign-currency funds the portfolio holds or once held that have no ticker by any means
    (its own, the catalog's, a report's, or one the refresh found and checked): without one there
    is no Yahoo fee and prices between reports are estimated. Asked instead of the fee question
    (old#547). Held or once held is read from this portfolio's own accounts only.

    Settled (old#565) by the user's answer that it has no Yahoo ticker (`no_ticker`), and, for one
    no longer held, by a fee entered by hand: the fee was all a ticker would still give it (its
    past prices come from the reports either way, and a held one keeps asking for its prices).
    Otsar's foreign securities default to kind ETF, so a share can be asked too: the wording says
    "security", not "fund". A bond that the refresh couldn't tell (#38) is asked here as well, and
    the answer that it is one (`kind_questions.answer_kind`) ends the question."""
    account_ids = select(Account.id).where(Account.portfolio_id == portfolio_id)
    ids = set(session.scalars(
        select(Transaction.security_id).where(
            Transaction.account_id.in_(account_ids), Transaction.security_id.is_not(None)
        )
    ))  # fmt: skip
    ids |= set(session.scalars(
        select(HoldingsSnapshot.security_id).where(HoldingsSnapshot.account_id.in_(account_ids))
    ))  # fmt: skip
    held: set[int] | None = None
    out = []
    for security_id in ids:
        security = session.get(Security, security_id)
        if security is None or not asks_ticker(session, security):
            continue
        if _has_manual_fee(session, security.id):
            if held is None:
                held = held_security_ids(session, portfolio_id, today)
            if security_id not in held:
                continue
        note = ticker_note(security.id, security.name)
        out.append(FundFeeQuestion(security.id, security.name, security.tase_number,
                                   security.kind, note))  # fmt: skip
    return sorted(out, key=lambda q: (q.name, q.security_id))
