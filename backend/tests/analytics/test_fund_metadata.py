"""The fund metadata resolver: the order of sources for exposure and the fee."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics.fund_metadata import AssetSplit, Basis, FundFacts
from tik.db.enums import FeeSource, PriceUnit, SecurityKind
from tik.db.models import FundExposure, FundFee, FundMetadata, Security
from tik.marketdata import fund_catalog
from tik.marketdata.fund_catalog import FundEntry

DAY = date(2025, 6, 10)
CATALOG_DATES = {"mutual_fund": date(2026, 11, 20), "etf": date(2026, 11, 21),
                 "foreign_etf": date(2026, 11, 22)}  # fmt: skip


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> dict[str, FundEntry]:
    entries: dict[str, FundEntry] = {}
    monkeypatch.setattr(fund_catalog, "lookup", lambda n: entries.get(n.lstrip("0")))
    monkeypatch.setattr(fund_catalog, "as_of", lambda: CATALOG_DATES)
    return entries


def sec(session: Session, number: str | None, kind: SecurityKind = SecurityKind.MUTUAL_FUND) -> int:
    s = Security(tase_number=number, name=f"S{number}", currency="ILS",
                 price_unit=PriceUnit.MAJOR, kind=kind)  # fmt: skip
    session.add(s)
    session.flush()
    return s.id


def entry(number: str, kind: str = "mutual_fund", **kw: object) -> FundEntry:
    return FundEntry(number=number, kind=kind, **kw)  # type: ignore[arg-type]


def funder(session: Session, sid: int, day: date, eq: str | None = None, fx: str | None = None,
           bond: str | None = None) -> None:  # fmt: skip
    session.add(FundExposure(security_id=sid, date=day,
                             equity_exposure_pct=D(eq) if eq is not None else None,
                             fx_exposure_pct=D(fx) if fx is not None else None,
                             bond_exposure_pct=D(bond) if bond is not None else None))  # fmt: skip
    session.flush()


def manual(session: Session, sid: int, **kw: object) -> None:
    session.add(FundMetadata(security_id=sid, **kw))  # type: ignore[arg-type]
    session.flush()


def maya(
    session: Session, sid: int, a: date, b: date, mgmt: str | None, trustee: str | None
) -> None:
    session.add(FundFee(security_id=sid, date_from=a, date_to=b, source=FeeSource.MAYA_FILE,
                        mgmt_fee_pct=D(mgmt) if mgmt else None,
                        trustee_fee_pct=D(trustee) if trustee else None))  # fmt: skip
    session.flush()


def eq(session: Session, sid: int, day: date = DAY) -> tuple[object, ...] | None:
    f = FundFacts(session).equity(sid, day)
    return None if f is None else (f.pct, f.basis, f.estimated, f.as_of, f.detail)


# --- equity ---


def test_manual_beats_funder_and_band(session: Session, catalog: dict[str, FundEntry]) -> None:
    sid = sec(session, "100")
    catalog["100"] = entry("100", share_band="3")
    funder(session, sid, DAY, eq="55")
    manual(session, sid, equity_exposure_pct=D("12.5"), as_of=date(2025, 1, 1))
    assert eq(session, sid) == (D("12.5"), Basis.MANUAL, False, date(2025, 1, 1), None)


def test_non_manual_row_ignored(session: Session, catalog: dict[str, FundEntry]) -> None:
    a, b = sec(session, "100"), sec(session, "101")
    manual(session, a, equity_exposure_pct=D(7), is_manual=False)
    manual(session, b, mgmt_fee_pct=D(1))
    funder(session, a, DAY, eq="30")
    assert eq(session, a) == (D(30), Basis.FUNDER, False, DAY, None)
    assert eq(session, b) is None


def test_funder_on_or_before_else_earliest_after(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    sid = sec(session, "100")
    funder(session, sid, date(2025, 6, 1), eq="10")
    funder(session, sid, date(2025, 6, 5), eq=None, fx="1")
    funder(session, sid, date(2025, 6, 8), eq="20")
    funder(session, sid, date(2025, 7, 1), eq="30")
    assert eq(session, sid, date(2025, 6, 7)) == (
        D(10),
        Basis.FUNDER,
        False,
        date(2025, 6, 1),
        None,
    )
    assert eq(session, sid, date(2025, 6, 8))[0] == D(20)  # type: ignore[index]
    assert eq(session, sid, date(2025, 6, 30))[0] == D(20)  # type: ignore[index]
    assert eq(session, sid, date(2025, 5, 1)) == (
        D(10),
        Basis.FUNDER,
        False,
        date(2025, 6, 1),
        None,
    )


def test_funder_odd_values_kept(session: Session, catalog: dict[str, FundEntry]) -> None:
    a, b = sec(session, "100"), sec(session, "101")
    funder(session, a, DAY, eq="135.5")
    funder(session, b, DAY, eq="-4")
    assert eq(session, a)[0] == D("135.5")  # type: ignore[index]
    assert eq(session, b)[0] == D(-4)  # type: ignore[index]


@pytest.mark.parametrize(("band", "pct"), [("0", 0), ("1", 5), ("2", 20), ("3", 40), ("4", 85),
                                           ("5", 160), ("6", None), (None, None)])  # fmt: skip
def test_share_bands(session: Session, catalog: dict[str, FundEntry], band: str | None,
                     pct: int | None) -> None:  # fmt: skip
    sid = sec(session, "100")
    catalog["100"] = entry("100", share_band=band)
    got = eq(session, sid)
    if pct is None:
        assert got is None
    else:
        assert got == (D(pct), Basis.BAND, True, CATALOG_DATES["mutual_fund"], band)


@pytest.mark.parametrize(
    ("cls", "pct"),
    [("Israeli Shares - TA-125", 100), ("foreign shares - S&P", 100),
     ("Israeli Bonds - Gov", 0), ("Israeli bonds - Corp", 0),
     ("Israeli Composite Bonds - X", 0), ("Foreign Bonds - Y", 0),
     ("Israeli Bonds - No Equity", 0), ("Israeli Bonds - up to 20% Equity", None),
     ("Foreign Bonds - Max. Exposure over 10% Equity", None),
     ("Other", None), ("Commodities - Commodity", 0), (None, None)],
)  # fmt: skip
def test_etf_classification(session: Session, catalog: dict[str, FundEntry], cls: str | None,
                            pct: int | None) -> None:  # fmt: skip
    sid = sec(session, "200", SecurityKind.ETF)
    catalog["200"] = entry("200", "etf", classification=cls, share_band="3")
    got = eq(session, sid)
    if pct is None:
        assert got == (D(40), Basis.BAND, True, CATALOG_DATES["etf"], "3")
    else:
        assert got == (D(pct), Basis.CLASSIFICATION, True, CATALOG_DATES["etf"], cls)


@pytest.mark.parametrize("major", ["Digital Assets", "Commodities"])
def test_crypto_and_commodity_funds_hold_no_stocks(
    session: Session, catalog: dict[str, FundEntry], major: str
) -> None:
    # Their share band (4: 85%) is ignored; Funder or manual still win (28/11/2026).
    sid = sec(session, "100")
    catalog["100"] = entry("100", class_major=major, share_band="4")
    assert eq(session, sid) == (D(0), Basis.CLASSIFICATION, True, CATALOG_DATES["mutual_fund"],
                                major)  # fmt: skip
    funder(session, sid, date(2026, 1, 5), eq="12")
    assert eq(session, sid)[0] == D(12)  # type: ignore[index]


def test_foreign_etf_classification_and_no_band(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    sid = sec(session, "300", SecurityKind.ETF)
    catalog["300"] = entry("300", "foreign_etf", classification="Foreign Shares - World")
    assert eq(session, sid) == (D(100), Basis.CLASSIFICATION, True, CATALOG_DATES["foreign_etf"],
                                "Foreign Shares - World")  # fmt: skip
    catalog["300"] = entry("300", "foreign_etf", classification="Other")
    assert eq(session, sid) is None


def test_mutual_fund_ignores_classification(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    sid = sec(session, "100")
    catalog["100"] = entry("100", classification="Israeli Shares - X", class_main="Israeli Shares")
    assert eq(session, sid) is None


def test_money_market_default_equity_not_fx(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    sid = sec(session, "400", SecurityKind.MONEY_MARKET)
    assert eq(session, sid) == (D(0), Basis.KIND_DEFAULT, True, None, None)
    assert FundFacts(session).fx(sid, DAY) is None
    catalog["400"] = entry("400", share_band="2", fx_band="C")
    assert eq(session, sid)[1] == Basis.BAND  # type: ignore[index]
    fx = FundFacts(session).fx(sid, DAY)
    assert fx is not None and (fx.pct, fx.basis, fx.detail) == (D(40), Basis.BAND, "C")


@pytest.mark.parametrize("kw", [{"features": ("Leveraged",)},
                                {"features": ("Reverse exposure fund x2",)},
                                {"class_major": "Leveraged and Strategic"}])  # fmt: skip
def test_leveraged_mutual_gets_no_estimate(session: Session, catalog: dict[str, FundEntry],
                                           kw: dict[str, object]) -> None:  # fmt: skip
    sid = sec(session, "100", SecurityKind.MONEY_MARKET)
    catalog["100"] = entry("100", share_band="3", fx_band="C", **kw)
    assert eq(session, sid) is None
    assert FundFacts(session).fx(sid, DAY) is None
    funder(session, sid, DAY, eq="150", fx="90")
    assert eq(session, sid)[:2] == (D(150), Basis.FUNDER)  # type: ignore[index]
    fx = FundFacts(session).fx(sid, DAY)
    assert fx is not None and fx.pct == D(90)


def test_leveraged_etf_classification(session: Session, catalog: dict[str, FundEntry]) -> None:
    sid = sec(session, "200", SecurityKind.ETF)
    catalog["200"] = entry(
        "200", "etf", classification="Leveraged - Israeli Shares", share_band="4"
    )
    assert eq(session, sid) is None


@pytest.mark.parametrize(("band", "pct"), [("0", 0), ("A", 5), ("B", 20), ("C", 40), ("D", 85),
                                           ("E", 160), ("F", None)])  # fmt: skip
def test_fx_bands_and_order(session: Session, catalog: dict[str, FundEntry], band: str,
                            pct: int | None) -> None:  # fmt: skip
    sid = sec(session, "100")
    catalog["100"] = entry("100", fx_band=band)
    facts = FundFacts(session)
    got = facts.fx(sid, DAY)
    if pct is None:
        assert got is None
    else:
        assert got is not None
        assert (got.pct, got.basis, got.estimated, got.detail) == (D(pct), Basis.BAND, True, band)
    manual(session, sid, fx_exposure_pct=D(3))
    assert FundFacts(session).fx(sid, DAY).basis is Basis.MANUAL  # type: ignore[union-attr]


def test_fx_funder_and_foreign_etf_without_band(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    sid = sec(session, "300", SecurityKind.ETF)
    catalog["300"] = entry("300", "foreign_etf")
    assert FundFacts(session).fx(sid, DAY) is None
    funder(session, sid, DAY, fx="77")
    got = FundFacts(session).fx(sid, DAY)
    assert got is not None and (got.pct, got.basis, got.as_of) == (D(77), Basis.FUNDER, DAY)


def test_bonds_manual_then_funder(session: Session, catalog: dict[str, FundEntry]) -> None:
    sid = sec(session, "101")
    funder(session, sid, DAY, bond="40")
    manual(session, sid, bond_exposure_pct=D(70), as_of=date(2025, 1, 1))
    got = FundFacts(session).bonds(sid, DAY)
    assert got is not None
    assert (got.pct, got.basis, got.estimated, got.as_of) == (D(70), Basis.MANUAL, False,
                                                              date(2025, 1, 1))  # fmt: skip
    other = sec(session, "102")
    manual(session, other, bond_exposure_pct=D(70), is_manual=False)  # not the user's: ignored
    assert FundFacts(session).bonds(other, DAY) is None


def test_bonds_funder_only(session: Session, catalog: dict[str, FundEntry]) -> None:
    sid = sec(session, "100")
    assert FundFacts(session).bonds(sid, DAY) is None
    funder(session, sid, date(2025, 6, 1), bond="85")
    funder(session, sid, date(2025, 6, 20), bond=None, eq="5")
    got = FundFacts(session).bonds(sid, date(2025, 6, 25))
    assert got is not None and (got.pct, got.basis, got.estimated) == (D(85), Basis.FUNDER, False)


# --- mixed funds: the split ---


def split(session: Session, sid: int, day: date = DAY) -> AssetSplit | None:
    return FundFacts(session).split(sid, day)


def test_commodities_and_crypto_funds_are_not_stocks_and_keep_the_rest(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    """The class wins where no manual or Funder figure says otherwise: 0% stocks, and what a
    figure leaves over lands in commodities or crypto."""
    for number, major, kind in (("300", "Commodities", "mutual_fund"),
                                ("301", "Digital Assets", "mutual_fund"),
                                ("302", "Commodities - Commodity", "etf")):  # fmt: skip
        sid = sec(session, number)
        if kind == "mutual_fund":
            catalog[number] = entry(number, class_major=major, share_band="3")
        else:
            catalog[number] = entry(number, "etf", classification=major, share_band="3")
        got = eq(session, sid)
        assert got is not None and got[:3] == (D(0), Basis.CLASSIFICATION, True)
        s = split(session, sid)
        assert s is not None and s.stocks == 0 and s.unclassified == 0
        crypto = major == "Digital Assets"
        assert (s.crypto, s.commodities) == ((D(100), D(0)) if crypto else (D(0), D(100)))
    sid = sec(session, "303")
    catalog["303"] = entry("303", class_major="Digital Assets")
    funder(session, sid, date(2025, 6, 1), eq="30", bond="20")
    s = split(session, sid)
    assert s is not None and (s.stocks, s.bonds, s.crypto) == (D(30), D(20), D(50))


def parts(s: AssetSplit | None) -> tuple[D, D, D, D] | None:
    return None if s is None else (s.stocks, s.bonds, s.money_market, s.unclassified)


@pytest.mark.parametrize(
    ("major", "expected"),
    [
        ("Israeli Shares", (D(30), D(20), D(0), D(50))),  # stocks stay equity(): rest unknown
        ("Israeli Bonds - General", (D(30), D(70), D(0), D(0))),
        ("Foreign Bonds", (D(30), D(70), D(0), D(0))),
        ("Money Market Fund", (D(30), D(20), D(50), D(0))),
        ("Flexible", (D(30), D(20), D(0), D(50))),
        ("Fund of Funds", (D(30), D(20), D(0), D(50))),
        (None, (D(30), D(20), D(0), D(50))),  # no catalog entry
    ],
)
def test_split_rest_by_main_class(session: Session, catalog: dict[str, FundEntry],
                                  major: str | None, expected: tuple[D, ...]) -> None:  # fmt: skip
    sid = sec(session, "100")
    if major is not None:
        catalog["100"] = entry("100", class_major=major)
    funder(session, sid, date(2025, 6, 1), eq="30", bond="20")
    got = split(session, sid)
    assert parts(got) == expected
    assert got is not None and got.as_of == date(2025, 6, 1)
    assert (got.equity_basis, got.bonds_basis, got.estimated) == (Basis.FUNDER, Basis.FUNDER, True)


def test_split_estimated_only_because_of_the_rest(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    sid = sec(session, "100")
    funder(session, sid, DAY, eq="60", bond="40")  # both Funder, nothing left over
    got = split(session, sid)
    assert got is not None and parts(got) == (D(60), D(40), D(0), D(0)) and not got.estimated


def test_split_over_100_keeps_figures_and_rest_is_zero(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    sid = sec(session, "100")
    catalog["100"] = entry("100", class_major="Israeli Bonds - General")
    funder(session, sid, DAY, eq="100", bond="85")
    got = split(session, sid)
    assert parts(got) == (D(100), D(85), D(0), D(0)) and got is not None and not got.estimated


def test_split_blank_bond_and_bands(session: Session, catalog: dict[str, FundEntry]) -> None:
    a, b, c = sec(session, "100"), sec(session, "101"), sec(session, "102")
    funder(session, a, DAY, eq="40")  # no bond figure: the rest by the class, else unclassified
    got = split(session, a)
    assert parts(got) == (D(40), D(0), D(0), D(60)) and got is not None and got.estimated
    assert got.bonds_basis is None
    catalog["101"] = entry("101", class_major="Israeli Bonds - General", share_band="2")
    got = split(session, b)  # the band's midpoint is the stocks, estimated
    assert got is not None and (got.stocks, got.bonds, got.estimated) == (D(20), D(80), True)
    assert got.equity_basis is Basis.BAND and got.as_of == CATALOG_DATES["mutual_fund"]
    assert split(session, c) is None  # no equity figure at all
    funder(session, a, date(2025, 6, 20), bond="10")
    got = split(session, a, date(2025, 6, 25))
    assert got is not None and got.as_of == date(2025, 6, 20)


def test_split_manual_stocks_and_bonds(session: Session, catalog: dict[str, FundEntry]) -> None:
    """#280: 30 stocks and 70 bonds typed by hand split 30/70 with nothing unclassified, and the
    manual bond figure wins over Funder's."""
    a, b = sec(session, "100"), sec(session, "101")
    manual(session, a, equity_exposure_pct=D(30), bond_exposure_pct=D(70))
    got = split(session, a)
    assert parts(got) == (D(30), D(70), D(0), D(0))
    assert got is not None and (got.equity_basis, got.bonds_basis) == (Basis.MANUAL, Basis.MANUAL)
    assert not got.estimated
    funder(session, b, DAY, eq="50", bond="45")
    manual(session, b, equity_exposure_pct=D(30), bond_exposure_pct=D(70))
    assert parts(split(session, b)) == (D(30), D(70), D(0), D(0))


def test_split_manual_bonds_only(session: Session, catalog: dict[str, FundEntry]) -> None:
    """A bond figure alone leaves stocks unknown, so there is no split; with Funder's equity the
    manual bonds join it."""
    sid = sec(session, "100")
    manual(session, sid, bond_exposure_pct=D(70))
    assert split(session, sid) is None
    funder(session, sid, DAY, eq="20", bond="10")
    got = split(session, sid)
    assert parts(got) == (D(20), D(70), D(0), D(10))
    assert got is not None and (got.equity_basis, got.bonds_basis) == (Basis.FUNDER, Basis.MANUAL)


def test_split_manual_equity_and_non_funds(session: Session, catalog: dict[str, FundEntry]) -> None:
    a = sec(session, "100")
    b = sec(session, "101", SecurityKind.STOCK)
    manual(session, a, equity_exposure_pct=D(60), as_of=date(2025, 1, 1))
    funder(session, a, DAY, bond="10")
    assert parts(split(session, a)) == (D(60), D(10), D(0), D(30))
    assert split(session, b) is None
    assert split(session, 9999) is None


# --- kinds, numbers, caching ---


@pytest.mark.parametrize("kind", [SecurityKind.STOCK, SecurityKind.CRYPTO, SecurityKind.CASH])
def test_non_fund_kinds_get_nothing(session: Session, catalog: dict[str, FundEntry],
                                    kind: SecurityKind) -> None:  # fmt: skip
    sid = sec(session, "100", kind)
    manual(session, sid, equity_exposure_pct=D(50), fx_exposure_pct=D(5), ter_pct=D(1))
    funder(session, sid, DAY, eq="9", fx="9", bond="9")
    facts = FundFacts(session)
    assert [facts.equity(sid, DAY), facts.fx(sid, DAY), facts.bonds(sid, DAY),
            facts.fee(sid, DAY)] == [None] * 4  # fmt: skip


def test_unknown_security(session: Session, catalog: dict[str, FundEntry]) -> None:
    assert FundFacts(session).equity(9999, DAY) is None


def test_no_tase_number_uses_manual_and_funder(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    a, b = sec(session, None), sec(session, None, SecurityKind.ETF)
    manual(session, a, equity_exposure_pct=D(60))
    funder(session, b, DAY, eq="25")
    assert eq(session, a)[1] == Basis.MANUAL  # type: ignore[index]
    assert eq(session, b)[1] == Basis.FUNDER  # type: ignore[index]
    assert FundFacts(session).fee(a, DAY) is None


def test_cache_does_not_leak_between_securities(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    a, b = sec(session, "100"), sec(session, "101")
    funder(session, a, DAY, eq="10")
    funder(session, b, DAY, eq="20")
    facts = FundFacts(session)
    assert [facts.equity(a, DAY).pct, facts.equity(b, DAY).pct, facts.equity(a, DAY).pct] == [  # type: ignore[union-attr]
        D(10), D(20), D(10)]  # fmt: skip
    funder(session, a, DAY.replace(day=11), eq="99")  # loaded already: the cached answer stays
    assert facts.equity(a, date(2025, 6, 11)).pct == D(10)  # type: ignore[union-attr]


# --- fees ---


def fee(session: Session, sid: int, day: date = DAY) -> tuple[object, ...] | None:
    f = FundFacts(session).fee(sid, day)
    return None if f is None else (f.pct, f.basis, f.estimated, f.as_of)


def test_manual_fee_ter_over_mgmt(session: Session, catalog: dict[str, FundEntry]) -> None:
    a, b, c = sec(session, "100"), sec(session, "101"), sec(session, "102")
    manual(session, a, ter_pct=D("0.4"), mgmt_fee_pct=D("0.9"), as_of=date(2025, 2, 2))
    manual(session, b, mgmt_fee_pct=D("0.9"))
    manual(session, c, equity_exposure_pct=D(1))
    maya(session, a, date(2025, 1, 1), date(2025, 12, 31), "1", "1")
    assert fee(session, a) == (D("0.4"), Basis.MANUAL, False, date(2025, 2, 2))
    assert fee(session, b) == (D("0.9"), Basis.MANUAL, False, None)
    assert fee(session, c) is None


def test_maya_stretch_boundaries(session: Session, catalog: dict[str, FundEntry]) -> None:
    sid = sec(session, "100")
    catalog["100"] = entry("100", management_fee=D("2"), trustee_fee=D("0.5"))
    maya(session, sid, date(2025, 6, 1), date(2025, 6, 10), "1.1", "0.2")
    maya(session, sid, date(2025, 6, 11), date(2025, 6, 20), "1.3", "0.2")
    assert fee(session, sid, date(2025, 6, 1)) == (
        D("1.3"),
        Basis.MAYA_FILE,
        False,
        date(2025, 6, 10),
    )
    assert fee(session, sid, date(2025, 6, 10))[0] == D("1.3")  # type: ignore[index]
    assert fee(session, sid, date(2025, 6, 11))[0] == D("1.5")  # type: ignore[index]
    assert fee(session, sid, date(2025, 6, 20))[0] == D("1.5")  # type: ignore[index]
    after = fee(session, sid, date(2025, 6, 21))
    assert after == (D("2.5"), Basis.TASE_LIST, False, CATALOG_DATES["mutual_fund"])
    assert fee(session, sid, date(2025, 5, 31)) == after


def test_maya_blank_falls_back_to_catalog_or_none(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    a, b = sec(session, "100"), sec(session, "101", SecurityKind.MONEY_MARKET)
    catalog["100"] = entry("100", management_fee=D("1"), trustee_fee=D("0.1"))
    maya(session, a, date(2025, 1, 1), date(2025, 12, 31), "0.7", None)
    maya(session, b, date(2025, 1, 1), date(2025, 12, 31), None, "0.1")
    assert fee(session, a) == (D("1.1"), Basis.TASE_LIST, False, CATALOG_DATES["mutual_fund"])
    assert fee(session, b) is None  # not in the catalog


def test_maya_without_catalog_entry_and_etf_excluded(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    a, b = sec(session, "100"), sec(session, "200", SecurityKind.ETF)
    maya(session, a, date(2025, 1, 1), date(2025, 12, 31), "0.7", "0.1")
    maya(session, b, date(2025, 1, 1), date(2025, 12, 31), "0.7", "0.1")
    assert fee(session, a)[:2] == (D("0.8"), Basis.MAYA_FILE)  # type: ignore[index]
    assert fee(session, b) is None


def test_catalog_fees_per_kind(session: Session, catalog: dict[str, FundEntry]) -> None:
    mf_ok, mf_no_trustee, mf_no_mgmt = sec(session, "100"), sec(session, "101"), sec(session, "102")
    etf, etf_blank, foreign = (sec(session, "200", SecurityKind.ETF),
                               sec(session, "201", SecurityKind.ETF),
                               sec(session, "300", SecurityKind.ETF))  # fmt: skip
    catalog["100"] = entry("100", management_fee=D("0.9"), trustee_fee=D("0.05"))
    catalog["101"] = entry("101", management_fee=D("0.9"))
    catalog["102"] = entry("102", trustee_fee=D("0.05"))
    catalog["200"] = entry("200", "etf", management_fee=D("0.3"), trustee_fee=D("9"))
    catalog["201"] = entry("201", "etf")
    catalog["300"] = entry("300", "foreign_etf", management_fee=D("5"))
    assert fee(session, mf_ok) == (D("0.95"), Basis.TASE_LIST, False, CATALOG_DATES["mutual_fund"])
    assert fee(session, mf_no_trustee) is None and fee(session, mf_no_mgmt) is None
    assert fee(session, etf) == (D("0.3"), Basis.TASE_LIST, False, CATALOG_DATES["etf"])
    assert fee(session, etf_blank) is None
    assert fee(session, foreign) is None
    manual(session, foreign, ter_pct=D("0.07"))
    assert fee(session, foreign)[:2] == (D("0.07"), Basis.MANUAL)  # type: ignore[index]


def test_a_mutual_funds_list_fee_is_dated_by_its_own_rates(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    a = sec(session, "100")
    catalog["100"] = entry("100", management_fee=D("0.9"), trustee_fee=D("0.05"),
                           rates_as_of=date(2026, 6, 30))  # fmt: skip
    assert fee(session, a) == (D("0.95"), Basis.TASE_LIST, False, date(2026, 6, 30))


def test_a_fund_that_left_the_lists_is_dated_by_its_last_one(
    session: Session, catalog: dict[str, FundEntry]
) -> None:
    last = date(2026, 9, 1)
    sid = sec(session, "100", SecurityKind.ETF)
    catalog["100"] = entry("100", "etf", share_band="3", fx_band="A", management_fee=D("0.7"),
                           last_listed=last)  # fmt: skip
    facts = FundFacts(session)
    for figure in (facts.equity(sid, DAY), facts.fx(sid, DAY), facts.fee(sid, DAY)):
        assert figure is not None and figure.as_of == last
    for number, cls in (
        ("101", "Foreign Shares - FX Geographical Stocks"),
        ("102", "Commodities - Invented"),
    ):
        catalog[number] = entry(number, "etf", classification=cls, last_listed=last)
        got = eq(session, sec(session, number, SecurityKind.ETF))
        assert got is not None and (got[1], got[3]) == (Basis.CLASSIFICATION, last)
    # A mutual fund's fee keeps the date of the fund's own rates.
    mutual = sec(session, "200")
    catalog["200"] = entry("200", management_fee=D("0.5"), trustee_fee=D("0.1"),
                           rates_as_of=date(2026, 8, 30), last_listed=last)  # fmt: skip
    fee = FundFacts(session).fee(mutual, DAY)
    assert fee is not None and fee.as_of == date(2026, 8, 30)
