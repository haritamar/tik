"""A fund bought abroad is classified from the Foreign ETFs entry with its ISIN (no network), else
from Yahoo's stored asset mix (old#261): the order of sources, one number everywhere, and the ISIN
seam never leaking into fees, kinds or what counts as a TASE security."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics.allocation import StockFigure, stock_figure
from tik.analytics.classification import Classifier, Region, Source, Style
from tik.analytics.fund_metadata import Basis, FundFacts
from tik.db.enums import AssetClass, FeeSource, PriceUnit, SecurityKind
from tik.db.models import (
    FundExposure,
    FundFee,
    FundMetadata,
    FundYahooMix,
    Security,
    SecurityClassification,
)
from tik.marketdata import fund_catalog
from tik.marketdata.fund_catalog import FundEntry
from tik.marketdata.yahoo_ter import foreign_etf_ticker

DAY = date(2026, 12, 8)
ISIN = "IE00AAAAAAA1"
EM = "Foreign Shares-FX Geographical Stocks-Global - emerging markets"


@pytest.fixture
def isin_entries(monkeypatch: pytest.MonkeyPatch) -> dict[str, FundEntry]:
    """The foreign ETFs of an invented catalog, by ISIN; lookup by number knows none of them."""
    entries: dict[str, FundEntry] = {}
    monkeypatch.setattr(fund_catalog, "foreign_etf_by_isin", lambda i: entries.get(i or ""))
    monkeypatch.setattr(fund_catalog, "lookup", lambda n: None)
    monkeypatch.setattr(fund_catalog, "as_of", lambda: {"foreign_etf": date(2026, 11, 22)})
    return entries


def abroad(session: Session, isin: str | None = ISIN, ticker: str = "VFEM.L") -> Security:
    s = Security(name="Some ETF", symbol=ticker, ticker=ticker, isin=isin, currency="USD",
                 price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
    session.add(s)
    session.flush()
    return s


def mix(session: Session, s: Security, stock: str | None, bond: str | None = None,
        cash: str | None = None, day: date = DAY) -> None:  # fmt: skip
    session.add(FundYahooMix(security_id=s.id, date=day,
                             stock_pct=D(stock) if stock is not None else None,
                             bond_pct=D(bond) if bond is not None else None,
                             cash_pct=D(cash) if cash is not None else None))  # fmt: skip
    session.flush()


def parts(session: Session, s: Security) -> dict[AssetClass, D]:
    got = Classifier(session).of(s.id, D(1000), False, DAY)
    assert got is not None
    return dict(got.parts)  # type: ignore[arg-type]


# --- Part 1: by ISIN ---


def test_a_number_the_lists_do_not_have_still_goes_by_the_isin(
    session: Session, isin_entries: dict[str, FundEntry]
) -> None:
    isin_entries[ISIN] = FundEntry(number="7001", kind="foreign_etf", classification=EM, isin=ISIN)
    s = abroad(session)
    s.tase_number = "60999999"  # an Israeli broker's own number for a fund bought abroad
    session.flush()
    eq = FundFacts(session).equity(s.id, DAY)
    assert eq is not None and (eq.pct, eq.basis) == (D(100), Basis.CLASSIFICATION)
    assert foreign_etf_ticker(session, s) == "VFEM.L"  # its fee and prices: as before


def test_the_isin_gives_the_entrys_classification(
    session: Session, isin_entries: dict[str, FundEntry]
) -> None:
    isin_entries[ISIN] = FundEntry(number="7001", kind="foreign_etf", classification=EM,
                                   fx_band="D", isin=ISIN, manager="BLACKROCK")  # fmt: skip
    s = abroad(session)
    facts = FundFacts(session)
    eq = facts.equity(s.id, DAY)
    assert eq is not None
    assert (eq.pct, eq.basis, eq.estimated, eq.as_of) == (
        D(100), Basis.CLASSIFICATION, True, date(2026, 11, 22))  # fmt: skip
    fx = facts.fx(s.id, DAY)
    assert fx is not None and fx.pct == D(85)
    split = facts.split(s.id, DAY)
    assert split is not None and (split.stocks, split.unclassified) == (D(100), D(0))
    got = Classifier(session).of(s.id, D(1000), False, DAY)
    assert got is not None
    assert got.parts == {AssetClass.STOCKS: D(1000)}
    assert got.region is Region.EMERGING and got.style is Style.BROAD
    assert got.class_source is Source.LOOK_THROUGH


def test_the_seam_changes_nothing_but_the_classification(
    session: Session, isin_entries: dict[str, FundEntry]
) -> None:
    isin_entries[ISIN] = FundEntry(number="7001", kind="foreign_etf", classification=EM,
                                   isin=ISIN, management_fee=D("0.99"))  # fmt: skip
    s = abroad(session)
    session.add(
        FundFee(
            security_id=s.id,
            date_from=DAY,
            date_to=DAY,
            source=FeeSource.YAHOO,
            mgmt_fee_pct=D("0.18"),
        )
    )
    session.flush()
    facts = FundFacts(session)
    fee = facts.fee(s.id, DAY)
    assert fee is not None and (fee.pct, fee.basis) == (D("0.18"), Basis.YAHOO)  # not the entry's
    assert (s.kind, s.currency, s.ticker, s.tase_number) == (
        SecurityKind.ETF, "USD", "VFEM.L", None)  # fmt: skip
    assert foreign_etf_ticker(session, s) == "VFEM.L"  # still a fund bought abroad, not TASE's


def test_no_isin_a_name_or_two_entries_is_no_classification(
    session: Session, isin_entries: dict[str, FundEntry]
) -> None:
    isin_entries["IE00OTHER0001"] = FundEntry(number="7002", kind="foreign_etf",
                                              classification=EM)  # fmt: skip
    assert FundFacts(session).equity(abroad(session).id, DAY) is None
    assert FundFacts(session).equity(abroad(session, None).id, DAY) is None


def test_the_catalog_index_by_isin_needs_exactly_one_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {"funds": {
        "1": {"kind": "foreign_etf", "isin": "ie00x", "classification": EM},
        "2": {"kind": "foreign_etf", "isin": "IE00Y"},
        "3": {"kind": "foreign_etf", "isin": "IE00Y"},
        "4": {"kind": "etf", "isin": "IE00Z"},
        "5": {"kind": "foreign_etf"},
    }}  # fmt: skip
    monkeypatch.setattr(fund_catalog, "_body", lambda: body)
    fund_catalog._foreign_by_isin.cache_clear()
    try:
        found = fund_catalog.foreign_etf_by_isin(" IE00X ")
        assert found is not None and found.number == "1"
        assert fund_catalog.foreign_etf_by_isin("IE00Y") is None  # two entries: ambiguous
        assert fund_catalog.foreign_etf_by_isin("IE00Z") is None  # an Israeli ETF's ISIN
        assert fund_catalog.foreign_etf_by_isin(None) is None
    finally:
        fund_catalog._foreign_by_isin.cache_clear()


# --- Part 2: Yahoo's mix ---


def test_yahoo_mix_is_stocks_bonds_cash_and_the_rest_unclassified(session: Session) -> None:
    s = abroad(session)
    mix(session, s, "60.5", "30", "5")
    facts = FundFacts(session)
    eq = facts.equity(s.id, DAY)
    assert eq is not None
    assert (eq.pct, eq.basis, eq.estimated, eq.as_of) == (D("60.5"), Basis.YAHOO, True, DAY)
    split = facts.split(s.id, DAY)
    assert split is not None
    assert (split.stocks, split.bonds, split.money_market, split.unclassified) == (
        D("60.5"), D(30), D(5), D("4.5"))  # fmt: skip
    assert (split.estimated, split.bonds_basis) == (True, Basis.YAHOO)
    got = parts(session, s)
    assert got == {AssetClass.STOCKS: D("605"), AssetClass.BONDS: D(300),
                   AssetClass.MONEY_MARKET: D(50), AssetClass.UNCLASSIFIED: D(45)}  # fmt: skip
    cls = Classifier(session).of(s.id, D(1000), False, DAY)
    assert cls is not None and (cls.region, cls.style) == (Region.UNCLASSIFIED, Style.UNCLASSIFIED)
    # One number everywhere: the stock share's figure is the class view's stocks.
    fig = stock_figure(_holding(s), session, facts, DAY, set(), Classifier(session, facts))
    assert fig == StockFigure(D("60.5"), "yahoo", True)


def _holding(s: Security):  # type: ignore[no-untyped-def]
    from tik.analytics.allocation import Holding

    return Holding(1, s.id, "USD", D(1000), D(10), D(100))


def test_a_missing_bond_key_is_unknown_not_zero(session: Session) -> None:
    s = abroad(session)
    mix(session, s, "99.5", None, None)
    split = FundFacts(session).split(s.id, DAY)
    assert split is not None and split.bonds_basis is None and split.unclassified == D("0.5")


def test_a_stock_free_bond_fund_is_zero_stocks(session: Session) -> None:
    s = abroad(session)
    mix(session, s, "0", "99", "1")
    eq = FundFacts(session).equity(s.id, DAY)
    assert eq is not None and eq.pct == D(0)
    assert parts(session, s) == {AssetClass.BONDS: D(990), AssetClass.MONEY_MARKET: D(10)}


def test_order_of_sources(session: Session, isin_entries: dict[str, FundEntry]) -> None:
    s = abroad(session)
    mix(session, s, "90", "10")
    eq = FundFacts(session).equity(s.id, DAY)
    assert eq is not None and eq.basis is Basis.YAHOO
    isin_entries[ISIN] = FundEntry(number="7001", kind="foreign_etf", classification=EM)
    eq = FundFacts(session).equity(s.id, DAY)  # the catalog by ISIN beats Yahoo
    assert eq is not None and (eq.basis, eq.pct) == (Basis.CLASSIFICATION, D(100))
    split = FundFacts(session).split(s.id, DAY)
    assert split is not None and split.bonds == D(0)  # and Yahoo's bonds are not mixed in
    session.add(FundExposure(security_id=s.id, date=DAY, equity_exposure_pct=D(70)))
    session.flush()
    eq = FundFacts(session).equity(s.id, DAY)  # Funder beats the catalog
    assert eq is not None and (eq.basis, eq.pct) == (Basis.FUNDER, D(70))
    session.add(FundMetadata(security_id=s.id, equity_exposure_pct=D(50), is_manual=True))
    session.flush()
    eq = FundFacts(session).equity(s.id, DAY)  # manual beats all
    assert eq is not None and (eq.basis, eq.pct) == (Basis.MANUAL, D(50))
    split = FundFacts(session).split(s.id, DAY)
    assert split is not None and split.bonds == D(0)  # a manual equity takes no Yahoo bonds


@pytest.mark.parametrize("yahoo_bond", ["30", None])
def test_a_manual_bond_figure_wins_over_yahoos(session: Session, yahoo_bond: str | None) -> None:
    """#280: the manual bond figure ranks above every other source, Yahoo's too; stocks and cash
    stay Yahoo's (no manual equity), the rest unclassified."""
    s = abroad(session)
    mix(session, s, "60", yahoo_bond, "5")
    session.add(FundMetadata(security_id=s.id, bond_exposure_pct=D(20), is_manual=True))
    session.flush()
    split = FundFacts(session).split(s.id, DAY)
    assert split is not None
    assert (split.stocks, split.bonds, split.money_market, split.unclassified) == (
        D(60), D(20), D(5), D(15))  # fmt: skip
    assert (split.equity_basis, split.bonds_basis) == (Basis.YAHOO, Basis.MANUAL)


def test_the_users_tag_wins_over_yahoo(session: Session) -> None:
    s = abroad(session)
    mix(session, s, "100")
    session.add(SecurityClassification(security_id=s.id, updated_at=datetime.now(UTC),
                                       asset_class=AssetClass.BONDS))  # fmt: skip
    session.flush()
    assert parts(session, s) == {AssetClass.BONDS: D(1000)}
    fig = stock_figure(_holding(s), session, FundFacts(session), DAY, set())
    assert fig is not None and fig.basis == "manual" and fig.pct == D(0)


def test_the_day_rule_latest_before_else_earliest_after(session: Session) -> None:
    s = abroad(session)
    mix(session, s, "90", day=date(2026, 12, 1))
    mix(session, s, "95", day=date(2026, 12, 5))
    facts = FundFacts(session)
    for day, pct in ((date(2026, 11, 1), 90), (date(2026, 12, 3), 90), (date(2026, 12, 9), 95)):
        eq = facts.equity(s.id, day)
        assert eq is not None and eq.pct == D(pct)


def test_a_row_without_a_stock_figure_gives_none(session: Session) -> None:
    s = abroad(session)
    mix(session, s, None, "50")
    assert FundFacts(session).equity(s.id, DAY) is None


def test_not_for_other_kinds_or_tase_funds(session: Session) -> None:
    s = abroad(session)
    s.kind = SecurityKind.MUTUAL_FUND
    session.flush()
    mix(session, s, "100")
    assert FundFacts(session).equity(s.id, DAY) is None
