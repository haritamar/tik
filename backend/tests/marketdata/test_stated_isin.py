"""One fund in two currencies is two securities and only one has the ISIN (#244): the other's is
read from the import records, for its region, its class and its ticker. A portfolio's figures read
its own records only. Reports are built in the test (invented values) and really imported."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.analytics.classification import Classifier, Resolved
from tik.analytics.flows import load_scope
from tik.analytics.fund_metadata import FundFacts
from tik.analytics.market import Market
from tik.analytics.report import allocation_lines
from tik.api.main import create_app
from tik.db.enums import AssetClass, FxSource, PriceUnit, Region, SecurityKind
from tik.db.models import FxRate, ImportSecurity, Portfolio, Security, SecurityClassification
from tik.importers.base import SecurityRef
from tik.marketdata import fund_catalog
from tik.marketdata.found_tickers import find_tickers
from tik.marketdata.fund_catalog import FundEntry
from tik.marketdata.refresh import Quotes, RefreshReport
from tik.marketdata.stated_isin import holders_of, isin_of

from ..test_claims import DAY, Desk, desk

__all__ = ["desk"]  # the fixture

ISIN, OTHER = "IE00AAAAAAA1", "IE00BBBBBBB2"
USD = SecurityRef(key=ISIN, isin=ISIN, symbol="FND", currency="USD", currency_stated=True,
                  price_unit=PriceUnit.MAJOR, name="Fund", kind=SecurityKind.ETF)  # fmt: skip
EUR = replace(USD, currency="EUR", symbol="FNDE")
BARE = replace(EUR, key="FNDE", isin=None)
EM = "Foreign Shares-FX Geographical Stocks-Global - emerging markets"


@pytest.fixture(autouse=True)
def listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The invented catalog: one foreign ETF, by its ISIN."""
    entry = FundEntry(number="7001", kind="foreign_etf", classification=EM, isin=ISIN)
    monkeypatch.setattr(
        fund_catalog, "foreign_etf_by_isin", lambda isin: entry if isin == ISIN else None
    )


def listings(desk: Desk) -> tuple[Security, Security]:
    """The security with the ISIN, and the one in the other currency without it."""
    [usd, eur] = desk.session.scalars(select(Security).order_by(Security.currency.desc()))
    assert (usd.currency, usd.isin, eur.currency, eur.isin) == ("USD", ISIN, "EUR", None)
    return usd, eur


def classed(desk: Desk, portfolio: Portfolio, security: Security) -> Resolved:
    facts = FundFacts(desk.session, portfolio.id)
    return Classifier(desk.session, facts).derived(security.id, DAY)


def search(desk: Desk, security: Security) -> list[str]:
    """Runs the ticker search for the security; what was asked of Yahoo."""
    asked: list[str] = []

    def find(query: str) -> list[str]:
        asked.append(query)
        return ["FNDE.DE", "FND.L"]

    def history(symbol: str, start: date, end: date) -> Quotes:
        return Quotes({DAY: D(100)}, "EUR" if symbol == "FNDE.DE" else "USD")

    find_tickers(desk.session, [security], DAY, RefreshReport(), history, find)
    return asked


def test_both_listings_of_a_fund_have_one_class_and_region(desk: Desk) -> None:
    desk.load(desk.first, USD, EUR)
    usd, eur = listings(desk)
    one, two = classed(desk, desk.first, usd), classed(desk, desk.first, eur)
    assert one == two
    assert (two.asset_class, two.region) == (AssetClass.STOCKS, Region.EMERGING)


@pytest.mark.parametrize("kind", [SecurityKind.STOCK, SecurityKind.BOND])
def test_both_listings_of_a_share_or_bond_have_one_region(desk: Desk, kind: SecurityKind) -> None:
    desk.load(desk.first, replace(USD, kind=kind), replace(EUR, kind=kind))
    for security in listings(desk):
        assert classed(desk, desk.first, security).region is Region.EUROPE


def test_the_one_without_the_isin_finds_its_ticker_by_it(desk: Desk) -> None:
    desk.load(desk.first, USD, EUR)
    _, eur = listings(desk)
    assert search(desk, eur) == [ISIN]
    assert eur.found_ticker == "FNDE.DE"  # the listing in its own currency
    assert eur.isin is None  # read, never stored


def test_two_isins_give_none(desk: Desk) -> None:
    desk.load(desk.first, USD, EUR)
    _, eur = listings(desk)
    record = desk.session.scalars(
        select(ImportSecurity).where(ImportSecurity.security_id == eur.id)
    ).one()
    again = ImportSecurity(import_id=record.import_id, security_id=eur.id, key=OTHER, isin=OTHER,
                           price_unit=PriceUnit.MAJOR)  # fmt: skip
    desk.session.add(again)
    desk.session.commit()
    assert isin_of(desk.session, eur, {desk.first.id}) is None
    assert classed(desk, desk.first, eur).region is Region.UNCLASSIFIED
    assert search(desk, eur) == []
    again.isin = "n/a"  # not an ISIN: it states none
    desk.session.commit()
    assert isin_of(desk.session, eur, {desk.first.id}) == ISIN


def test_another_portfolio_learns_nothing(desk: Desk) -> None:
    """It holds the same security by its symbol alone: no class, and no ticker for either."""
    desk.load(desk.first, USD, EUR)
    desk.load(desk.second, BARE, account="88")
    _, eur = listings(desk)
    assert holders_of(desk.session, eur) == {desk.first.id, desk.second.id}
    assert classed(desk, desk.first, eur).region is Region.EMERGING
    theirs = classed(desk, desk.second, eur)
    assert (theirs.asset_class, theirs.region) == (AssetClass.UNCLASSIFIED, Region.UNCLASSIFIED)
    assert FundFacts(desk.session, desk.second.id).equity(eur.id, DAY) is None
    assert FundFacts(desk.session).equity(eur.id, DAY) is None  # the refresh job's
    assert search(desk, eur) == []
    assert eur.found_ticker is None


def test_a_ticker_is_found_once_every_holder_states_the_isin(desk: Desk) -> None:
    desk.load(desk.first, USD, EUR)
    desk.load(desk.second, BARE, account="88")
    _, eur = listings(desk)
    assert search(desk, eur) == []
    desk.load(desk.second, EUR, account="88", day=date(2025, 7, 31))
    assert holders_of(desk.session, eur) == {desk.first.id, desk.second.id}
    assert search(desk, eur) == [ISIN]  # within the week: the key has the ISIN


def test_an_invented_portfolio_is_no_holder(desk: Desk) -> None:
    desk.load(desk.first, USD, EUR)
    desk.load(desk.second, BARE, account="88")
    desk.second.is_demo = True
    desk.session.commit()
    _, eur = listings(desk)
    assert holders_of(desk.session, eur) == {desk.first.id}


def test_an_isin_an_admin_refused_is_not_used(desk: Desk) -> None:
    numbered = replace(BARE, key="61234567")
    desk.load(desk.first, numbered)
    desk.load(desk.second, replace(numbered, isin=ISIN), account="88")
    [eur] = desk.session.scalars(select(Security))
    assert eur.isin is None
    assert isin_of(desk.session, eur, {desk.second.id}) == ISIN  # still asked about
    desk.answer(accept=False)
    assert isin_of(desk.session, eur, {desk.second.id}) is None


def test_its_own_isin_or_none_anywhere_is_as_before(desk: Desk) -> None:
    desk.load(desk.first, USD, replace(BARE, symbol="XYZ", key="XYZ"))
    usd, bare = listings(desk)
    assert isin_of(desk.session, usd, ()) == ISIN
    assert isin_of(desk.session, bare, {desk.first.id}) is None
    assert classed(desk, desk.first, bare).region is Region.UNCLASSIFIED
    assert search(desk, bare) == []


def test_the_users_tag_wins(desk: Desk) -> None:
    desk.load(desk.first, USD, EUR)
    _, eur = listings(desk)
    desk.session.add(SecurityClassification(
        security_id=eur.id, asset_class=AssetClass.BONDS, region=Region.ISRAEL,
        updated_at=datetime.now(UTC)))  # fmt: skip
    desk.session.commit()
    got = Classifier(desk.session, FundFacts(desk.session, desk.first.id)).effective(eur.id, DAY)
    assert (got.asset_class, got.region) == (AssetClass.BONDS, Region.ISRAEL)


def test_every_page_reads_the_records_of_the_portfolio_it_shows(desk: Desk) -> None:
    """Allocation, the drawer and the CLI's report, for the portfolio whose reports state the ISIN
    and for one that holds the same security and whose reports don't."""
    desk.session.add(FxRate(currency="EUR", date=DAY, source=FxSource.BOI, rate_to_ils=D(4)))
    for trades in (True, False):
        desk.load(desk.first, USD, EUR, trades=trades)
        desk.load(desk.second, BARE, account="88", trades=trades)
    _, eur = listings(desk)
    seen = []
    with TestClient(create_app()) as client:
        for portfolio in (desk.first, desk.second):

            def get(path: str, portfolio: Portfolio = portfolio) -> dict[str, Any]:
                got = client.get(f"/api/{path}", headers={"X-Tik-Portfolio": str(portfolio.id)})
                assert got.status_code == 200, got.text
                body: dict[str, Any] = got.json()
                return body

            allocation = get(f"analytics/allocation?day={DAY}")
            drawer = get(f"securities/{eur.id}/classification")["derived"]
            equity = get(f"securities/{eur.id}/fund")["equity"]
            lines = allocation_lines(desk.session, load_scope(desk.session, portfolio),
                                     Market(desk.session, portfolio.id), DAY, "ILS")  # fmt: skip
            seen.append((
                {r["key"] for r in allocation["by_region"]},
                {c["key"] for c in allocation["by_class"]},
                (drawer["asset_class"], drawer["region"]),
                equity and equity["basis"],
                {c for c in ("stocks", "unclassified") if any(f"  {c}: " in x for x in lines)},
                "unknown" in lines[1],
            ))  # fmt: skip
    assert seen == [
        ({"emerging"}, {"stocks"}, ("stocks", "emerging"), "classification", {"stocks"}, False),
        ({"unclassified"}, {"unclassified"}, ("unclassified", "unclassified"), None,
         {"unclassified"}, True),
    ]  # fmt: skip
