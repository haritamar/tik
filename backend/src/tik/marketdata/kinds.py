"""A TASE security's kind, from the TASE catalogs and from how it is priced.

A security with a TASE number that no report or user classified gets ETF by default. This turns
that default into the kind the catalogs (or Funder) say: the fund catalog's, else BOND or STOCK
for a number the ticker catalog downloaded from TASE's bond or shares lists, else MUTUAL_FUND when
it is priced from Funder's fund page or from a Maya price file (both only have mutual funds). Never
decided by the security's name, and never money market without the fund catalog or the user's
answer. STOCK, BOND and MONEY_MARKET are never undone without a catalog saying otherwise: a share
that drops out of the ticker catalog keeps STOCK (it doesn't fall back to ETF or MUTUAL_FUND), while
a STOCK that the fund catalog lists, or that the ticker catalog lists as an ETF, takes that kind.

A number in no catalog that no source prices is asked about on Data ("What is NAME?",
`tik.reconcile.kind_questions`); until it is answered it keeps the default.

BOND is one bond held directly: government, corporate or a T-bill (Makam), never a bond fund, which
is a fund. It counts whole as bonds in the allocation, has no management fee, is priced by its
catalog ticker, Funder's bond page (which says nothing of a fund: `from_bond_page`) or its reports,
and gets no Maya file. Four things set it: TASE's
bond lists (this rule), a lookup of a foreign security (`found_bond`, `foreign_bonds.py`, #38; this
rule too, with the source CATALOG), a report that lists it under a bond header (Otsar's holdings
export, old#564, also over a default kind stored before, old#586, `ingest/matching.py`), and the
user's answer.

`Security.kind_source` tells them apart. MANUAL (the user's answer) is never changed by this rule.
A BOND that a report states, or from before that column, isn't either; one from the catalog
(CATALOG) is, when its number turns out to be a broker's own for a foreign security, or another
list has it. NULL on any other kind is the default or this rule's. A stock that IBKR reported by
ISIN and a TASE report later gives a number to has NULL too: the fund catalog may then change it to
a fund kind; any other stock stays.
"""

from __future__ import annotations

from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import FetchStatus, KindSource, PriceSource, SecurityKind
from tik.db.models import MarketdataFetch, Price, Security
from tik.marketdata import catalog, fund_catalog
from tik.marketdata.funder import FUNDER, bond_key, fund_key
from tik.marketdata.tase import tase_number

# The kinds a TASE number gets without a report or an answer; besides a bond from the catalog, only
# these are ever changed.
DERIVED_KINDS = (
    SecurityKind.ETF,
    SecurityKind.MUTUAL_FUND,
    SecurityKind.MONEY_MARKET,
    SecurityKind.STOCK,
)
# They price only mutual funds, but for Funder's bond pages (`from_bond_page`).
FUND_SOURCES = (PriceSource.FUNDER, PriceSource.MAYA_FILE)
MONEY_MARKET_CLASS = "Money Market Fund"  # exact, as TASE writes the classification


def kind_from_catalog(tase_number: str | None) -> SecurityKind | None:
    """The kind the fund catalog gives a security number, or None when it isn't listed."""
    entry = fund_catalog.lookup(tase_number) if tase_number else None
    if entry is None:
        return None
    if entry.kind == fund_catalog.MUTUAL_FUND:
        if entry.class_major == MONEY_MARKET_CLASS:
            return SecurityKind.MONEY_MARKET
        return SecurityKind.MUTUAL_FUND
    return SecurityKind.ETF  # etf, foreign_etf


def from_bond_page(session: Session, security: Security) -> bool:
    """Whether its stored Funder prices came from a bond's page and never from a fund's, by the
    fetch log. That page is asked for only what is already known as a bond, so once the
    security isn't one any more (an answer taken back) they are no evidence of what it is."""
    number = tase_number(security)
    if number is None:
        return False
    read = set(session.scalars(select(MarketdataFetch.key).distinct().where(
        MarketdataFetch.source == PriceSource.FUNDER.value,
        MarketdataFetch.key.in_((bond_key(number), fund_key(number))),
        MarketdataFetch.status == FetchStatus.OK)))  # fmt: skip
    return read == {bond_key(number)}


def priced_as_a_fund(session: Session, security: Security) -> bool:
    """Evidence that it is priced as a mutual fund: its own stored ticker is FUNDER (set by the user
    or a report), or it has stored prices from Funder's fund page or from a Maya file. Not
    `ticker_for`'s fallback, which gives Funder to any ILS TASE number outside the
    ticker catalog (a delisted share; a bond not yet known as one)."""
    if security.ticker == FUNDER:
        return True
    stored = select(Price.source).where(
        Price.security_id == security.id, Price.source.in_(FUND_SOURCES)
    )
    sources = set(session.scalars(stored.distinct()))
    if sources == {PriceSource.FUNDER}:
        return not from_bond_page(session, security)
    return bool(sources)


def derived_kind(session: Session, security: Security) -> SecurityKind:
    """The kind a security should have; its current kind when nothing says otherwise."""
    if security.kind_source is KindSource.MANUAL:
        return security.kind
    listed_bond = security.kind is SecurityKind.BOND and security.kind_source is KindSource.CATALOG
    if security.kind not in DERIVED_KINDS and not listed_bond:
        return security.kind
    number = tase_number(security)  # a broker's own number for a foreign security: not looked up
    if number is None:
        if security.found_bond and security.kind is not SecurityKind.STOCK:
            return SecurityKind.BOND
        if security.tase_number and (
            listed_bond or security.kind in (SecurityKind.MUTUAL_FUND, SecurityKind.MONEY_MARKET)
        ):
            # Only this rule sets these on a numbered security, so on a broker's own number they
            # came from a TASE security that shares it (old#567): back to a new one's default.
            # STOCK stays: IBKR sets it, and an Otsar report may later give the stock a number.
            return SecurityKind.ETF
        return security.kind
    from_catalog = kind_from_catalog(number)
    if from_catalog is not None:
        return from_catalog
    if security.kind is SecurityKind.MONEY_MARKET:
        return security.kind  # only the fund catalog decides it, so only it undoes it
    listing = catalog.listing_kind(number)
    if listing == catalog.BOND:
        return SecurityKind.BOND
    if listing == catalog.SHARE:
        return SecurityKind.STOCK  # the fund catalog (above) wins when it lists the number
    if security.kind is SecurityKind.STOCK or listed_bond:
        if listing in (catalog.ETF, catalog.FOREIGN_ETF):
            return SecurityKind.ETF  # the ticker catalog moved it to a fund list: undone
        return security.kind  # never decided without a catalog, so never undone without one
    # Only this rule sets MUTUAL_FUND on a TASE number, so it can also take it back.
    if priced_as_a_fund(session, security):
        return SecurityKind.MUTUAL_FUND
    return SecurityKind.ETF


def reclassify(session: Session, security: Security) -> tuple[SecurityKind, SecurityKind] | None:
    """Apply the rule to one security; (from, to) when it changed. Doesn't commit."""
    new = derived_kind(session, security)
    if new is security.kind:
        return None
    old, security.kind = security.kind, new
    security.kind_source = KindSource.CATALOG if new is SecurityKind.BOND else None
    return old, new


def reclassify_all(session: Session) -> Counter[tuple[SecurityKind, SecurityKind]]:
    """Apply the rule to every security; the number of changes by (from, to)."""
    counts: Counter[tuple[SecurityKind, SecurityKind]] = Counter()
    for security in session.scalars(select(Security).order_by(Security.id)):
        change = reclassify(session, security)
        if change:
            counts[change] += 1
    return counts
