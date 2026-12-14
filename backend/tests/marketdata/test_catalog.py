"""The ticker catalog: reading TASE downloads, matching to Yahoo, and the shipped catalog.

The CSVs are written here with invented securities and prices, in the shape of TASE's downloads.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from importlib import resources
from pathlib import Path

import pytest

from tik.marketdata.catalog import (
    Bar,
    Bars,
    CatalogError,
    Listing,
    build,
    candidates,
    catalog,
    keep_earlier,
    listing_kind,
    match,
    read_listings,
    read_share_names,
    share_name,
    write,
    yahoo_symbol,
)

AS_OF = date(2026, 3, 2)
BOM = "﻿"


def csv_file(tmp_path: Path, name: str, title: str, header: str, rows: list[str]) -> Path:
    path = tmp_path / name
    lines = [f"{BOM}{title},,,", "As of 02/03/2026", header, *rows]
    path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return path


def israeli_etfs(tmp_path: Path) -> Path:
    header = "Full Name,Security No,Last Price (0.01 ILS),Change (%),ISIN ,Symbol "
    return csv_file(tmp_path, "etfs.csv", "ETFs & Hi-Tech Funds", header, [
        "Alpha ETF S&P 500,09990011,1234.50,0.1,IL0099900115,ALF.F1",
        "Beta ETF TA-35,09990029,987.00,-0.2,IL0099900297,BTA.F22",
        "No price,09990037,,0,IL0099900370,BTA.F23",
        "Total,,,,,",
    ])  # fmt: skip


def shares(tmp_path: Path) -> Path:
    return csv_file(tmp_path, "shares.csv", "Market Data - Shares", SHARES_HEADER, [
        "GAMMA LTD,GAMA,IL0099910411,Shares,\"1,520.00\",\"1,530.00\",1500.00,7000,9991041,123",
    ])  # fmt: skip


# The bond files have exactly the shares file's header.
SHARES_HEADER = (
    "Name,Symbol ,ISIN,Security Type,Last Price (0.01 ILS),High,Low,Volume,Security ID,Issuer No."
)


def government(tmp_path: Path) -> Path:
    title = "Market Data - Government Bonds"
    return csv_file(tmp_path, "gov.csv", title, SHARES_HEADER, [
        "GOVT 0529,GOV0529,IL0099930418, Government Bonds,116.73,116.90,116.70,52000,9993041,954",
        # its ISIN is a foreign one, without the number
        "GOVT USD 0132,GOVU0132,XS0000000001, Government Bonds,101.50,,,,9993058,954",
    ])  # fmt: skip


def corporate(tmp_path: Path, kind: str = "Bonds") -> Path:
    return csv_file(tmp_path, "corp.csv", "Market Data - Corporate Bonds", SHARES_HEADER, [
        f"GAMMA LTD B1,GAMA.B1,IL0099930665,{kind},98.00,98.40,97.80,\"1,234\",9993066,123",
        f"GAMMA LTD B2,GAMA.B2,IL0099930749,{kind},,,,,9993074,123",
    ])  # fmt: skip


def t_bills(tmp_path: Path) -> Path:
    return csv_file(tmp_path, "bills.csv", "Market Data - T-Bills", SHARES_HEADER, [
        "TBILL 117,TB117,IL0099930822,Makam,99.80,99.81,99.79,75000,9993082,891",
    ])  # fmt: skip


def bonds(tmp_path: Path) -> list[Path]:
    return [government(tmp_path), corporate(tmp_path), t_bills(tmp_path)]


HEBREW_HEADER = "שם,סימול ,מס' ני''ע,סוג ני''ע,מספר מנפיק"


HEBREW_SHARES = ("גמא   א,גמא,9991041, מניות,123", "בלי מחיר,ב,9991058,,1", "סהכ")


def hebrew_shares(tmp_path: Path, header: str = HEBREW_HEADER, day: str = "02/03/2026") -> Path:
    path = tmp_path / "shares_he.csv"
    lines = [f"{BOM}נתוני מסחר - מניות,,,", f"נכון ל- {day}", header, *HEBREW_SHARES]
    path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return path


def foreign(tmp_path: Path) -> Path:
    header = "Name,Security Status,Security No,Last Price (0.01 ILS),Fund Mng.,ISIN "
    return csv_file(tmp_path, "foreign.csv", "Foreign ETFs - Market Data", header, [
        "ISH.FRF WORLD,,09992007,12340.00,BLACKROCK IRLND,IE0000000001",
        "INV.FRF S&P,,09992015,4816.00,INVESCO INVES.,IE0000000002",
        "OTHER.FRF,,09992023,100.00,SOMEONE ELSE,IE0000000003",
    ])  # fmt: skip


def test_read_listings(tmp_path: Path) -> None:
    as_of, etfs = read_listings(israeli_etfs(tmp_path))
    assert as_of == AS_OF
    assert etfs == [
        Listing("9990011", "Alpha ETF S&P 500", D("1234.50"), symbol="ALF.F1", list_name="etf"),
        Listing("9990029", "Beta ETF TA-35", D("987.00"), symbol="BTA.F22", list_name="etf"),
        Listing("9990037", "No price", None, symbol="BTA.F23", list_name="etf"),
    ]
    _, [gamma] = read_listings(shares(tmp_path))
    assert gamma == Listing("9991041", "GAMMA LTD", D("1520.00"), symbol="GAMA", list_name="share")
    _, funds = read_listings(foreign(tmp_path))
    assert [(f.number, f.symbol, f.issuer, f.list_name) for f in funds] == [
        ("9992007", None, "BLACKROCK IRLND", "foreign_etf"),
        ("9992015", None, "INVESCO INVES.", "foreign_etf"),
        ("9992023", None, "SOMEONE ELSE", "foreign_etf"),
    ]


def test_a_bond_file_is_never_read_as_shares(tmp_path: Path) -> None:
    """The header is the shares file's, so the title decides, checked against the type column."""
    found = {}
    for path in bonds(tmp_path):
        _, listings = read_listings(path)
        found |= {x.number: (x.list_name, x.last, x.high, x.low, x.volume) for x in listings}
    assert found == {
        "9993041": ("bond", D("116.73"), D("116.90"), D("116.70"), D("52000")),
        # the number, whatever the ISIN says; it didn't trade
        "9993058": ("bond", D("101.50"), None, None, None),
        "9993066": ("bond", D("98.00"), D("98.40"), D("97.80"), D("1234")),
        "9993074": ("bond", None, None, None, None),
        "9993082": ("bond", D("99.80"), D("99.81"), D("99.79"), D("75000")),
    }
    with pytest.raises(CatalogError, match="9993066 has the security type 'Shares'"):
        read_listings(corporate(tmp_path, kind="Shares"))
    mixed = csv_file(tmp_path, "mixed.csv", "Market Data - Shares", SHARES_HEADER, [
        "UNIT-M,UNT,IL0099910411,Participation Unit,10.00,,,,9991041,123",
        "GAMMA LTD B1,GAMA.B1,IL0099930665,Bonds,98.00,,,,9993066,123",
    ])  # fmt: skip
    with pytest.raises(CatalogError, match="9993066 has the security type 'Bonds'"):
        read_listings(mixed)
    other = csv_file(tmp_path, "warrants.csv", "Market Data - Warrants", SHARES_HEADER, [])
    with pytest.raises(CatalogError, match="by its title 'Market Data - Warrants'"):
        read_listings(other)


def test_read_listings_rejects_other_files(tmp_path: Path) -> None:
    other = tmp_path / "other.csv"
    other.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(CatalogError, match="not a TASE market-data download"):
        read_listings(other)
    bad_date = tmp_path / "bad.csv"
    bad_date.write_text("Title\nAs of 2026-03-02 17:30\nName,Security No\n", encoding="utf-8")
    with pytest.raises(CatalogError, match="unexpected date line"):
        read_listings(bad_date)
    no_price = csv_file(tmp_path, "x.csv", "X", "Name,Security No,Symbol ", [])
    with pytest.raises(CatalogError, match="no security number or last price"):
        read_listings(no_price)
    unknown = csv_file(tmp_path, "z.csv", "Z", "Name,Number,Last Price (0.01 ILS),Symbol ", [])
    with pytest.raises(CatalogError, match="no security number or last price"):
        read_listings(unknown)
    price = "Last Price (0.01 ILS)"
    for title, header in (
        ("Market Data - Shares", f"Name,Security ID,{price},Symbol ,Security Type"),  # no issuer
        ("Market Data - T-Bills", f"Name,Security ID,{price},Symbol ,Issuer No."),  # no type
        (  # a bond list without the day's volume
            "Market Data - Corporate Bonds",
            f"Name,Security ID,{price},High,Low,Symbol ,Security Type,Issuer No.",
        ),
        ("ETFs & Hi-Tech Funds", f"Name,Security No,{price}"),  # no symbol
        ("Foreign ETFs - Market Data", f"Name,Security No,{price}"),  # no fund manager
    ):
        with pytest.raises(CatalogError, match="unknown layout"):
            read_listings(csv_file(tmp_path, "y.csv", title, header, []))


def test_yahoo_symbol() -> None:
    assert yahoo_symbol("KSM.F247") == "KSM-F247.TA"
    assert yahoo_symbol(" abra ") == "ABRA.TA"


def closes(**last: str) -> Bars:
    """Each ticker (underscores for dashes) closed at its price on AS_OF, after an older close."""
    return {
        k.replace("_", "-") + ".TA": [Bar(date(2026, 2, 26), D("1")), Bar(AS_OF, D(v))]
        for k, v in last.items()
    }


def test_match_by_symbol() -> None:
    alpha = Listing("1", "Alpha", D("1234.5"), symbol="ALF.F1")
    beta = Listing("2", "Beta", D("987"), symbol="BTA.F22")
    gone = Listing("3", "Gone", D("5"), symbol="GONE")
    built = match([alpha, beta, gone, alpha], AS_OF, closes(ALF_F1="1234.5", BTA_F22="986"))
    assert built.tickers == {"1": "ALF-F1.TA"}
    assert built.skipped == [
        (beta, "BTA-F22.TA closed at 986.00, not 987"),
        (gone, "GONE.TA not on Yahoo"),
    ]


def test_match_uses_the_last_close_on_or_before_the_date() -> None:
    later = {"ALF-F1.TA": [Bar(date(2026, 2, 26), D("10")), Bar(date(2026, 3, 3), D("11"))]}
    built = match([Listing("1", "Alpha", D("10"), symbol="ALF.F1")], AS_OF, later)
    assert built.tickers == {"1": "ALF-F1.TA"}


# A bond that traded on AS_OF: its closing price is TASE's own, not the last trade.
BOND = Listing("1", "Bond", D("98.00"), symbol="GAMA.B1", list_name="bond",
               high=D("98.40"), low=D("97.80"), volume=D("1234"))  # fmt: skip
DAY = Bar(AS_OF, D("98.40"), D("98.400002"), D("97.800003"), D("1234"))


def test_a_traded_bond_is_told_by_its_day_not_by_its_close() -> None:
    built = match([BOND], AS_OF, {"GAMA-B1.TA": [DAY]})
    assert built.tickers == {"1": "GAMA-B1.TA"}
    # a share, whose last price is the last trade, isn't
    share = replace(BOND, list_name="share")
    built = match([share], AS_OF, {"GAMA-B1.TA": [DAY]})
    assert built.tickers == {}
    assert built.skipped == [(share, "GAMA-B1.TA closed at 98.40, not 98.00")]


@pytest.mark.parametrize(
    "bar",
    [
        # another bond, with a near price or even the same one
        Bar(AS_OF, D("98.01"), D("98.40"), D("97.80"), D("1235")),
        Bar(AS_OF, D("98.00"), D("98.40"), D("97.80"), D("56000")),
        Bar(AS_OF, D("98.00"), D("98.41"), D("97.80"), D("1234")),
        Bar(AS_OF, D("98.00"), D("98.40"), D("97.79"), D("1234")),
        Bar(AS_OF, D("98.00")),  # nothing to tell the day by
    ],
)
def test_another_bonds_ticker_is_refused(bar: Bar) -> None:
    built = match([BOND], AS_OF, {"GAMA-B1.TA": [bar]})
    assert built.tickers == {}
    assert built.skipped == [(BOND, "GAMA-B1.TA had another high, low or volume that day")]


def test_a_bond_traded_on_one_side_only_is_refused() -> None:
    earlier = DAY._replace(day=date(2026, 2, 26), close=D("98.00"))
    built = match([BOND], AS_OF, {"GAMA-B1.TA": [earlier]})
    assert built.skipped == [(BOND, "GAMA-B1.TA has no trades on Yahoo that day")]
    quiet = replace(BOND, high=None, low=None, volume=None)
    built = match([quiet], AS_OF, {"GAMA-B1.TA": [DAY._replace(close=D("98.00"))]})
    assert built.skipped == [(quiet, "GAMA-B1.TA traded on Yahoo that day, not on TASE")]


def test_a_bond_without_trades_that_day_needs_the_same_close() -> None:
    quiet = replace(BOND, high=None, low=None, volume=None)
    earlier = DAY._replace(day=date(2026, 2, 26), close=D("98.00"))
    assert match([quiet], AS_OF, {"GAMA-B1.TA": [earlier]}).tickers == {"1": "GAMA-B1.TA"}
    flat = Bar(AS_OF, D("98.00"), volume=D(0))  # a day without trades isn't trading
    assert match([quiet], AS_OF, {"GAMA-B1.TA": [flat]}).tickers == {"1": "GAMA-B1.TA"}
    near = match([quiet], AS_OF, {"GAMA-B1.TA": [earlier._replace(close=D("98.01"))]})
    assert near.skipped == [(quiet, "GAMA-B1.TA closed at 98.01, not 98.00")]


def test_match_foreign_funds_by_price() -> None:
    world = Listing("10", "World", D("12340"), issuer="BLACKROCK IRLND")
    sp = Listing("11", "S&P", D("4816"), issuer="INVESCO INVES.")
    other = Listing("12", "Other", D("100"), issuer="SOMEONE ELSE")
    unknown = Listing("13", "Unknown", D("100"))
    none = Listing("14", "No match", D("777"), issuer="BLACKROCK IRLND")
    source = closes(IS_FF201="12340", IS_FF202="5670", IN_FF1="4816", IN_FF7="48980")
    built = match([world, sp, other, unknown, none], AS_OF, source)
    assert built.tickers == {"10": "IS-FF201.TA", "11": "IN-FF1.TA"}
    assert built.skipped == [
        (other, "no Yahoo family for SOMEONE ELSE"),
        (unknown, "no Yahoo family for this issuer"),
        (none, "0 tickers close at 777"),
    ]


def test_match_foreign_funds_only_when_unambiguous() -> None:
    a = Listing("20", "A", D("500"), issuer="BLACKROCK IRLND")
    b = Listing("21", "B", D("600"), issuer="BLACKROCK IRLND")
    c = Listing("22", "C", D("600"), issuer="BLACKROCK IRLND")
    built = match([a, b, c], AS_OF, closes(IS_FF201="500", IS_FF202="500", IS_FF203="600"))
    assert built.tickers == {}
    assert built.skipped == [
        (a, "2 tickers close at 500"),
        (b, "2 funds match IS-FF203.TA"),
        (c, "2 funds match IS-FF203.TA"),
    ]
    # a price match that is another listing's own symbol isn't taken
    own = Listing("23", "Own", D("700"), symbol="IS.FF204")
    d = Listing("24", "D", D("700"), issuer="BLACKROCK IRLND")
    built = match([own, d], AS_OF, closes(IS_FF204="700"))
    assert built.tickers == {"23": "IS-FF204.TA"}
    assert built.skipped == [(d, "IS-FF204.TA is another security's symbol")]


def test_candidates() -> None:
    listings = [
        Listing("1", "A", D(1), symbol="ALF.F1"),
        Listing("2", "B", D(1), issuer="INVESCO INVES."),
        Listing("3", "C", D(1), issuer="SOMEONE"),
    ]
    found = candidates(listings)
    assert "ALF-F1.TA" in found and "IN-FF1.TA" in found and "IN-FF40.TA" in found
    assert not any(t.startswith("IS-FF") for t in found)
    assert found == sorted(found)


def test_build_and_write(tmp_path: Path) -> None:
    requested: list[tuple[int, date, date]] = []

    def fetch(tickers: list[str], start: date, end: date) -> Bars:
        requested.append((len(tickers), start, end))
        found = closes(ALF_F1="1234.50", BTA_F22="987", GAMA="1520", IS_FF201="12340",
                       IN_FF1="4816")  # fmt: skip
        traded = Bar(AS_OF, D("116.80"), D("116.9"), D("116.7"), D("52000"))
        return found | {"GOV0529.TA": [traded], "GOVU0132.TA": [Bar(start, D("101.49"))]}

    paths = [israeli_etfs(tmp_path), shares(tmp_path), foreign(tmp_path), hebrew_shares(tmp_path),
             *bonds(tmp_path)]  # fmt: skip
    as_of, built = build(paths, fetch)
    assert as_of == AS_OF
    # 9 symbols, 180 iShares and 40 Invesco candidates, from 10 days before the files' date
    assert requested == [(9 + 180 + 40, date(2026, 2, 20), AS_OF)]
    assert built.tickers == {
        "9990011": "ALF-F1.TA",
        "9990029": "BTA-F22.TA",
        "9991041": "GAMA.TA",
        "9992007": "IS-FF201.TA",
        "9992015": "IN-FF1.TA",
        "9993041": "GOV0529.TA",
    }
    out = tmp_path / "tickers.json"
    assert built.lists == {  # every listed number, with a ticker or not
        "9990011": "etf",
        "9990029": "etf",
        "9990037": "etf",
        "9991041": "share",
        "9992007": "foreign_etf",
        "9992015": "foreign_etf",
        "9992023": "foreign_etf",
        **dict.fromkeys(("9993041", "9993058", "9993066", "9993074", "9993082"), "bond"),
    }
    write(as_of, built, out)
    body = json.loads(out.read_text(encoding="utf-8"))
    assert body["as_of"] == "2026-03-02"
    assert list(body["tickers"]) == ["9990011", "9990029", "9991041", "9992007", "9992015",
                                     "9993041"]  # fmt: skip
    assert body["lists"] == {
        "share": ["9991041"],
        "bond": ["9993041", "9993058", "9993066", "9993074", "9993082"],
        "etf": ["9990011", "9990029", "9990037"],
        "foreign_etf": ["9992007", "9992015", "9992023"],
    }
    assert body["share_names"] == {"9991041": "גמא א", "9991058": "בלי מחיר"}


def test_the_hebrew_shares_list(tmp_path: Path) -> None:
    assert read_share_names(shares(tmp_path)) is None
    other = hebrew_shares(tmp_path)
    other.write_text(
        other.read_text(encoding="utf-8").replace("9991041", "9991042"), encoding="utf-8"
    )
    rest = [israeli_etfs(tmp_path), foreign(tmp_path), *bonds(tmp_path)]
    with pytest.raises(CatalogError, match="1 shares have no Hebrew name, such as 9991041"):
        build([shares(tmp_path), other, *rest], lambda *_: {})
    with pytest.raises(CatalogError, match="these lists are missing: share, bond, foreign_etf"):
        build([israeli_etfs(tmp_path), other], lambda *_: {})
    with pytest.raises(CatalogError, match="Hebrew shares list is missing"):
        build([israeli_etfs(tmp_path)], lambda *_: {})  # no share named: none may be dropped
    with pytest.raises(CatalogError, match="different days"):
        build([shares(tmp_path), hebrew_shares(tmp_path, day="03/03/2026")], lambda *_: {})
    with pytest.raises(CatalogError, match="unexpected date line"):
        read_share_names(hebrew_shares(tmp_path, day="2026-03-02"))
    with pytest.raises(CatalogError, match="unknown layout of the Hebrew shares list"):
        read_share_names(hebrew_shares(tmp_path, header="שם,מספר"))


def test_an_earlier_ticker_is_kept_when_it_cannot_be_checked() -> None:
    share = Listing("1", "S", D("5"), symbol="SHR", list_name="share")
    built = match([share], AS_OF, closes(SHR="5"))
    earlier = {"1": "OLD.TA", "2": "GONE.TA", "3": "SHR.TA", "4": "PLN.TA"}
    kept = keep_earlier(built, earlier, {"1": "etf", "2": "etf", "3": "share"})
    assert kept.tickers == {"1": "SHR.TA", "2": "GONE.TA", "4": "PLN.TA"}  # 3's is another's now
    # 3 left the lists (a bond that matured, say): still known as what it was
    assert kept.lists == {"1": "share", "2": "etf", "3": "share"}


def test_share_name() -> None:
    assert share_name("0230011") == share_name("230011") == "בזק"
    assert share_name("1158989") is None  # a fund


def test_build_needs_files_from_one_day(tmp_path: Path) -> None:
    later = tmp_path / "later.csv"
    text = israeli_etfs(tmp_path).read_text(encoding="utf-8").replace("02/03/2026", "03/03/2026")
    later.write_text(text, encoding="utf-8")
    with pytest.raises(CatalogError, match="different days"):
        build([israeli_etfs(tmp_path), later], lambda *_: {})


def test_most_listed_bonds_have_a_ticker() -> None:
    body = json.loads(resources.files("tik.marketdata").joinpath("tickers.json").read_text("utf-8"))
    bonds = body["lists"]["bond"]
    assert sum(n in body["tickers"] for n in bonds) > 0.8 * len(bonds)


def test_shipped_catalog() -> None:
    tickers = catalog()
    assert len(tickers) > 1000
    assert all(n.isdigit() and not n.startswith("0") for n in tickers)
    assert all(t.endswith(".TA") for t in tickers.values())
    assert len(set(tickers.values())) == len(tickers)
    assert tickers["1158989"] == "IS-FF201.TA"  # a foreign fund, matched by price


def test_a_list_is_recorded_for_every_listed_number() -> None:
    share = Listing("1", "S", D("5"), symbol="SHR", list_name="share")
    gone = Listing("2", "G", D("5"), symbol="GONE", list_name="share")
    plain = Listing("3", "P", D("5"), symbol="PLN")  # no list known
    unpriced = Listing("4", "U", None, symbol="SHR", list_name="bond")
    built = match(iter([share, gone, plain, unpriced]), AS_OF, closes(SHR="5", PLN="5"))
    assert built.lists == {"1": "share", "2": "share", "4": "bond"}
    assert built.tickers == {"1": "SHR.TA", "3": "PLN.TA"}
    assert (unpriced, "no last price to check a ticker with") in built.skipped


def test_listing_kind() -> None:
    assert listing_kind("1158989") == "foreign_etf"
    assert listing_kind("1142538") == listing_kind("01142538") == "etf"
    assert listing_kind("1157023") == "bond"  # a government bond, with a ticker
    assert listing_kind("1181239") == "bond"  # one with a foreign ISIN
    assert listing_kind("8270118") == "bond"  # a T-bill
    assert listing_kind(None) is None
    assert listing_kind("9999991") is None
    lists = {n: listing_kind(n) for n in catalog()}
    assert set(lists.values()) == {"share", "bond", "etf", "foreign_etf"}  # every number has a list
