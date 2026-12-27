"""Reading the Tax Authority's deals export, and joining its rows into sales. Invented data."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from tik.analytics.comparable_sales import Part
from tik.demo.homes import FLAT_PARCEL
from tik.importers.tax_sales import MAX_BYTES, SalesFileError, looks_like_sales, parse
from tik.ingest.sales_file import Apart, nearest_first, read_sales
from tik.land_parcel import read_parcel, same_building, same_home

from .synthetic import make_synthetic as ms

FILE = (Path(__file__).parent / "synthetic" / "tax_deals.xls").read_bytes()
WHOLE, HALF, PLAIN = ms.DEALS[0], ms.DEALS[1], ms.DEALS[9]
COLUMNS = ms.DEAL_COLUMNS


def changed(row: list[str], **cells: str) -> list[str]:
    at = {"parcel": 0, "day": 1, "price": 2, "value": 3, "kind": 4, "share": 5, "city": 6,
          "built": 7, "area": 8, "rooms": 9}  # fmt: skip
    new = list(row)
    for name, text in cells.items():
        new[at[name]] = text
    return new


def refused(data: bytes, read: Callable[[bytes], object] = parse) -> tuple[str, dict[str, object]]:
    with pytest.raises(SalesFileError) as e:
        read(data)
    return e.value.reason, dict(e.value.params)


def test_every_row_is_read_as_it_is_written() -> None:
    assert looks_like_sales(FILE)
    read = parse(FILE)
    assert len(read.deals) == 10
    third = read.deals[3]
    assert (third.parcel, third.day, third.price, third.value, third.share) == (
        "10001-0022-001", date(2024, 2, 20), D(560_000), D(560_000), D("0.333"))  # fmt: skip
    assert (third.kind, third.city, third.built, third.area, third.rooms) == (
        ms.FLAT_KIND, "חיפה", None, D(70), D("3.5"))  # fmt: skip
    assert (read.property_type, read.street, read.counted) == ("דירה", "הדוגמה", True)


def test_the_rows_of_one_sale_are_joined() -> None:
    read = read_sales(FILE)
    whole, halves, thirds, quarter, uneven, plain = read.sales
    assert (whole.price, whole.share, whole.parts, whole.sale_value) == (
        D(1_400_000), D(1), (), D(1_400_000))  # fmt: skip
    assert whole.note == f"{ms.FLAT_KIND} · 1985 · 10001-0020-003"
    assert (halves.price, halves.share, halves.area_sqm) == (D(1_540_000), D(1), D(70))
    assert halves.parts == (Part(D(770_000), D("0.5")),) * 2
    # Three thirds are written 0.333: 0.999 is a whole home, not one to scale.
    assert (thirds.price, thirds.share, thirds.rooms) == (D(1_680_000), D(1), D("3.5"))
    # A part alone keeps the price of the part: the comparison brings it to the whole home.
    assert (quarter.price, quarter.share, quarter.rooms, quarter.parts) == (
        D(365_000), D("0.25"), None, ())  # fmt: skip
    assert [p.price for p in uneven.parts] == [D(800_000), D(200_000)]
    assert (plain.price, plain.sale_value) == (D(1_650_000), D(1_720_000))
    assert (read.joined, read.left_out, read.apart, read.cities) == (3, 0, (), ("חיפה",))
    assert read.kinds == ((ms.FLAT_KIND, 5), ("דירת גן", 1))


@pytest.mark.parametrize(("text", "stored"), [
    ("10001-0020-003", "10001-20-3"), ("10001/20/3", "10001-20-3"), (" 010001 - 20 ", "10001-20"),
    ("10001-20-000", "10001-20"), ("999999-99999-99999", "999999-99999-99999"),
    ("10001", None), ("", None), ("0-20-3", None), ("10001-0", None), ("10001-20-3-4", None),
    ("10001-20-", None), ("10001-20-x", None), ("10001.5-20", None), ("-10001-20", None),
    ("1000000-20", None), ("10001-100000", None), ("10001 20 3", None), ("\u0661-2", None),
])  # fmt: skip
def test_a_parcel_is_two_or_three_whole_numbers(text: str, stored: str | None) -> None:
    assert read_parcel(text) == stored


def test_the_same_building_and_the_same_home() -> None:
    assert same_building("10001-20-3", "10001-20-4") and same_building("10001-20", "10001-20-4")
    assert not same_building("10001-20-3", "10001-2-3")
    assert not same_building("10001-20-3", "10002-20-3")
    assert not same_building(None, None) and not same_building("10001-20", None)
    assert same_home("10001-20-3", "10001-20-3")
    # Without a sub-parcel it may be any home on the parcel.
    assert not same_home("10001-20", "10001-20") and not same_home("10001-20", "10001-20-3")
    assert not same_home(None, None)


def test_sales_in_the_building_come_first() -> None:
    file = (Path(__file__).parent / "synthetic" / "tax_deals_building.xls").read_bytes()
    sales = read_sales(file).sales
    as_filed = ["990001-30-2", "990001-12-9", "990001-12-5", "990002-4"]
    assert [s.land_parcel for s in sales] == as_filed
    near = nearest_first(sales, FLAT_PARCEL)
    assert [s.land_parcel for s in near] == [as_filed[n] for n in (1, 2, 0, 3)]
    assert nearest_first(sales, None) == list(sales)
    # Written in a way tik doesn't know: read as a sale, and never said to be in the building.
    [odd] = read_sales(ms.tax_deals_xls([changed(WHOLE, parcel="10001")])).sales
    assert odd.land_parcel is None


@pytest.mark.parametrize(("shares", "share"), [
    (("0.500", "0.490"), D(1)), (("0.500", "0.510"), D(1)), (("0.500", "0.480"), D("0.98")),
])  # fmt: skip
def test_shares_are_rounded_within_a_hundredth(shares: tuple[str, str], share: D) -> None:
    [sale] = read_sales(ms.tax_deals_xls([changed(HALF, share=s) for s in shares])).sales
    assert (sale.share, sale.price) == (share, D(1_540_000))


@pytest.mark.parametrize("rows", [
    [HALF, changed(HALF, share="0.520")],  # more than one home
    [WHOLE, changed(WHOLE, price="1,900,000")],  # two flats of a building with one parcel
    [HALF, changed(HALF, area="71")],
    [HALF, changed(HALF, rooms="5")],
    [HALF, changed(HALF, built="2001")],
    [HALF, changed(HALF, kind="חנות")],
    [HALF, changed(HALF, city="עכו")],
])  # fmt: skip
def test_rows_that_dont_make_one_home_stay_apart_and_are_named(rows: list[list[str]]) -> None:
    read = read_sales(ms.tax_deals_xls(rows))
    assert len(read.sales) == 2 and all(not s.parts for s in read.sales)
    day = date(2024, 5, 12) if rows[0] is WHOLE else date(2024, 6, 3)
    assert read.apart == (Apart(rows[0][0], day),) and read.joined == 0


def test_rows_left_out_are_not_asked_about() -> None:
    blank = [changed(HALF, price="")] * 3
    read = read_sales(ms.tax_deals_xls([*blank, WHOLE]))
    assert (len(read.sales), read.left_out, read.apart) == (1, 3, ())


def test_another_day_or_parcel_is_another_sale() -> None:
    read = read_sales(ms.tax_deals_xls(
        [HALF, changed(HALF, day="04/06/2024"), changed(HALF, parcel="10001-0021-006")]
    ))  # fmt: skip
    assert [s.share for s in read.sales] == [D("0.5")] * 3 and read.apart == ()


def test_a_cell_one_part_leaves_blank_comes_from_the_other() -> None:
    [sale] = read_sales(ms.tax_deals_xls([changed(HALF, rooms="", area="0", built=""), HALF])).sales
    assert (sale.rooms, sale.area_sqm, sale.share) == (D(3), D(70), D(1))
    assert "1975" in (sale.note or "")
    # A part with no value of the Tax Authority's: the others' sum would pass for the whole's.
    [sale] = read_sales(ms.tax_deals_xls([changed(HALF, value=""), HALF])).sales
    assert sale.sale_value is None


def test_what_cant_be_compared_is_left_out_and_counted() -> None:
    nothing = [
        changed(HALF, price=""), HALF,  # what the rest was sold for isn't known
        changed(WHOLE, price="0"), changed(PLAIN, area=""),
        changed(PLAIN, day="31/12/1985"),
    ]  # fmt: skip
    read = read_sales(ms.tax_deals_xls([*nothing, changed(PLAIN, day="01/01/1986")]))
    assert (len(read.sales), read.left_out) == (1, 4)
    assert refused(ms.tax_deals_xls(nothing), read_sales)[0] == "nothing_to_compare"
    # A part given for nothing still belongs to its sale.
    [gift] = read_sales(ms.tax_deals_xls([changed(HALF, price="0"), HALF])).sales
    assert (gift.price, gift.share, gift.parts[0].price) == (D(770_000), D(1), D(0))


def test_more_sales_than_an_estimate_takes() -> None:
    rows = [changed(WHOLE, parcel=str(n)) for n in range(201)]
    assert refused(ms.tax_deals_xls(rows), read_sales) == ("too_many", {"count": 201, "most": 200})
    assert len(read_sales(ms.tax_deals_xls(rows[1:])).sales) == 200


@pytest.mark.parametrize(("field", "text"), [
    ("parcel", ""), ("city", ""), ("day", ""), ("day", "2024-05-12"), ("day", "31/02/2024"),
    ("day", "12/05/2024 3"), ("price", "-5"), ("price", "1.400.000"), ("price", "1.005"),
    ("price", "many"), ("value", "x"), ("share", ""), ("share", "0"), ("share", "1.001"),
    ("share", "1/2"), ("area", "70.123"), ("area", "1000000"), ("rooms", "3-4"),
    ("rooms", "1000"), ("built", "1985.5"), ("built", "19855"),
])  # fmt: skip
def test_a_cell_that_cant_be_read_is_named(field: str, text: str) -> None:
    at = ["parcel", "day", "price", "value", "kind", "share", "city", "built", "area", "rooms"]
    data = ms.tax_deals_xls([WHOLE, changed(WHOLE, **{field: text})])
    assert refused(data) == ("cell", {"row": 2, "column": COLUMNS[at.index(field)]})


@pytest.mark.parametrize("n", range(10))
def test_a_missing_column_is_named(n: int) -> None:
    data = ms.tax_deals_xls(
        [[c for i, c in enumerate(WHOLE) if i != n]], [c for i, c in enumerate(COLUMNS) if i != n]
    )
    assert looks_like_sales(data)  # still known by the others, so it isn't just "unrecognized"
    assert refused(data) == ("missing_column", {"column": COLUMNS[n]})


def test_an_unknown_or_repeated_column_is_named() -> None:
    more = ms.tax_deals_xls([[*WHOLE, "2"]], [*COLUMNS, "קומה"])
    assert refused(more) == ("unknown_column", {"column": "קומה"})
    twice = ms.tax_deals_xls([[*WHOLE, "70"]], [*COLUMNS, "שטח"])
    assert refused(twice) == ("unknown_column", {"column": "שטח"})


def test_columns_are_known_by_their_names_in_any_order_and_spelling() -> None:
    names = [c.replace('"', "״").replace(" ", "&nbsp;") for c in COLUMNS]
    names[6], names[7], names[8] = "יישוב", "\u200fשנת בנייה", 'שטח (מ"ר)'
    data = ms.tax_deals_xls([WHOLE[::-1]], names[::-1])
    assert looks_like_sales(data)
    assert parse(data).deals == parse(ms.tax_deals_xls([WHOLE])).deals


def test_the_file_must_have_all_the_results_it_says() -> None:
    assert refused(ms.tax_deals_xls(count=12)) == ("count", {"count": 12, "rows": 10})
    quiet = FILE.replace("מספר תוצאות: 10".encode(), b"")
    assert not parse(quiet).counted
    for said in ("נמצאו 10 עסקאות", "תוצאות</div><div>10", "10 רשומות"):
        assert parse(FILE.replace("מספר תוצאות: 10".encode(), said.encode())).counted
        fewer = said.replace("10", "1,000").encode()
        assert refused(FILE.replace("מספר תוצאות: 10".encode(), fewer))[0] == "count"


def test_a_number_that_may_not_be_the_count_isnt_used() -> None:
    label = "מספר תוצאות: 10".encode()
    for said in ("עסקאות 2024", "מוצגות 10 תוצאות מתוך 50", "10 תוצאות</div><div>מתוך 50"):
        assert not parse(FILE.replace(label, said.encode())).counted, said
    for said in ("מספר תוצאות: 12.", "מספר תוצאות (12)", "עסקאות: 12"):
        assert refused(FILE.replace(label, said.encode()))[0] == "count", said


def test_a_search_that_isnt_said() -> None:
    read = parse(ms.tax_deals_xls(search={"רחוב": "", "סוג נכס": ""}))
    assert (read.street, read.property_type) == (None, None)
    read = parse(
        ms.tax_deals_xls(search={}).replace(b"<table>", "<p>רחוב: הדוגמה</p><table>".encode())
    )
    assert (read.street, read.property_type) == ("הדוגמה", None)


def test_a_page_written_loosely() -> None:
    """Cells and rows that aren't closed, a row with nothing in it, a table inside a cell, markup
    in a cell and after the last row."""
    cells = "".join(f"<td><font><b>{c}</b></font>" for c in WHOLE)
    head = "".join(f"<td>{c}" for c in COLUMNS)
    page = (
        "<table><tr><td>רחוב<td>הדוגמה<tr><td></td></tr>"
        f"<tr><td><table><td>{head}<tr>{cells}<tr><td><td></table></table></div>סוף"
    ).replace("<table><td><td>", "<table><td>")
    read = parse(page.encode())
    assert read.deals == parse(ms.tax_deals_xls([WHOLE])).deals
    assert (read.street, read.counted) == ("הדוגמה", False)
    assert parse(page.removesuffix("</table></table></div>סוף").encode()).deals == read.deals


def test_files_that_arent_usable() -> None:
    assert refused(b"<html><table><tr><td>1</table>")[0] == "header"
    assert refused(FILE.decode("utf-8-sig").encode("cp1255"))[0] == "encoding"
    assert refused(b"<" * (MAX_BYTES + 1))[0] == "too_large"
    assert refused(ms.tax_deals_xls([]))[0] == "empty"
    assert refused(ms.tax_deals_xls([WHOLE, WHOLE[:9]])) == ("cells", {"row": 2})
    assert refused(FILE + FILE.removeprefix(b"\xef\xbb\xbf"))[0] == "tables"
    for other in (b"", b"\xd0\xcf\x11\xe0", b"<html><table>", "גוש חלקה, יום מכירה".encode()):
        assert not looks_like_sales(other)
