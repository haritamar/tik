from __future__ import annotations

import csv
import io
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from tests.synthetic import make_synthetic as syn
from tik.marketdata import fund_catalog as fc

SYN = Path(__file__).parent.parent / "synthetic"
ENGLISH = [SYN / "tase_mutual_funds.csv", SYN / "tase_etfs.csv", SYN / "tase_foreign_etfs.csv"]
HEBREW = [SYN / f"{p.stem}_he.csv" for p in ENGLISH]
FILES = [*ENGLISH, *HEBREW]


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def _replace(data: bytes, old: str, new: str) -> bytes:
    text = data.decode()
    assert old in text
    return text.replace(old, new, 1).encode()


@pytest.fixture
def body() -> dict[str, object]:
    return fc.build(FILES)


def test_build_counts_and_dates(body: dict) -> None:
    assert body["as_of"] == {
        "mutual_fund": "2026-11-26",  # the latest "Rates As Of"
        "etf": "2026-11-27",
        "foreign_etf": "2026-11-27",
    }
    assert sorted(body["funds"]) == [
        "9000001",
        "9000002",
        "9000003",
        "9100001",
        "9100002",
        "9200001",
    ]


def test_mutual_fund_entry(body: dict) -> None:
    stocks = body["funds"]["9000001"]
    assert stocks == {
        "kind": "mutual_fund",
        "name_he": 'קרן מניות חו"ל מומצאת 25',
        "class_major": "Foreign Shares",
        "class_main": "FX Geographical Stocks",
        "class_secondary": "Global",
        "share_band": "4",
        "fx_band": "A",
        "features": ["Unlimited, foreign securities", "Tracking fund, by investment policy"],
        "underlying_asset": "Invented index",
        "management_fee": "0.190",
        "trustee_fee": "0.0070",
        "distribution_commission": "0.35",
        "manager": "Invented Managers",
        "rates_as_of": "2026-11-25",
    }
    # Exempt is explicit; an empty secondary class is dropped.
    money = body["funds"]["9000002"]
    assert money["distribution_commission"] == "exempt"
    assert "class_secondary" not in money and "features" not in money
    # Blank fees, commission and rates date are unknown (absent), never 0.
    short = body["funds"]["9000003"]
    for key in ("management_fee", "trustee_fee", "distribution_commission", "rates_as_of"):
        assert key not in short
    assert short["features"] == ["Leveraged", "Reverse exposure fund, by investment policy"]


def test_etf_entries(body: dict) -> None:
    etf = body["funds"]["9100001"]  # "09100001" without its zero
    assert etf["kind"] == "etf"
    assert etf["classification"] == "Israeli Shares - Stocks, General - Invented Index"
    assert (etf["share_band"], etf["fx_band"]) == ("4", "A")
    assert etf["distribution_commission"] == "exempt"
    assert etf["sales_load"] == "0.000" and etf["management_fee"] == "0.050"
    assert etf["isin"] == "IL0009000011"
    assert "trustee_fee" not in etf and "class_major" not in etf
    short = body["funds"]["9100002"]
    assert (short["share_band"], short["fx_band"]) == ("6", "0")
    assert "management_fee" not in short
    # Repeated features collapse; the reverse-exposure marker stays visible.
    assert short["features"] == [
        "Leveraged",
        "Tracking fund, by investment policy",
        "Reverse exposure fund, by investment policy",
    ]


def test_foreign_etf_entry(body: dict) -> None:
    assert body["funds"]["9200001"] == {
        "kind": "foreign_etf",
        "name_he": "מומצא.חוץ עולם",
        "classification": "Foreign Shares-FX Geographical Stocks-Global",
        "underlying_asset": "Invented World Index",
        "manager": "INVENTED IRLND",
        "isin": "IE00INVENTED1",
    }


def test_deterministic_and_order_independent(tmp_path: Path) -> None:
    first = fc.render(fc.build(FILES))
    assert fc.render(fc.build(FILES)) == first
    assert fc.render(fc.build(FILES[::-1])) == first
    out = tmp_path / "out.json"
    fc.write(fc.build(FILES), out)
    assert out.read_text("utf-8") == first
    assert not (tmp_path / "out.json.tmp").exists()
    numbers = list(json.loads(first)["funds"])
    assert numbers == sorted(numbers, key=int)


def test_lookup_round_trip(monkeypatch: pytest.MonkeyPatch, body: dict) -> None:
    monkeypatch.setattr(fc, "_load", lambda: json.loads(fc.render(body)))
    fc._body.cache_clear()
    try:
        entry = fc.lookup("9000001")
        assert entry is not None and entry.kind == "mutual_fund"
        assert entry.management_fee == Decimal("0.19")
        assert entry.trustee_fee == Decimal("0.007")
        assert entry.distribution_commission == Decimal("0.35") and not entry.distribution_exempt
        assert entry.rates_as_of == date(2026, 11, 25)
        assert entry.features[1] == "Tracking fund, by investment policy"
        assert fc.lookup("09100001") == fc.lookup("9100001")  # zeros ignored
        etf = fc.lookup("9100001")
        assert etf and etf.distribution_exempt and etf.distribution_commission is None
        assert etf.sales_load == Decimal(0) and etf.isin == "IL0009000011"
        short = fc.lookup("9000003")
        assert short and short.management_fee is None and short.rates_as_of is None
        assert "Reverse exposure fund, by investment policy" in short.features
        assert fc.lookup("1") is None
        assert fc.as_of()["etf"] == date(2026, 11, 27)
    finally:
        fc._body.cache_clear()


DATES = {"mutual_fund": "2026-11-01", "etf": "2026-11-02", "foreign_etf": "2026-11-03"}


def _use(monkeypatch: pytest.MonkeyPatch, body: dict) -> None:
    monkeypatch.setattr(fc, "_body", lambda: json.loads(fc.render(body)))
    fc._foreign_by_isin.cache_clear()


def test_a_fund_that_left_the_lists_keeps_its_entry_and_its_date(
    monkeypatch: pytest.MonkeyPatch, body: dict
) -> None:
    earlier = {
        "as_of": DATES,
        "funds": {
            "9000099": {
                "kind": "mutual_fund",
                "management_fee": "0.5",
                "rates_as_of": "2026-10-30",
            },
            "9100099": {"kind": "etf", "management_fee": "0.7", "name_he": "סל שנסגר"},
            # Left before the earlier catalog was built: it keeps the date it already had.
            "9200099": {"kind": "foreign_etf", "last_listed": "2026-09-01"},
            # Still listed, with other facts now; one of them had left and came back.
            "9100001": {"kind": "etf", "management_fee": "9.9"},
            "9000001": {"kind": "mutual_fund", "last_listed": "2026-09-01"},
        },
    }
    kept = fc.keep_earlier(body, earlier)
    assert kept["as_of"] == body["as_of"]
    assert {n: e for n, e in kept["funds"].items() if n in body["funds"]} == body["funds"]
    assert {n: e for n, e in kept["funds"].items() if n not in body["funds"]} == {
        "9000099": {**earlier["funds"]["9000099"], "last_listed": "2026-11-01"},
        "9100099": {**earlier["funds"]["9100099"], "last_listed": "2026-11-02"},
        "9200099": earlier["funds"]["9200099"],
    }
    assert fc.keep_earlier(body, kept) == kept  # the same files again change nothing

    _use(monkeypatch, kept)
    left, listed = fc.lookup("9100099"), fc.lookup("9100001")
    assert left and listed and left.management_fee == Decimal("0.7")
    assert left.last_listed == fc.entry_date(left) == date(2026, 11, 2)
    assert listed.last_listed is None and fc.entry_date(listed) == date(2026, 11, 27)


def test_keeping_earlier_entries_needs_every_list_and_none_older(body: dict) -> None:
    """Else the funds of a list that wasn't given would all look like they left."""
    earlier = {"as_of": DATES, "funds": {}}
    no_etfs = fc.build([p for p in FILES if "tase_etfs" not in p.name])
    with pytest.raises(fc.FundCatalogError, match="the etf files are missing"):
        fc.keep_earlier(no_etfs, earlier)
    newer = {"as_of": {**DATES, "foreign_etf": "2026-11-28"}, "funds": {}}
    with pytest.raises(fc.FundCatalogError, match="foreign_etf files are older than the catalog"):
        fc.keep_earlier(body, newer)


def test_by_isin_a_listed_fund_wins_over_one_that_left(monkeypatch: pytest.MonkeyPatch) -> None:
    def foreign(isin: str, left: bool = False) -> dict[str, str]:
        entry = {"kind": "foreign_etf", "isin": isin}
        return entry | ({"last_listed": "2026-09-01"} if left else {})

    funds = {
        "1": foreign("IE00LISTED", left=True), "2": foreign("IE00LISTED"),
        "3": foreign("IE00LISTED", left=True), "4": foreign("IE00LEFT", left=True),
        "5": foreign("IE00TWICE"), "6": foreign("IE00TWICE"), "7": foreign("IE00TWICE", left=True),
    }  # fmt: skip
    _use(monkeypatch, {"as_of": DATES, "funds": funds})
    try:
        found = {i: fc.foreign_etf_by_isin(f"IE00{i}") for i in ("LISTED", "LEFT", "TWICE")}
        assert {i: e and e.number for i, e in found.items()} == {
            "LISTED": "2", "LEFT": "4", "TWICE": None,
        }  # fmt: skip
    finally:
        fc._foreign_by_isin.cache_clear()


def test_committed_catalog_sanity() -> None:
    body = fc._body()
    assert set(body["as_of"]) == {"mutual_fund", "etf", "foreign_etf"}
    for day in body["as_of"].values():
        date.fromisoformat(day)
    funds = body["funds"]
    assert len(funds) > 1000
    kinds = {e["kind"] for e in funds.values()}
    assert kinds == {"mutual_fund", "etf", "foreign_etf"}
    for number, e in funds.items():
        assert number.isdigit() and not number.startswith("0")
        assert e.get("last_listed", "") <= body["as_of"][e["kind"]]
        for key in ("management_fee", "trustee_fee", "sales_load"):
            if key in e:
                assert Decimal(e[key]) >= 0
        if "share_band" in e:
            assert e["share_band"] in fc.SHARE_BANDS and e["fx_band"] in fc.FX_BANDS
    assert any("Reverse exposure fund" in f for e in funds.values() for f in e.get("features", []))
    entry = fc.lookup(next(iter(funds)))
    assert entry is not None


# --- failures: each is a clear error and no file is written ---


def _fails(tmp_path: Path, name: str, data: bytes, match: str) -> None:
    others = [f for f in FILES if f.name != name]
    with pytest.raises(fc.FundCatalogError, match=match):
        fc.build([_write(tmp_path, name, data), *others])


def test_unknown_header(tmp_path: Path) -> None:
    _fails(
        tmp_path,
        "tase_mutual_funds.csv",
        _replace(FILES[0].read_bytes(), "Yaer Yield", "Year Yield"),
        "unknown header",
    )
    _fails(
        tmp_path,
        "tase_etfs.csv",
        _replace(FILES[1].read_bytes(), "Symbol ", "Symbol"),
        "unknown header",
    )
    with pytest.raises(fc.FundCatalogError, match="unknown header"):
        fc.read_file(_write(tmp_path, "empty.csv", b""))


def test_wrong_column_count(tmp_path: Path) -> None:
    data = FILES[0].read_bytes() + b"9000009,1\r\n"
    _fails(tmp_path, "tase_mutual_funds.csv", data, "columns, expected 24")
    _fails(tmp_path, "tase_etfs.csv", FILES[1].read_bytes() + b"a,b\r\n", "columns, expected 33")


@pytest.mark.parametrize("fee", ["abc", "1.5.0", "-0.1", "NaN"])
def test_bad_fee(tmp_path: Path, fee: str) -> None:
    data = _replace(FILES[0].read_bytes(), "0.190", fee)
    _fails(tmp_path, "tase_mutual_funds.csv", data, "not a")
    data = _replace(FILES[1].read_bytes(), "0.050", fee)
    _fails(tmp_path, "tase_etfs.csv", data, "not a")


def test_bad_commission_and_dash_is_unknown(tmp_path: Path) -> None:
    _fails(
        tmp_path, "tase_mutual_funds.csv", _replace(FILES[0].read_bytes(), "0.35%", "abc"), "not a"
    )
    for bad in ("1_0", "1e-1", "0x1"):
        data = _replace(FILES[0].read_bytes(), "0.35%", bad)
        _fails(tmp_path, "tase_mutual_funds.csv", data, "not a")
    # One rule with Maya price files: an empty cell, a dash of any kind or "n/a" is unknown.
    for placeholder in ("-", "\u2014", "\u2013", "n/a", "N/A"):
        ok = _replace(FILES[0].read_bytes(), "0.35%", placeholder)
        kind, _, entries = fc.read_file(_write(tmp_path, "m.csv", ok))
        assert kind == "mutual_fund" and "distribution_commission" not in entries["9000001"]


def test_bad_band(tmp_path: Path) -> None:
    mutual = FILES[0].read_bytes().decode()
    bad_share = mutual.replace("Invented Stocks,9000001,4,A", "Invented Stocks,9000001,7,A")
    _fails(tmp_path, "tase_mutual_funds.csv", bad_share.encode(), "bad exposure band")
    bad_fx = mutual.replace("Invented Stocks,9000001,4,A", "Invented Stocks,9000001,4,G")
    _fails(tmp_path, "tase_mutual_funds.csv", bad_fx.encode(), "bad exposure band")
    _fails(
        tmp_path, "tase_etfs.csv", _replace(FILES[1].read_bytes(), "4A", "4Z"), "bad exposure band"
    )
    _fails(
        tmp_path, "tase_etfs.csv", _replace(FILES[1].read_bytes(), "4A", "4"), "bad exposure band"
    )


def test_bad_dates(tmp_path: Path) -> None:
    _fails(
        tmp_path,
        "tase_mutual_funds.csv",
        _replace(FILES[0].read_bytes(), "25/11/2026", "31/02/2026"),
        "bad date",
    )
    _fails(
        tmp_path,
        "tase_etfs.csv",
        _replace(FILES[1].read_bytes(), "As of 27/11/2026", "As of 32/11/2026"),
        "bad date",
    )
    _fails(
        tmp_path,
        "tase_etfs.csv",
        _replace(FILES[1].read_bytes(), "As of 27/11/2026 11:42", "Yesterday"),
        "As of",
    )


def test_no_rates_date_at_all(tmp_path: Path) -> None:
    rows = list(csv.reader(io.StringIO(FILES[0].read_text("utf-8-sig"))))[1:]
    for r in rows:
        r[fc.MUTUAL_HEADER.index("Rates As Of")] = ""
    _fails(
        tmp_path,
        "tase_mutual_funds.csv",
        syn.tase_mutual_funds_csv(rows),
        "no fund has a rates date",
    )


def test_bad_security_number(tmp_path: Path) -> None:
    for bad in ("00000000", "12a45", ""):
        data = _replace(FILES[1].read_bytes(), "09100001", bad)
        _fails(tmp_path, "tase_etfs.csv", data, "bad security number")


def test_duplicates(tmp_path: Path) -> None:
    rows = list(csv.reader(io.StringIO(FILES[1].read_text("utf-8-sig"))))[3:]
    same = syn.tase_etfs_csv([*rows, rows[0]])  # an identical repeat is harmless
    assert len(fc.read_file(_write(tmp_path, "e.csv", same))[2]) == 2
    other = list(rows[0])
    other[fc.ETF_HEADER.index("Management Fee (%)")] = "0.9"
    _fails(tmp_path, "tase_etfs.csv", syn.tase_etfs_csv([*rows, other]), "appears twice")
    # The same number in two files with different data.
    foreign_rows = list(csv.reader(io.StringIO(FILES[2].read_text("utf-8-sig"))))[3:]
    foreign_rows[0][fc.FOREIGN_ETF_HEADER.index("Security No")] = "09100001"
    data = syn.tase_foreign_etfs_csv(foreign_rows)
    _fails(tmp_path, "tase_foreign_etfs.csv", data, "appears in two files")


def test_names(body: dict) -> None:
    """Hebrew names for every kind, with their direction marks; English ones only for ETFs."""
    funds = body["funds"]
    assert funds["9100001"]["name_he"] == 'תעודת סל מומצאת (4A) ת"א 125'
    assert funds["9100001"]["name_en"] == "Invented ETF"
    # One that starts with a Latin word is marked right-to-left, as it is typed to be shown.
    assert funds["9100002"]["name_he"] == "\u200fABC סל (S&P 500 (60"
    assert funds["9000003"]["name_he"] == "\u200fMTF\u200f מח קרן מומצאת"
    assert [n for n, e in funds.items() if "name_en" in e] == ["9100001", "9100002"]


def test_a_blank_hebrew_name_is_absent(tmp_path: Path) -> None:
    he = _write(tmp_path, "he.csv", syn.tase_foreign_etfs_he_csv({"09200001": " "}))
    assert "name_he" not in fc.build([*ENGLISH, *HEBREW[:2], he])["funds"]["9200001"]


def test_names_need_both_languages_of_one_day(tmp_path: Path) -> None:
    """A rebuild fails rather than drop the names."""
    with pytest.raises(fc.FundCatalogError, match="the Hebrew etf file is missing"):
        fc.build([p for p in FILES if p.name != "tase_etfs_he.csv"])
    with pytest.raises(fc.FundCatalogError, match="the English etf file is missing"):
        fc.build([p for p in FILES if p.name != "tase_etfs.csv"])
    with pytest.raises(fc.FundCatalogError, match="a second Hebrew etf file"):
        fc.build([*FILES, HEBREW[1]])
    for name, old, new in (
        ("tase_etfs_he.csv", "27/11/2026", "26/11/2026"),
        ("tase_mutual_funds_he.csv", "26.11.2026", "25.11.2026"),
    ):
        text = (SYN / name).read_text("utf-8").replace(old, new)
        _fails(tmp_path, name, text.encode(), "different days")


def test_bad_hebrew_files(tmp_path: Path) -> None:
    etfs, mutual = "tase_etfs_he.csv", "tase_mutual_funds_he.csv"
    data = HEBREW[1].read_bytes()
    _fails(tmp_path, etfs, syn.tase_etfs_he_csv({"09100001": "א"}), "different securities")
    _fails(tmp_path, etfs, _replace(data, "נכס ייחוס", "נכס"), "unknown header")
    _fails(tmp_path, etfs, _replace(data, "נכון ל- 27", "ביום 27"), "line 2 is not")
    _fails(tmp_path, etfs, data + b"a,b\r\n", "columns, expected 33")
    twice = syn.tase_etfs_he_csv({"09100001": "א", "9100001": "ב", "09100002": "ג"})
    _fails(tmp_path, etfs, twice, "appears twice with different names")
    undated = HEBREW[0].read_text("utf-8").replace("26.11.2026", "").encode()
    _fails(tmp_path, mutual, undated, "no fund has a rates date")


def test_committed_names() -> None:
    funds = fc._body()["funds"].values()
    # Those that left the lists before the catalog had names have none.
    assert all(e.get("name_he") or "last_listed" in e for e in funds)
    assert all(e["kind"] == "etf" for e in funds if "name_en" in e)
    assert [
        n
        for n, e in fc._body()["funds"].items()
        if e["kind"] == "etf" and "name_en" not in e and "last_listed" not in e
    ] == ["1236744"]  # garbled in the list


def test_second_file_of_a_kind(tmp_path: Path) -> None:
    copy = _write(tmp_path, "again.csv", FILES[1].read_bytes())
    with pytest.raises(fc.FundCatalogError, match="a second etf file"):
        fc.build([*FILES, copy])


def test_failed_write_leaves_no_file(tmp_path: Path) -> None:
    bad = _write(tmp_path, "bad.csv", b"x,y\r\n")
    out = tmp_path / "fund_catalog.json"
    with pytest.raises(fc.FundCatalogError):
        fc.write(fc.build([bad]), out)
    assert not out.exists()


def test_an_english_name_with_hebrew_in_it_is_left_out() -> None:
    """The list itself has one garbled; the report's name is shown then."""
    assert fc._english("KSM ETF  (4A) TA-125") == "KSM ETF (4A) TA-125"
    assert fc._english("IL י( 3,451.81) MTF Sal") == ""
    names = [e.name_en for e in map(fc.lookup, fc._body()["funds"]) if e]
    assert not any(n and any("א" <= c <= "ת" for c in n) for n in names)
