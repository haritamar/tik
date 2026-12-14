"""Security kinds from the TASE fund catalog and Funder pricing."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings
from tik.db.enums import KindSource, PriceSource, PriceUnit, SecurityKind
from tik.db.migrate import migrate
from tik.db.models import Portfolio, Price, Security
from tik.importers.base import SecurityRef
from tik.ingest.staging import ImportService
from tik.marketdata import catalog, fund_catalog
from tik.marketdata.edit import set_ticker
from tik.marketdata.kinds import (
    MONEY_MARKET_CLASS,
    derived_kind,
    kind_from_catalog,
    reclassify,
    reclassify_all,
)
from tik.marketdata.prices import ticker_for

# Public fund numbers in the committed catalog.
MONEY_MARKET_NUMBER = "1220227"
MUTUAL_NUMBER = "5100110"
ETF_NUMBER = "1142538"
FOREIGN_ETF_NUMBER = "1158989"
BOND_NUMBERS = ("1157023", "1181239", "8270118")  # government (one with a foreign ISIN), a T-bill
SHARE_NUMBER = "103010"  # on the ticker catalog's shares list, not in the fund catalog
NOT_LISTED = "9999991"  # a mutual fund's number, absent from the catalog (so Funder-priced)

K = SecurityKind


def sec(session: Session, number: str | None, kind: SecurityKind = K.ETF, **kw: object) -> Security:
    s = Security(tase_number=number, name="X", currency="ILS", price_unit=PriceUnit.AGOROT,
                 kind=kind, **kw)  # fmt: skip
    session.add(s)
    session.flush()
    return s


def test_the_catalog_has_money_market_funds() -> None:
    """The rule keys on TASE's exact class; fails if TASE renames it."""
    body = fund_catalog._body()["funds"]
    assert any(v.get("class_major") == MONEY_MARKET_CLASS for v in body.values())


def test_kind_from_the_catalog() -> None:
    assert kind_from_catalog(MONEY_MARKET_NUMBER) is K.MONEY_MARKET
    assert kind_from_catalog(MUTUAL_NUMBER) is K.MUTUAL_FUND
    assert kind_from_catalog(ETF_NUMBER) is K.ETF
    assert kind_from_catalog(FOREIGN_ETF_NUMBER) is K.ETF
    assert kind_from_catalog(NOT_LISTED) is None
    assert kind_from_catalog(None) is None


def test_the_rule(session: Session) -> None:
    assert derived_kind(session, sec(session, MONEY_MARKET_NUMBER)) is K.MONEY_MARKET
    assert derived_kind(session, sec(session, MUTUAL_NUMBER)) is K.MUTUAL_FUND
    assert derived_kind(session, sec(session, ETF_NUMBER)) is K.ETF
    # The catalog corrects a derived kind either way.
    assert derived_kind(session, sec(session, FOREIGN_ETF_NUMBER, K.MUTUAL_FUND)) is K.ETF
    # Not in the catalog: kept, unless priced from Funder (then ETF becomes a mutual fund).
    assert derived_kind(session, sec(session, str(9999000 + 1), K.ETF, ticker="IS-X.TA")) is K.ETF
    funder = sec(session, str(9999000 + 2), K.ETF, ticker="FUNDER")
    assert derived_kind(session, funder) is K.MUTUAL_FUND
    # Never money market without the catalog, and a kept kind stays.
    assert derived_kind(
        session, sec(session, str(9999000 + 3), K.MONEY_MARKET, ticker="FUNDER")
    ) is (K.MONEY_MARKET)
    assert derived_kind(session, sec(session, str(9999000 + 4), K.MUTUAL_FUND)) is K.ETF


def test_a_listed_bond_is_a_bond(session: Session) -> None:
    for number in BOND_NUMBERS:
        bond = sec(session, number)
        assert reclassify(session, bond) == (K.ETF, K.BOND)
        assert bond.kind_source is KindSource.CATALOG
        assert reclassify(session, bond) is None  # stays, the next time too


def test_a_listed_bond_moved_to_another_list_follows_it(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    bond = sec(session, BOND_NUMBERS[0])
    reclassify(session, bond)
    for listing, kind in (("etf", K.ETF), ("share", K.STOCK), (None, K.BOND)):
        monkeypatch.setattr(catalog, "listing_kind", lambda n, listing=listing: listing)
        assert derived_kind(session, bond) is kind


def test_an_answer_is_never_changed_by_the_rule(session: Session) -> None:
    for number in (MUTUAL_NUMBER, SHARE_NUMBER, BOND_NUMBERS[0], NOT_LISTED):
        said = sec(session, number, K.ETF, kind_source=KindSource.MANUAL)
        assert reclassify(session, said) is None
        assert said.kind_source is KindSource.MANUAL


def test_a_bond_is_never_changed_by_the_rule(session: Session) -> None:
    """Only the kinds a TASE number gets by default are derived: a bond stays a bond, whatever a
    catalog or Funder says, and gets no Funder ticker."""
    for number, kw in ((MUTUAL_NUMBER, {}), (SHARE_NUMBER, {}),
                       (str(9999000 + 5), {"ticker": "FUNDER"})):  # fmt: skip
        bond = sec(session, number, K.BOND, **kw)
        assert derived_kind(session, bond) is K.BOND
        assert reclassify(session, bond) is None
    assert ticker_for(sec(session, NOT_LISTED, K.BOND)) is None


def test_no_ticker_and_no_funder_prices_keeps_etf(session: Session) -> None:
    s = sec(session, "9999900")  # not in either catalog; ticker_for would say Funder
    assert ticker_for(s) == "FUNDER"
    assert derived_kind(session, s) is K.ETF


def test_stored_funder_prices_count(session: Session) -> None:
    s = sec(session, str(9999000 + 5), K.ETF, ticker="IS-X.TA")
    session.add(Price(security_id=s.id, date=date(2025, 1, 1), source=PriceSource.FUNDER,
                      close=D("100"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    session.flush()
    assert derived_kind(session, s) is K.MUTUAL_FUND


def test_other_securities_are_untouched(session: Session) -> None:
    numbers = (MONEY_MARKET_NUMBER, MUTUAL_NUMBER)
    for number, kind in zip(numbers, (K.CRYPTO, K.CASH), strict=True):
        assert derived_kind(session, sec(session, number, kind)) is kind
    assert derived_kind(session, sec(session, None, K.ETF, symbol="VTI")) is K.ETF
    # No TASE number: a stock stays a stock, whatever the symbol.
    assert derived_kind(session, sec(session, None, K.STOCK, symbol="VTI")) is K.STOCK


def test_a_share_is_a_stock(session: Session) -> None:
    assert catalog.listing_kind(SHARE_NUMBER) == "share"
    assert fund_catalog.lookup(SHARE_NUMBER) is None
    assert kind_from_catalog(SHARE_NUMBER) is None  # the fund catalog says nothing
    assert derived_kind(session, sec(session, SHARE_NUMBER)) is K.STOCK
    # Over Funder evidence too: the share list is the stronger evidence.
    other = catalog.catalog()
    second = next(
        n for n in other if catalog.listing_kind(n) == "share" and n not in (SHARE_NUMBER,)
        and fund_catalog.lookup(n) is None
    )  # fmt: skip
    funder = sec(session, second, K.MUTUAL_FUND, ticker="FUNDER")
    assert derived_kind(session, funder) is K.STOCK
    # The fund catalog still wins when it lists the number.
    assert derived_kind(session, sec(session, ETF_NUMBER, K.STOCK)) is K.ETF
    assert derived_kind(session, sec(session, MUTUAL_NUMBER, K.STOCK)) is K.MUTUAL_FUND


def test_a_stock_in_no_catalog_stays_a_stock(session: Session) -> None:
    plain = sec(session, NOT_LISTED, K.STOCK)
    assert derived_kind(session, plain) is K.STOCK
    funder = sec(session, str(9999000 + 8), K.STOCK, ticker="FUNDER")
    session.add(Price(security_id=funder.id, date=date(2025, 1, 1), source=PriceSource.FUNDER,
                      close=D("100"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    session.flush()
    assert derived_kind(session, funder) is K.STOCK
    assert reclassify(session, funder) is None


def test_a_share_leaving_the_ticker_catalog_keeps_stock(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = sec(session, SHARE_NUMBER)
    assert reclassify(session, s) == (K.ETF, K.STOCK)
    monkeypatch.setattr(catalog, "_lists", lambda: {})
    assert derived_kind(session, s) is K.STOCK


def test_a_stock_the_ticker_catalog_lists_as_an_etf_goes_back(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = sec(session, SHARE_NUMBER)
    assert reclassify(session, s) == (K.ETF, K.STOCK)
    for listing in ("etf", "foreign_etf"):  # a rebuild corrects the 28/11 backfill
        monkeypatch.setattr(catalog, "_lists", lambda listing=listing: {SHARE_NUMBER: listing})
        assert derived_kind(session, s) is K.ETF
    assert reclassify(session, s) == (K.STOCK, K.ETF)


def test_a_share_after_a_ticker_change_stays_a_stock(session: Session) -> None:
    s = sec(session, SHARE_NUMBER, K.STOCK, ticker="TTAM.TA")
    set_ticker(session, s, "OTHER.TA")
    assert s.kind is K.STOCK
    plain = sec(session, "106013", K.ETF)  # another share on the list
    set_ticker(session, plain, "CNGL.TA")
    assert plain.kind is K.STOCK


def test_reclassify_is_idempotent(session: Session) -> None:
    mm = sec(session, MONEY_MARKET_NUMBER)
    mf = sec(session, MUTUAL_NUMBER)
    sec(session, ETF_NUMBER)
    sec(session, "1234500", K.STOCK)
    share = sec(session, SHARE_NUMBER)
    counts = reclassify_all(session)
    assert dict(counts) == {
        (K.ETF, K.MONEY_MARKET): 1,
        (K.ETF, K.MUTUAL_FUND): 1,
        (K.ETF, K.STOCK): 1,
    }
    assert share.kind is K.STOCK
    assert (mm.kind, mf.kind) == (K.MONEY_MARKET, K.MUTUAL_FUND)
    assert not reclassify_all(session)
    assert reclassify(session, mm) is None


def test_migrate_reports_and_cli_prints(
    settings: Settings, session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    portfolio = Portfolio(name="P")
    session.add(portfolio)
    sec(session, MONEY_MARKET_NUMBER)
    sec(session, MUTUAL_NUMBER)
    sec(session, "1234567", K.ETF, ticker="IS-X.TA")
    sec(session, SHARE_NUMBER)
    session.commit()
    assert main(["migrate"]) == 0
    out = capsys.readouterr().out
    assert "security kinds: 1 etf → money_market, 1 etf → mutual_fund, 1 etf → stock" in out
    assert main(["migrate"]) == 0
    assert "security kinds" not in capsys.readouterr().out
    assert not migrate(settings).kinds


def test_a_new_security_gets_the_catalog_kind(session: Session, settings: Settings) -> None:
    portfolio = Portfolio(name="P")
    session.add(portfolio)
    session.flush()
    svc = ImportService(session, settings, portfolio.id, today=date(2025, 6, 1))

    def stage(key: str) -> Security:
        ref = SecurityRef(key=key, currency="ILS", price_unit=PriceUnit.AGOROT)
        sid = svc._security_id(ref)
        found = session.get(Security, sid)
        assert found is not None
        return found

    assert stage(MONEY_MARKET_NUMBER).kind is K.MONEY_MARKET
    assert stage(MUTUAL_NUMBER).kind is K.MUTUAL_FUND
    # Not listed, no ticker and no Funder prices: ticker_for's Funder fallback is no evidence.
    assert stage(NOT_LISTED).kind is K.ETF
    assert stage(SHARE_NUMBER).kind is K.STOCK
    explicit = SecurityRef(key="1111111", currency="ILS", price_unit=PriceUnit.AGOROT,
                           kind=K.STOCK)  # fmt: skip
    found = session.get(Security, svc._security_id(explicit))
    assert found is not None and found.kind is K.STOCK


def test_setting_a_funder_ticker_makes_a_fund(session: Session) -> None:
    s = sec(session, str(9999000 + 6), K.ETF, ticker="IS-X.TA")
    set_ticker(session, s, "FUNDER")
    assert s.kind is K.MUTUAL_FUND
    set_ticker(session, s, "IS-X.TA")  # and back: only this rule sets a fund kind
    assert s.kind is K.ETF
    plain = sec(session, str(9999000 + 7), K.ETF)
    set_ticker(session, plain, "IS-X.TA")
    assert plain.kind is K.ETF


def test_a_security_that_first_gets_its_number_is_classified(
    session: Session, settings: Settings
) -> None:
    portfolio = Portfolio(name="P")
    session.add(portfolio)
    session.flush()
    svc = ImportService(session, settings, portfolio.id, today=date(2025, 6, 1))
    isin = "IL0011425381"
    held = Security(isin=isin, name="Abroad", currency="ILS", price_unit=PriceUnit.AGOROT,
                    kind=K.ETF)  # fmt: skip
    session.add(held)
    session.flush()
    ref = SecurityRef(key=MONEY_MARKET_NUMBER, currency="ILS", price_unit=PriceUnit.AGOROT,
                      isin=isin)  # fmt: skip
    assert svc._security_id(ref) == held.id
    assert held.tase_number == MONEY_MARKET_NUMBER and held.kind is K.MONEY_MARKET


def test_a_stock_that_first_gets_a_share_number_stays_a_stock(
    session: Session, settings: Settings
) -> None:
    portfolio = Portfolio(name="P")
    session.add(portfolio)
    session.flush()
    svc = ImportService(session, settings, portfolio.id, today=date(2025, 6, 1))
    isin = "IL0000000016"
    held = Security(isin=isin, name="Abroad", currency="ILS", price_unit=PriceUnit.AGOROT,
                    kind=K.STOCK)  # fmt: skip
    session.add(held)
    session.flush()
    ref = SecurityRef(key=SHARE_NUMBER, currency="ILS", price_unit=PriceUnit.AGOROT, isin=isin)
    assert svc._security_id(ref) == held.id
    assert held.tase_number == SHARE_NUMBER and held.kind is K.STOCK
