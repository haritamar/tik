"""Classification: the catalog's strings, each default, look-through and leverage, the user's tag,
managers, concentration and the aggregation. Invented data; fund entries are injected."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics import classification as cl
from tik.analytics.classification import (
    NOT_SET,
    Classifier,
    HoldingClass,
    ManagerKind,
    Source,
    UnmappedClassification,
)
from tik.analytics.fund_metadata import FundFacts, main_class
from tik.db.enums import (
    AssetClass,
    Institution,
    PriceUnit,
    Region,
    SecurityKind,
    Style,
)
from tik.db.models import FundExposure, FundMetadata, Security, SecurityClassification
from tik.marketdata import catalog, fund_catalog
from tik.marketdata.fund_catalog import FundEntry

DAY = date(2025, 6, 10)
CATALOG_DATES = {
    "mutual_fund": date(2026, 11, 20),
    "etf": date(2026, 11, 21),
    "foreign_etf": date(2026, 11, 22),
}
TICKERS: dict[str, str] = {}


@pytest.fixture
def funds(monkeypatch: pytest.MonkeyPatch) -> dict[str, FundEntry]:
    entries: dict[str, FundEntry] = {}
    monkeypatch.setattr(fund_catalog, "lookup", lambda n: entries.get(n.lstrip("0")))
    monkeypatch.setattr(fund_catalog, "as_of", lambda: CATALOG_DATES)
    TICKERS.clear()
    monkeypatch.setattr(catalog, "catalog", lambda: TICKERS)
    return entries


def entry(number: str, kind: str = "mutual_fund", **kw: object) -> FundEntry:
    return FundEntry(number=number, kind=kind, **kw)  # type: ignore[arg-type]


def sec(
    session: Session,
    number: str | None,
    kind: SecurityKind,
    isin: str | None = None,
    name: str | None = None,
    currency: str = "ILS",
) -> int:
    s = Security(
        tase_number=number,
        isin=isin,
        name=name or f"S{number or isin}",
        currency=currency,
        price_unit=PriceUnit.MAJOR,
        kind=kind,
    )
    session.add(s)
    session.flush()
    return s.id


def funder(session: Session, sid: int, eq: str | None = None, bond: str | None = None) -> None:
    session.add(
        FundExposure(
            security_id=sid,
            date=date(2025, 6, 1),
            equity_exposure_pct=D(eq) if eq is not None else None,
            bond_exposure_pct=D(bond) if bond is not None else None,
        )
    )
    session.flush()


def tag(session: Session, sid: int, **kw: object) -> None:
    session.add(SecurityClassification(security_id=sid, updated_at=datetime.now(UTC), **kw))  # type: ignore[arg-type]
    session.flush()


def of(
    session: Session,
    sid: int | None,
    value: str = "1000",
    fund_balance: bool = False,
    institution: Institution | None = None,
) -> HoldingClass:
    got = Classifier(session).of(sid, D(value), fund_balance, DAY, institution)
    assert got is not None
    return got


# --- the catalog's strings ---


def test_every_string_of_the_committed_catalog_is_mapped_or_explicitly_unclassified() -> None:
    """A rebuild with a new string fails here instead of landing in the wrong class."""
    body = fund_catalog._body()["funds"]
    assert len(body) > 1000
    for number in body:
        e = fund_catalog.lookup(number)
        assert e is not None
        try:
            cl.catalog_dims(e)
        except UnmappedClassification as err:  # a label only, never a value
            pytest.fail(f"unmapped {e.kind} string: {err}")
        # The class: unmapped (None) exactly where the string is in the unclassified set.
        assert (main_class(e) is None) == cl.is_unclassified_entry(e), (
            e.kind,
            e.class_major,
            e.classification,
        )


def test_a_new_string_is_refused_loudly() -> None:
    with pytest.raises(UnmappedClassification):
        cl.catalog_dims(entry("1", class_major="Israeli Shares", class_main="Brand New"))
    with pytest.raises(UnmappedClassification):
        cl.catalog_dims(entry("1", class_major="Brand New"))
    with pytest.raises(UnmappedClassification):
        cl.catalog_dims(entry("1", "etf", classification="Brand New - Thing"))
    with pytest.raises(UnmappedClassification):
        cl.catalog_dims(entry("1", "foreign_etf", classification="Brand New"))
    with pytest.raises(UnmappedClassification):
        cl.catalog_dims(entry("1", class_major="Leveraged and Strategic", class_main="Odd"))


@pytest.mark.parametrize(
    ("e", "expected"),
    [
        (
            entry("1", class_major="Israeli Shares", class_main="Stocks by Market Cap"),
            (Region.ISRAEL, Style.SIZE),
        ),
        (
            entry("1", class_major="Israeli Shares", class_main="Stocks by Sector"),
            (Region.ISRAEL, Style.SECTOR),
        ),
        (
            entry("1", class_major="Israeli Shares", class_main="Stocks, General"),
            (Region.ISRAEL, Style.BROAD),
        ),
        (
            entry(
                "1",
                class_major="Foreign Shares",
                class_main="Geographical stocks",
                class_secondary="US FX",
            ),
            (Region.NORTH_AMERICA, Style.BROAD),
        ),
        (
            entry(
                "1",
                class_major="Foreign Shares",
                class_main="FX Geographical Stocks",
                class_secondary="Europe - general",
            ),
            (Region.EUROPE, Style.BROAD),
        ),
        (
            entry(
                "1",
                class_major="Foreign Shares",
                class_main="FX-Hedged Geographical Stocks",
                class_secondary="Asia and Pacific - developed markets",
            ),
            (Region.ASIA_PACIFIC, Style.BROAD),
        ),
        (
            entry(
                "1",
                class_major="Foreign Shares",
                class_main="FX Geographical Stocks",
                class_secondary="Asia and the Pacific - emerging markets",
            ),
            (Region.EMERGING, Style.BROAD),
        ),
        (
            entry(
                "1",
                class_major="Foreign Shares",
                class_main="FX Geographical Stocks",
                class_secondary="Global - developed markets",
            ),
            (Region.GLOBAL, Style.BROAD),
        ),
        (
            entry(
                "1",
                class_major="Foreign Shares",
                class_main="Geographical stocks",
                class_secondary="FX Geographical Stocks - Other",
            ),
            (Region.ABROAD, Style.BROAD),
        ),
        (
            entry(
                "1",
                class_major="Foreign Shares",
                class_main="FX Stocks by Sector Abroad",
                class_secondary="Technology",
            ),
            (Region.ABROAD, Style.SECTOR),
        ),
        (
            entry(
                "1",
                class_major="Foreign Shares",
                class_main="Foreign Stocks - General",
                class_secondary="Stocks General Abroad - FX",
            ),
            (Region.GLOBAL, Style.BROAD),
        ),
        (
            entry("1", class_major="Foreign Shares", class_main="FX Global Stocks"),
            (Region.GLOBAL, Style.BROAD),
        ),
        (
            entry("1", class_major="Foreign Shares", class_main="Stocks Abroad, Composite"),
            (Region.ABROAD, Style.BROAD),
        ),
        (
            entry("1", class_major="Israeli Bonds - Government Bonds", class_main="CPI-Linked"),
            (Region.ISRAEL, Style.GOVERNMENT),
        ),
        (
            entry("1", class_major="Israeli bonds - Corporate and Convertibles"),
            (Region.ISRAEL, Style.CORPORATE),
        ),
        (
            entry("1", class_major="Israeli Bonds - General", class_main="Israeli Bonds - General"),
            (Region.ISRAEL, Style.MIXED_BONDS),
        ),
        (
            entry("1", class_major="Israeli Composite Bonds", class_main="No Equity"),
            (Region.ISRAEL, Style.MIXED_BONDS),
        ),
        (
            entry("1", class_major="Foreign Bonds", class_main="FX Government - Long"),
            (Region.ABROAD, Style.GOVERNMENT),
        ),
        (
            entry(
                "1", class_major="Foreign Bonds", class_main="FX Corporate and Convertibles - Long"
            ),
            (Region.ABROAD, Style.CORPORATE),
        ),
        (
            entry("1", class_major="Foreign Bonds", class_main="Dollar Bond"),
            (Region.ABROAD, Style.MIXED_BONDS),
        ),
        (
            entry("1", class_major="Money Market Fund", class_main="Non-Linked Money Market"),
            (Region.ISRAEL, Style.NONE),
        ),
        (
            entry(
                "1", class_major="Money Market Fund", class_main="FX Money Market with Corporate"
            ),
            (Region.ABROAD, Style.NONE),
        ),
        (entry("1", class_major="Commodities", class_main="Commodity"), (Region.NONE, Style.NONE)),
        (entry("1", class_major="Digital Assets", class_main="Bitcoin"), (Region.NONE, Style.NONE)),
        (entry("1", class_major="Flexible"), (Region.UNCLASSIFIED, Style.UNCLASSIFIED)),
        (
            entry("1", class_major="Leveraged and Strategic", class_main="Leveraged, High-Risk"),
            (Region.UNCLASSIFIED, Style.LEVERAGED),
        ),
        (
            entry(
                "1", class_major="Leveraged and Strategic", class_main="Strategic (not leveraged)"
            ),
            (Region.UNCLASSIFIED, Style.UNCLASSIFIED),
        ),
        (
            entry("1", "etf", classification="Israeli Shares - Stocks by Sector - TA-Banks"),
            (Region.ISRAEL, Style.SECTOR),
        ),
        (
            entry("1", "etf", classification="Israeli Shares - Stocks, General - TA-125 Index"),
            (Region.ISRAEL, Style.BROAD),
        ),
        (
            entry("1", "etf", classification="Foreign Shares - FX Stocks, General Abroad"),
            (Region.GLOBAL, Style.BROAD),
        ),
        (
            entry("1", "etf", classification="Foreign Shares - FX-Hedged Stocks, General Abroad"),
            (Region.GLOBAL, Style.BROAD),
        ),
        (
            entry("1", "etf", classification="Foreign Shares - FX Geographical Stocks"),
            (Region.ABROAD, Style.BROAD),
        ),
        (
            entry("1", "etf", classification="Foreign Shares - FX Stocks by Sector Abroad"),
            (Region.ABROAD, Style.SECTOR),
        ),
        (entry("1", "etf", classification="Foreign Bonds"), (Region.ABROAD, Style.MIXED_BONDS)),
        (
            entry("1", "etf", classification="Israeli bonds - Corporate and Convertibles"),
            (Region.ISRAEL, Style.CORPORATE),
        ),
        (
            entry("1", "etf", classification="Israeli Bonds - Government Bonds - Government Bonds"),
            (Region.ISRAEL, Style.GOVERNMENT),
        ),
        (entry("1", "etf", classification="Commodities - Commodity"), (Region.NONE, Style.NONE)),
        (
            entry("1", "etf", classification="Leveraged - Leveraged, High-Risk - Stocks Abroad"),
            (Region.ABROAD, Style.LEVERAGED),
        ),
        (
            entry(
                "1",
                "etf",
                classification="Leveraged - Short Leveraged, High-Risk - Bonds in Israel",
            ),
            (Region.ISRAEL, Style.LEVERAGED),
        ),
        (
            entry("1", "etf", classification="Leveraged - Short Leveraged, High-Risk"),
            (Region.UNCLASSIFIED, Style.LEVERAGED),
        ),
        (entry("1", "etf", classification=None), (Region.UNCLASSIFIED, Style.UNCLASSIFIED)),
        (entry("1", "etf", classification="Other"), (Region.UNCLASSIFIED, Style.UNCLASSIFIED)),
        (
            entry(
                "1",
                "foreign_etf",
                classification="Foreign Shares-FX Geographical Stocks-America - developed markets",
            ),
            (Region.NORTH_AMERICA, Style.BROAD),
        ),
        (
            entry(
                "1",
                "foreign_etf",
                classification="Foreign Shares-FX Geographical Stocks-Global - emerging markets",
            ),
            (Region.EMERGING, Style.BROAD),
        ),
        (
            entry("1", "foreign_etf", classification="Foreign Shares-FX Global Stocks"),
            (Region.GLOBAL, Style.BROAD),
        ),
        (
            entry(
                "1",
                "foreign_etf",
                classification="Foreign Shares-FX Stocks by Sector Abroad-Technology",
            ),
            (Region.ABROAD, Style.SECTOR),
        ),
        (
            entry("1", "foreign_etf", classification="Foreign Bonds-FX Government - Short"),
            (Region.ABROAD, Style.GOVERNMENT),
        ),
    ],
)
def test_the_mapping_tables(e: FundEntry, expected: tuple[Region, Style]) -> None:
    assert cl.catalog_dims(e) == expected


def test_isin_countries() -> None:
    assert [
        cl.isin_region(i) for i in ("US0000000001", "CA1", "IL1", "GB1", "jp1", "CN1", "KY1")
    ] == [
        Region.NORTH_AMERICA,
        Region.NORTH_AMERICA,
        Region.ISRAEL,
        Region.EUROPE,
        Region.ASIA_PACIFIC,
        Region.EMERGING,
        Region.ABROAD,
    ]
    assert [cl.isin_region(i) for i in (None, "", "1", "12345")] == [Region.UNCLASSIFIED] * 4


# --- the defaults by holding ---


def test_a_tase_share_is_stocks_in_israel_held_directly(session: Session) -> None:
    sid = sec(session, "1000", SecurityKind.STOCK, name="Acme Ltd")
    h = of(session, sid)
    assert h.parts == {AssetClass.STOCKS: D(1000)}
    assert (h.region, h.style) == (Region.ISRAEL, Style.SINGLE_STOCK)
    assert h.manager == cl.ManagerKey(ManagerKind.DIRECT, "Acme Ltd", None, sid)
    assert (h.class_source, h.estimated, h.manual) == (Source.KIND, False, False)


def test_a_bond_is_bonds_held_directly_its_style_unclassified(session: Session) -> None:
    sid = sec(session, "1001", SecurityKind.BOND, name="Acme bond")
    h = of(session, sid)
    assert h.parts == {AssetClass.BONDS: D(1000)}
    # Government or corporate (the style): only a catalog says.
    assert (h.region, h.style) == (Region.ISRAEL, Style.UNCLASSIFIED)
    assert h.manager == cl.ManagerKey(ManagerKind.DIRECT, "Acme bond", None, sid)
    assert (h.class_source, h.estimated, h.manual) == (Source.KIND, False, False)
    assert Classifier(session).derived(sid, DAY).style_source is Source.NONE
    abroad = of(session, sec(session, None, SecurityKind.BOND, isin="US0000000002"))
    assert abroad.region is Region.NORTH_AMERICA
    # A dollar bond with the broker's own number (Otsar, old#564): its ISIN decides, and without
    # one it is unclassified, never Israel by its number.
    otsar = of(session, sec(session, "88888882", SecurityKind.BOND, "XS0000000003", currency="USD"))
    bare = of(session, sec(session, "88888883", SecurityKind.BOND, currency="USD"))
    assert (otsar.region, bare.region) == (Region.ABROAD, Region.UNCLASSIFIED)
    assert of(session, sec(session, "1002", SecurityKind.BOND, "IL0000000004")).region is (
        Region.ISRAEL
    )
    # Concentration counts the bond itself, like a share.
    assert cl.concentration_key(h).kind is cl.ConcentrationKind.SECURITY


def test_an_ibkr_stock_takes_its_region_from_the_isin(session: Session) -> None:
    us = of(session, sec(session, None, SecurityKind.STOCK, isin="US0000000001"))
    cn = of(session, sec(session, None, SecurityKind.STOCK, isin="CN0000000001"))
    ky = of(session, sec(session, None, SecurityKind.STOCK, isin="KY0000000001"))
    none = of(session, sec(session, None, SecurityKind.STOCK))
    assert [h.region for h in (us, cn, ky, none)] == [
        Region.NORTH_AMERICA,
        Region.EMERGING,
        Region.ABROAD,
        Region.UNCLASSIFIED,
    ]
    assert us.parts == {AssetClass.STOCKS: D(1000)} and us.style is Style.SINGLE_STOCK


def test_a_foreign_security_with_a_brokers_own_number_goes_by_its_isin(session: Session) -> None:
    """Otsar's own number for a foreign share or bond is not a TASE listing (old#567)."""
    for kind in (SecurityKind.STOCK, SecurityKind.BOND):
        sid = sec(session, f"1234567{kind is SecurityKind.BOND:d}", kind, isin="US0000000003")
        security = session.get(Security, sid)
        assert security is not None
        security.currency, security.isin = "USD", f"US000000000{4 + (kind is SecurityKind.BOND)}"
        session.flush()
        assert of(session, sid).region is Region.NORTH_AMERICA


def test_crypto_and_cash(session: Session) -> None:
    coin = of(session, sec(session, None, SecurityKind.CRYPTO))
    assert coin.parts == {AssetClass.CRYPTO: D(1000)}
    assert (coin.region, coin.style, coin.manager.kind) == (
        Region.NONE,
        Style.NONE,
        ManagerKind.NONE,
    )
    cash = of(session, None)
    assert cash.parts == {AssetClass.CASH: D(1000)}
    assert (cash.region, cash.style, cash.class_source) == (Region.NONE, Style.NONE, Source.KIND)
    kind_cash = of(session, sec(session, None, SecurityKind.CASH))
    assert kind_cash.parts == {AssetClass.CASH: D(1000)}


def test_a_loan_is_not_exposure(session: Session) -> None:
    assert Classifier(session).of(None, D(-50), False, DAY) is None


def test_each_direct_share_is_its_own_manager_group(session: Session) -> None:
    a = of(session, sec(session, "1001", SecurityKind.STOCK, name="Alpha Ltd"), "1000")
    b = of(session, sec(session, "1002", SecurityKind.STOCK, name="Beta Ltd"), "500")
    assert [(s.name, s.value) for s in cl.by_manager([a, b])] == [
        ("Alpha Ltd", D(1000)), ("Beta Ltd", D(500))]  # fmt: skip
    assert a.manager.key != b.manager.key
    ids = {s.name: s.security_id for s in cl.by_manager([a, b, of(session, None)])}
    assert ids.pop(None) is None  # cash; each share has its id, to be named as shown
    assert None not in ids.values() and ids["Alpha Ltd"] != ids["Beta Ltd"]


def test_market_cap_funds_are_broad_unless_a_size_bet() -> None:
    def style(secondary: str) -> Style:
        e = entry("1", class_major="Israeli Shares", class_main="Stocks by Market Cap",
                  class_secondary=secondary)  # fmt: skip
        return cl.catalog_dims(e)[1]

    assert style("All Cap Stocks") is Style.BROAD
    assert style("Mid & Large Cap Stocks") is Style.BROAD
    assert style("Small Cap Stocks") is Style.SIZE


def test_a_bonds_only_holding_is_diversified() -> None:
    held = _held(7, "100", "bonds", style=Style.UNCLASSIFIED, manager=cl.manager_key("Acme"))
    assert cl.concentration_key(held).key == "diversified"


def test_a_balance_account_is_unclassified_under_its_institution(session: Session) -> None:
    h = of(session, None, fund_balance=True, institution=Institution.PHOENIX)
    assert h.parts == {AssetClass.UNCLASSIFIED: D(1000)}
    assert (h.region, h.style) == (Region.UNCLASSIFIED, Style.UNCLASSIFIED)
    assert h.manager == cl.ManagerKey(ManagerKind.INSTITUTION, None, Institution.PHOENIX)
    assert h.manager.key == "institution:phoenix" and h.balance
    unknown = of(session, None, fund_balance=True)
    assert unknown.manager.kind is ManagerKind.UNCLASSIFIED


def test_a_fund_not_in_the_catalog_is_unclassified(
    session: Session, funds: dict[str, FundEntry]
) -> None:
    for number in (None, "999"):  # an IBKR ETF; a delisted number
        h = of(session, sec(session, number, SecurityKind.ETF))
        assert h.parts == {AssetClass.UNCLASSIFIED: D(1000)}
        assert (h.region, h.style, h.manager.kind) == (
            Region.UNCLASSIFIED,
            Style.UNCLASSIFIED,
            ManagerKind.UNCLASSIFIED,
        )
        assert h.class_source is Source.NONE
    # Even with an equity figure nothing is known of what is left.
    sid = sec(session, None, SecurityKind.MUTUAL_FUND)
    assert of(session, sid).parts == {AssetClass.UNCLASSIFIED: D(1000)}


def test_a_stocks_fund_is_looked_through(session: Session, funds: dict[str, FundEntry]) -> None:
    funds["100"] = entry(
        "100",
        class_major="Israeli Shares",
        class_main="Stocks, General",
        manager="Maof Funds",
        share_band="4",
    )
    h = of(session, sec(session, "100", SecurityKind.MUTUAL_FUND))
    # Band 4 is 85% stocks (estimated), exactly the stock share; the rest is not guessed.
    assert h.parts == {AssetClass.STOCKS: D(850), AssetClass.UNCLASSIFIED: D(150)}
    assert (h.class_source, h.estimated) == (Source.LOOK_THROUGH, True)
    assert (h.region, h.style, h.manager.name) == (Region.ISRAEL, Style.BROAD, "Maof Funds")
    assert h.as_of == CATALOG_DATES["mutual_fund"]


def test_a_mixed_fund_splits_its_value_exactly(
    session: Session, funds: dict[str, FundEntry]
) -> None:
    funds["101"] = entry(
        "101",
        class_major="Israeli Bonds - General",
        class_main="Israeli Bond, General - up to 20% Equity",
    )
    sid = sec(session, "101", SecurityKind.MUTUAL_FUND)
    funder(session, sid, eq="15", bond="60")
    h = of(session, sid, "1234.567")
    assert h.parts == {AssetClass.STOCKS: D("185.18505"), AssetClass.BONDS: D("1049.38195")}
    assert sum(h.parts.values()) == h.value
    assert (h.estimated, h.as_of) == (True, date(2025, 6, 1))  # a rest was assigned by class
    # The unknown rest of a fund without a main class is unclassified.
    funds["102"] = entry("102", class_major="Flexible")
    other = sec(session, "102", SecurityKind.MUTUAL_FUND)
    funder(session, other, eq="30", bond="20")
    h = of(session, other, "200")
    assert h.parts == {
        AssetClass.STOCKS: D(60),
        AssetClass.BONDS: D(40),
        AssetClass.UNCLASSIFIED: D(100),
    }
    assert h.estimated


def test_a_leveraged_fund_has_a_negative_leverage_line(
    session: Session, funds: dict[str, FundEntry]
) -> None:
    funds["103"] = entry(
        "103", "etf", classification="Leveraged - Leveraged, High-Risk - Stocks in Israel"
    )
    sid = sec(session, "103", SecurityKind.ETF)
    funder(session, sid, eq="200")  # twice its value in stocks
    h = of(session, sid, "1000.01")
    assert h.parts == {AssetClass.STOCKS: D("2000.02"), cl.LEVERAGE: D("-1000.01")}
    assert sum(h.parts.values()) == h.value
    assert (h.style, h.region) == (Style.LEVERAGED, Region.ISRAEL)
    # Shorts stay negative in their class.
    funder_short = sec(session, None, SecurityKind.MUTUAL_FUND)
    funds["104"] = entry("104", class_major="Flexible")
    session.get(Security, funder_short).tase_number = "104"  # type: ignore[union-attr]
    funder(session, funder_short, eq="-50", bond="20")
    short = of(session, funder_short, "100")
    assert short.parts[AssetClass.STOCKS] == D(-50) and sum(short.parts.values()) == D(100)


def test_without_any_figure_a_leveraged_fund_is_wholly_unclassified(
    session: Session, funds: dict[str, FundEntry]
) -> None:
    funds["105"] = entry("105", "etf", classification="Leveraged - Short Leveraged, High-Risk")
    h = of(session, sec(session, "105", SecurityKind.ETF))
    assert h.parts == {AssetClass.UNCLASSIFIED: D(1000)} and h.style is Style.LEVERAGED


def test_a_money_market_fund_is_money_market_whole_even_with_funder_bonds(
    session: Session, funds: dict[str, FundEntry]
) -> None:
    funds["106"] = entry(
        "106",
        class_major="Money Market Fund",
        class_main="Non-Linked Money Market",
        manager="Sigma",
    )
    sid = sec(session, "106", SecurityKind.MONEY_MARKET)
    funder(session, sid, eq="0", bond="70")
    h = of(session, sid)
    assert h.parts == {AssetClass.MONEY_MARKET: D(1000)}
    assert (h.region, h.style, h.class_source, h.estimated) == (
        Region.ISRAEL,
        Style.NONE,
        Source.CATALOG,
        False,
    )
    funds["107"] = entry(
        "107", class_major="Money Market Fund", class_main="FX Money Market with Corporate"
    )
    assert of(session, sec(session, "107", SecurityKind.MONEY_MARKET)).region is Region.ABROAD
    # Dated by its list, or by the last one that had it.
    assert h.as_of == CATALOG_DATES["mutual_fund"]
    funds["108"] = entry("108", last_listed=date(2026, 9, 1))
    left = of(session, sec(session, "108", SecurityKind.MONEY_MARKET))
    assert left.as_of == date(2026, 9, 1)
    # A money market fund the catalog doesn't list: still money, region unknown.
    bare = of(session, sec(session, None, SecurityKind.MONEY_MARKET))
    assert bare.parts == {AssetClass.MONEY_MARKET: D(1000)} and bare.region is Region.UNCLASSIFIED


def test_crypto_and_commodities_funds_keep_their_class(
    session: Session, funds: dict[str, FundEntry]
) -> None:
    funds["108"] = entry("108", class_major="Digital Assets", class_main="Bitcoin", share_band="2")
    funds["109"] = entry("109", "etf", classification="Commodities - Commodity", share_band="3")
    coin = of(session, sec(session, "108", SecurityKind.MUTUAL_FUND))
    gold = of(session, sec(session, "109", SecurityKind.ETF))
    assert coin.parts == {AssetClass.CRYPTO: D(1000)} and coin.estimated
    assert gold.parts == {AssetClass.COMMODITIES: D(1000)}
    assert (coin.region, coin.style, gold.region) == (Region.NONE, Style.NONE, Region.NONE)


# --- the user's tag ---


def test_a_class_tag_wins_over_the_look_through_and_a_manual_percent(
    session: Session, funds: dict[str, FundEntry]
) -> None:
    funds["110"] = entry("110", class_major="Israeli Shares", class_main="Stocks, General")
    sid = sec(session, "110", SecurityKind.MUTUAL_FUND)
    session.add(FundMetadata(security_id=sid, equity_exposure_pct=D(30)))
    tag(session, sid, asset_class=AssetClass.COMMODITIES)
    h = of(session, sid)
    assert h.parts == {AssetClass.COMMODITIES: D(1000)}
    assert (h.class_source, h.estimated, h.manual) == (Source.MANUAL, False, True)
    assert (h.region, h.style) == (Region.ISRAEL, Style.BROAD)  # the other dimensions stay derived


def test_tags_override_each_dimension_on_their_own(
    session: Session, funds: dict[str, FundEntry]
) -> None:
    sid = sec(session, "999", SecurityKind.ETF)  # unclassified by default
    tag(session, sid, region=Region.EUROPE, style=Style.SECTOR, manager="Acme  Funds")
    c = Classifier(session)
    h = c.of(sid, D(10), None, DAY)
    assert h is not None
    assert h.parts == {AssetClass.UNCLASSIFIED: D(10)}
    assert (h.region, h.style, h.manager) == (
        Region.EUROPE,
        Style.SECTOR,
        cl.ManagerKey(ManagerKind.MANAGER, "Acme  Funds"),
    )
    eff = c.effective(sid, DAY)
    assert (eff.region_source, eff.style_source, eff.manager_source, eff.class_source) == (
        Source.MANUAL,
        Source.MANUAL,
        Source.MANUAL,
        Source.NONE,
    )
    assert c.derived(sid, DAY).region is Region.UNCLASSIFIED


def test_a_guaranteed_designated_bond(session: Session) -> None:
    sid = sec(session, "777", SecurityKind.ETF)  # a bond: not in the fund catalog
    tag(session, sid, asset_class=AssetClass.BONDS, guaranteed=True)
    h = of(session, sid, "400")
    assert h.parts == {AssetClass.BONDS: D(400)} and h.guaranteed_value == D(400)
    flat = of(session, sec(session, "778", SecurityKind.ETF), "400")
    assert flat.guaranteed_value == D(0)


def test_manual_stock_figure(session: Session) -> None:
    ids = {c: sec(session, str(i), SecurityKind.ETF) for i, c in enumerate(AssetClass, start=1)}
    free = sec(session, "55", SecurityKind.ETF)
    for c, sid in ids.items():
        tag(session, sid, asset_class=c)
    only_region = sec(session, "56", SecurityKind.ETF)
    tag(session, only_region, region=Region.ISRAEL)
    assert cl.manual_stock_figure(session, ids[AssetClass.STOCKS]) == D(100)
    for c in (AssetClass.BONDS, AssetClass.CASH, AssetClass.REAL_ESTATE, AssetClass.CRYPTO):
        assert cl.manual_stock_figure(session, ids[c]) == D(0)
    assert cl.manual_stock_figure(session, ids[AssetClass.UNCLASSIFIED]) is None
    assert cl.manual_stock_figure(session, free) is NOT_SET
    assert cl.manual_stock_figure(session, only_region) is NOT_SET


def test_the_stocks_part_agrees_with_the_stock_figure(
    session: Session, funds: dict[str, FundEntry]
) -> None:
    """Wherever the resolver has an equity figure and there is no class tag, the stocks part of
    the holding is exactly value x percent / 100."""
    facts = FundFacts(session)
    cases = [
        ("120", {"class_major": "Israeli Shares", "class_main": "Stocks, General"}, "40", None),
        ("121", {"class_major": "Flexible"}, "30", "20"),
        (
            "122",
            {"class_major": "Money Market Fund", "class_main": "Non-Linked Money Market"},
            None,
            None,
        ),
    ]
    for number, kw, eq, bond in cases:
        funds[number] = entry(number, **kw)
        kind = (
            SecurityKind.MONEY_MARKET
            if "Money" in str(kw["class_major"])
            else (SecurityKind.MUTUAL_FUND)
        )
        sid = sec(session, number, kind)
        if eq is not None:
            funder(session, sid, eq=eq, bond=bond)
        figure = facts.equity(sid, DAY)
        assert figure is not None
        h = of(session, sid, "777.77")
        if kind is SecurityKind.MONEY_MARKET:
            assert h.parts.get(AssetClass.STOCKS, D(0)) == D(0) == figure.pct
        else:
            assert h.parts.get(AssetClass.STOCKS, D(0)) == D("777.77") * figure.pct / 100


# --- managers ---


def test_a_ksm_etf_and_a_ksm_mutual_fund_group_together(
    session: Session, funds: dict[str, FundEntry]
) -> None:
    funds["130"] = entry(
        "130",
        class_major="Israeli Shares",
        class_main="Stocks, General",
        manager="KSM",
        share_band="4",
    )
    funds["131"] = entry(
        "131", "etf", classification="Israeli Shares - Stocks, General - TA-35 Index"
    )
    TICKERS["131"] = "KSM-F247.TA"
    mutual = of(session, sec(session, "130", SecurityKind.MUTUAL_FUND))
    etf = of(session, sec(session, "131", SecurityKind.ETF))
    assert mutual.manager.key == etf.manager.key == "manager:ksm"
    names = [s.name for s in cl.by_manager([mutual, etf])]
    assert names == ["KSM"]


@pytest.mark.parametrize(
    ("ticker", "name"),
    [
        ("HRL-F27.TA", "HAREL"),
        ("IBI-F186.TA", "I.B.I"),
        ("IBITEC-F.TA", "I.B.I"),
        ("YELN-F5.TA", "YALIN LAPIDOT"),
        ("ANLT-F3.TA", "ANALYST"),
        ("MORE-S9.TA", "MORE"),
        ("TCH-F186.TA", "TCH"),
        ("MTF-F140.TA", "MTF"),
    ],
)
def test_etf_managers_from_the_ticker_prefix(
    funds: dict[str, FundEntry], ticker: str, name: str
) -> None:
    TICKERS["140"] = ticker
    got = cl.etf_manager("0140")
    assert got is not None and got.name == name
    assert cl.etf_manager("141") is None and cl.etf_manager(None) is None


def test_managers_are_grouped_by_case_and_spacing_and_the_first_name_shows() -> None:
    a, b = cl.manager_key("Sigma  Funds"), cl.manager_key("SIGMA funds")
    assert a.key == b.key
    holdings = [_held(1, "100", "stocks", manager=a), _held(2, "50", "stocks", manager=b)]
    assert [(s.name, s.value) for s in cl.by_manager(holdings)] == [("Sigma  Funds", D(150))]


# --- concentration and aggregation, over classified holdings ---


def _held(
    sid: int | None,
    value: str,
    cls: str,
    *,
    kind: SecurityKind | None = SecurityKind.ETF,
    region: Region = Region.ISRAEL,
    style: Style = Style.BROAD,
    manager: cl.ManagerKey | None = None,
    balance: bool = False,
    estimated: bool = False,
    guaranteed: str = "0",
) -> HoldingClass:
    return HoldingClass(
        security_id=sid,
        kind=kind,
        balance=balance,
        value=D(value),
        parts={AssetClass(cls): D(value)},
        region=region,
        style=style,
        manager=manager or cl.ManagerKey(ManagerKind.UNCLASSIFIED),
        guaranteed_value=D(guaranteed),
        class_source=Source.KIND,
        estimated=estimated,
        as_of=None,
        manual=False,
    )


def test_the_concentration_keys() -> None:
    sector_fund = _held(5, "10", "stocks", style=Style.SECTOR, manager=cl.manager_key("Acme"))
    bare_sector = _held(6, "10", "stocks", style=Style.SECTOR)  # no manager: the fund itself
    keys = {
        "share": cl.concentration_key(
            _held(1, "10", "stocks", kind=SecurityKind.STOCK, style=Style.SINGLE_STOCK)
        ).key,
        "coin": cl.concentration_key(_held(2, "10", "crypto", kind=SecurityKind.CRYPTO)).key,
        "broad": cl.concentration_key(_held(3, "10", "stocks")).key,
        "bonds": cl.concentration_key(_held(4, "10", "bonds", style=Style.MIXED_BONDS)).key,
        "sector": cl.concentration_key(sector_fund).key,
        "bare": cl.concentration_key(bare_sector).key,
        "mm": cl.concentration_key(
            _held(7, "10", "money_market", kind=SecurityKind.MONEY_MARKET, style=Style.NONE)
        ).key,
        "cash": cl.concentration_key(_held(None, "10", "cash", kind=None)).key,
        "balance": cl.concentration_key(
            _held(None, "10", "unclassified", kind=None, balance=True)
        ).key,
        "cashsec": cl.concentration_key(_held(8, "10", "cash", kind=SecurityKind.CASH)).key,
    }
    assert keys == {
        "share": "security:1",
        "coin": "security:2",
        "broad": "diversified",
        "bonds": "diversified",
        "sector": "manager:acme",
        "bare": "security:6",
        "mm": "diversified",
        "cash": "cash",
        "balance": "diversified",
        "cashsec": "cash",
    }


def test_a_direct_share_over_a_quarter_is_flagged_and_a_broad_fund_is_not() -> None:
    holdings = [
        _held(1, "300", "stocks", kind=SecurityKind.STOCK, style=Style.SINGLE_STOCK),
        _held(2, "500", "stocks"),  # a broad ETF: half, diversified
        _held(None, "100", "cash", kind=None),
        _held(4, "100", "stocks", kind=SecurityKind.STOCK, style=Style.SINGLE_STOCK),
    ]
    c = cl.concentration(holdings)
    assert c.over == ["security:1"]
    assert [(ln.key, ln.value, ln.share) for ln in c.lines] == [
        ("security:1", D(300), D("0.3")),
        ("security:4", D(100), D("0.1")),
    ]
    assert (c.diversified.value, c.diversified.share) == (D(500), D("0.5"))
    assert (c.cash.value, c.cash.share) == (D(100), D("0.1"))
    assert c.top5_share == c.top10_share == D("0.4")
    # Exactly a quarter is not over.
    even = cl.concentration(
        [_held(1, "25", "stocks", kind=SecurityKind.STOCK), _held(2, "75", "stocks")]
    )
    assert even.over == []


def test_the_top_lines_are_ten_and_top5_counts_five() -> None:
    holdings = [_held(i, str(100 - i), "stocks", kind=SecurityKind.STOCK) for i in range(1, 13)]
    c = cl.concentration(holdings)
    assert len(c.lines) == 10 and c.lines[0].security_id == 1
    total = sum(h.value for h in holdings)
    assert c.top5_share == sum((h.value for h in holdings[:5]), D(0)) / total
    assert c.top10_share == sum((h.value for h in holdings[:10]), D(0)) / total
    assert c.over == []


def test_aggregation_sums_to_the_exposure(session: Session, funds: dict[str, FundEntry]) -> None:
    funds["150"] = entry(
        "150", class_major="Israeli Shares", class_main="Stocks by Sector", manager="Acme"
    )
    funds["151"] = entry(
        "151", "etf", classification="Leveraged - Leveraged, High-Risk - Stocks Abroad"
    )
    funds["152"] = entry(
        "152",
        class_major="Money Market Fund",
        class_main="Non-Linked Money Market",
        manager="Sigma",
    )
    lever = sec(session, "151", SecurityKind.ETF)
    funder(session, lever, eq="300")
    mixed = sec(session, "150", SecurityKind.MUTUAL_FUND)
    funder(session, mixed, eq="40", bond="30")
    bond = sec(session, "153", SecurityKind.ETF)
    tag(session, bond, asset_class=AssetClass.BONDS, guaranteed=True)
    c = Classifier(session)
    inputs = [
        (sec(session, "1001", SecurityKind.STOCK), "123.45", False),
        (sec(session, None, SecurityKind.STOCK, isin="US1"), "50.5", False),
        (mixed, "333.333", False),
        (lever, "100", False),
        (sec(session, "152", SecurityKind.MONEY_MARKET), "75", False),
        (bond, "40", False),
        (sec(session, None, SecurityKind.CRYPTO), "12.5", False),
        (None, "20", False),
        (None, "-30", False),  # a loan: left out
        (None, "900", True),
    ]
    held = [h for sid, v, k in inputs if (h := c.of(sid, D(v), k, DAY, Institution.PHOENIX))]
    assert len(held) == len(inputs) - 1
    agg = cl.aggregate(held)
    total = sum((h.value for h in held), D(0))
    assert agg.exposure == total
    for h in held:
        assert sum(h.parts.values()) == h.value
    assert sum(s.value for s in agg.by_class) == total
    assert sum(s.value for s in agg.by_region) == total
    assert sum(s.value for s in agg.by_style) == total
    assert sum(s.value for s in agg.by_manager) == total
    assert sum((s.share or D(0)) for s in agg.by_class) == pytest.approx(D(1))
    conc = agg.concentration
    assert conc is not None
    in_lines = sum(ln.value for ln in conc.lines)
    assert in_lines + conc.diversified.value + conc.cash.value == total  # (< 10 lines here)
    keys = [s.key for s in agg.by_class]
    assert keys == [
        k
        for k in ("stocks", "bonds", "money_market", "cash", "crypto", "unclassified", "leverage")
        if k in keys
    ]  # fixed order
    leverage = next(s for s in agg.by_class if s.key == "leverage")
    assert leverage.value == D(-200) and leverage.share is not None and leverage.share < 0
    bonds = next(s for s in agg.by_class if s.key == "bonds")
    assert bonds.guaranteed_value == D(40)
    assert bonds.guaranteed_share == D(40) / agg.exposure
    assert all(x.guaranteed_share is None for x in agg.by_class if x.key != "bonds")
    by_region = {s.key: s.value for s in agg.by_region}
    assert by_region["north_america"] == D("50.5") and by_region["none"] == D("32.5")
    assert [s.value for s in agg.by_manager] == sorted(
        (s.value for s in agg.by_manager), reverse=True
    )


def test_estimated_follows_the_parts_with_an_estimate() -> None:
    a = _held(1, "100", "stocks", estimated=True)
    b = _held(2, "100", "bonds")
    got = {s.key: s.estimated for s in cl.by_class([a, b])}
    assert got == {"stocks": True, "bonds": False}


def test_nothing_held_has_no_shares() -> None:
    agg = cl.aggregate([])
    assert agg.exposure == 0 and agg.by_class == [] and agg.by_region == []
    assert agg.concentration is not None
    assert (agg.concentration.top5_share, agg.concentration.diversified.share) == (None, None)


def test_split_value_adds_up_even_where_the_division_is_inexact() -> None:
    value = D("1") / D("3")  # 28 digits
    parts = cl.split_value(
        value, {AssetClass.STOCKS: D("33.333333"), AssetClass.BONDS: D("66.666667")}
    )
    assert sum(parts.values()) == value
    assert cl.split_value(D(0), {AssetClass.STOCKS: D(100)}) == {AssetClass.STOCKS: D(0)}
