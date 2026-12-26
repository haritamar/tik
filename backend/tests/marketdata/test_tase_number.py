"""A foreign-currency security's number is its broker's own (Otsar's, old#547), not TASE's, even
when it equals a number in the TASE catalogs (old#567): no catalog kind, fee listing or class."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.fund_metadata import FundFacts
from tik.db.enums import CurrencySource, PriceSource, PriceUnit, SecurityKind
from tik.db.models import FundExposure, Price, Security
from tik.ingest.matching import _default_kind
from tik.marketdata import fee_listings, fund_catalog
from tik.marketdata.edit import set_ticker
from tik.marketdata.kinds import derived_kind, reclassify
from tik.marketdata.prices import PriceError, ticker_for
from tik.marketdata.refresh import RefreshReport, funder_number, refresh
from tik.marketdata.tase import is_tase_number, tase_number
from tik.marketdata.yahoo_ter import fee_ticker, foreign_etf_ticker

# Public numbers in the committed catalogs.
MUTUAL_NUMBER = "5100110"  # a mutual fund in the fund catalog
FOREIGN_ETF_NUMBER = "1158989"  # a Tel Aviv foreign ETF, with a fee listing abroad

K = SecurityKind


def sec(session: Session, number: str | None, currency: str | None, kind: SecurityKind = K.ETF,
        **kw: object) -> Security:  # fmt: skip
    unit = PriceUnit.AGOROT if currency == "ILS" else PriceUnit.MAJOR
    s = Security(tase_number=number, name="X", currency=currency, price_unit=unit, kind=kind, **kw)
    session.add(s)
    session.flush()
    return s


def test_the_catalogs_have_the_numbers() -> None:
    assert fund_catalog.lookup(MUTUAL_NUMBER) is not None
    assert fund_catalog.lookup(FOREIGN_ETF_NUMBER) is not None
    listing = fee_listings.listing_for(FOREIGN_ETF_NUMBER)
    assert listing is not None and listing.ticker is not None and listing.issuer is None


def test_only_a_shekel_or_unknown_currency_number_is_tases(session: Session) -> None:
    assert is_tase_number(MUTUAL_NUMBER, "ILS")
    assert is_tase_number(MUTUAL_NUMBER, None)  # currency not stated (Excellence foreign rows)
    assert not is_tase_number(MUTUAL_NUMBER, "USD")
    assert not is_tase_number("VOO", "ILS")
    assert not is_tase_number("", None)
    assert not is_tase_number(None, None)
    assert tase_number(sec(session, MUTUAL_NUMBER, "ILS")) == MUTUAL_NUMBER
    assert tase_number(sec(session, FOREIGN_ETF_NUMBER, "USD")) is None
    assert tase_number(sec(session, None, "ILS")) is None


def test_a_foreign_securitys_number_gives_no_catalog_kind(session: Session) -> None:
    # The fund catalog lists the number as a mutual fund: not this dollar ETF's kind.
    assert derived_kind(session, sec(session, MUTUAL_NUMBER, "USD")) is K.ETF
    # Nor the catalog's ETF kind: a STOCK stays one (a fund kind goes back to ETF, below).
    assert derived_kind(session, sec(session, FOREIGN_ETF_NUMBER, "EUR", K.STOCK)) is K.STOCK
    # Priced from Funder or not, a broker's own number is never made a mutual fund.
    assert derived_kind(session, sec(session, "9999001", "USD", ticker="FUNDER")) is K.ETF
    # The same numbers in shekels (or no currency) still go by the catalog.
    # (the catalog reads the number without leading zeros)
    assert derived_kind(session, sec(session, "0" + MUTUAL_NUMBER, None)) is K.MUTUAL_FUND
    shekel = Security(tase_number=MUTUAL_NUMBER, name="Y", currency="ILS",
                      price_unit=PriceUnit.AGOROT, kind=K.ETF)  # fmt: skip
    assert derived_kind(session, shekel) is K.MUTUAL_FUND


def test_tik_migrate_takes_back_a_fund_kind_a_shared_number_gave(session: Session) -> None:
    """Rows from before old#567: the rule set a TASE fund's kind on a foreign security sharing its
    number. Mutual fund and money market go back to a new one's default; STOCK stays (IBKR sets
    it, and an Otsar report can later give that stock a number)."""
    mutual = sec(session, MUTUAL_NUMBER, "USD", K.MUTUAL_FUND)
    money = sec(session, "1220227", "USD", K.MONEY_MARKET)
    stock = sec(session, "103010", "USD", K.STOCK)
    assert reclassify(session, mutual) == (K.MUTUAL_FUND, K.ETF)
    assert reclassify(session, money) == (K.MONEY_MARKET, K.ETF)
    assert reclassify(session, stock) is None
    # No number at all (IBKR's): nothing to undo.
    assert derived_kind(session, sec(session, None, "USD", K.MUTUAL_FUND)) is K.MUTUAL_FUND


def test_funder_is_never_asked_for_a_brokers_own_number(session: Session) -> None:
    dollar = sec(session, "5100003", "USD", ticker="FUNDER")
    assert funder_number(session, dollar) is None
    other = sec(session, "5100004", "USD")
    with pytest.raises(PriceError, match="TASE security number"):
        set_ticker(session, other, "FUNDER")
    shekel = sec(session, "5100005", "ILS")
    set_ticker(session, shekel, "FUNDER")
    assert funder_number(session, shekel) == "5100005"


def test_a_new_foreign_security_gets_no_catalog_kind() -> None:
    assert _default_kind(MUTUAL_NUMBER, True, "USD") is K.ETF
    assert _default_kind(MUTUAL_NUMBER, True, "ILS") is K.MUTUAL_FUND
    assert _default_kind(MUTUAL_NUMBER, True, None) is K.MUTUAL_FUND
    assert _default_kind("BTC", False, None) is K.CRYPTO


def test_a_foreign_securitys_number_gives_no_fee_listing(session: Session) -> None:
    dollar = sec(session, FOREIGN_ETF_NUMBER, "USD", ticker="VUSD.L")
    # Not the Tel Aviv fund's listing abroad: its own price ticker, as any fund bought abroad.
    assert foreign_etf_ticker(session, dollar) == "VUSD.L"
    assert fee_ticker(session, dollar) == "VUSD.L"
    shekel = Security(tase_number=FOREIGN_ETF_NUMBER, name="Y", currency="ILS",
                      price_unit=PriceUnit.AGOROT, kind=K.ETF)  # fmt: skip
    listing = fee_listings.listing_for(FOREIGN_ETF_NUMBER)
    assert listing is not None
    assert fee_ticker(session, shekel) == listing.ticker
    # Not priced from TASE's ticker catalog or Funder either (old#547).
    assert ticker_for(sec(session, MUTUAL_NUMBER, "USD")) is None


def test_a_foreign_funds_number_gives_no_catalog_class(session: Session) -> None:
    dollar = sec(session, FOREIGN_ETF_NUMBER, "USD")
    shekel = sec(session, MUTUAL_NUMBER, "ILS", K.MUTUAL_FUND)
    facts = FundFacts(session)
    assert facts.class_entry(dollar.id) is None  # no ISIN either
    entry = facts.class_entry(shekel.id)
    assert entry is not None and entry.number == MUTUAL_NUMBER


def test_a_refresh_drops_another_funds_funder_rows(session: Session) -> None:
    """Rows from before old#567: Funder's page for a broker's own number is another fund's."""
    day = date(2025, 3, 6)
    stated, picked = CurrencySource.REPORT, CurrencySource.MANUAL
    dollar = sec(session, "5100003", "USD", K.MUTUAL_FUND, currency_source=stated)
    euro = sec(session, "5100004", "EUR", currency_source=picked)
    shekel = sec(session, "5100005", "ILS", currency_source=stated)
    unknown = sec(session, "5100006", None)  # its currency isn't known: read as TASE's
    # A dividend paid in dollars, say: it may be an Israeli fund, whose old rows can't come back.
    assumed = sec(session, "5100007", "USD")
    clean = sec(session, "5100008", "USD", currency_source=stated)
    for s in (dollar, euro, shekel, unknown, assumed):
        session.add(Price(security_id=s.id, date=day, source=PriceSource.FUNDER,
                          close=Decimal("101.25"), currency="ILS",
                          unit=PriceUnit.AGOROT))  # fmt: skip
        session.add(FundExposure(security_id=s.id, date=day, equity_exposure_pct=Decimal("40")))
    session.add(Price(security_id=euro.id, date=day, source=PriceSource.TASE_FILE,
                      close=Decimal("99.5"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    others = (PriceSource.MANUAL, PriceSource.YFINANCE)
    for s in (dollar, clean):
        for source in others:  # its own prices stay
            session.add(Price(security_id=s.id, date=day, source=source, close=Decimal("7"),
                              currency="USD", unit=PriceUnit.MAJOR))  # fmt: skip
    session.commit()

    def offline(*_: object) -> str:
        raise OSError("no network")

    def dropped(report: RefreshReport) -> list[tuple[int | None, str]]:
        return [(i, lv) for i, lv, n in report.results if n.code == "other_fund_dropped"]

    report = refresh(session, date(2025, 3, 10), get=offline)
    session.rollback()  # what stays is what the refresh committed
    from_funder = {(s.id, PriceSource.FUNDER) for s in (shekel, unknown, assumed)}
    own = {(s.id, source) for s in (dollar, clean) for source in others}
    kept = {tuple(r) for r in session.execute(select(Price.security_id, Price.source))}
    assert kept == from_funder | own
    exposed = select(FundExposure.security_id)
    assert set(session.scalars(exposed)) == {shekel.id, unknown.id, assumed.id}
    assert dropped(report) == [(dollar.id, "info"), (euro.id, "info")]
    assert dollar.kind is K.ETF  # no longer a mutual fund on another fund's prices

    # Later reports state the currencies: one number was a broker's own, the other is TASE's.
    unknown.currency, unknown.currency_source = "USD", stated
    assumed.currency, assumed.currency_source = "ILS", stated
    again = refresh(session, date(2025, 3, 11), get=offline)
    assert dropped(again) == [(unknown.id, "info")]
    assert set(session.scalars(exposed)) == {shekel.id, assumed.id}
