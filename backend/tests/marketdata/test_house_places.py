"""Which house-price index a place has. The towns and areas are public names."""

from __future__ import annotations

from pathlib import Path

import openpyxl
import pytest

from tik.marketdata.house_index import DISTRICTS, NATIONAL
from tik.marketdata.house_places import (
    area_series,
    areas_like,
    build,
    index_name,
    is_published,
    places,
    same_town,
    series_of_town,
)


@pytest.mark.parametrize(
    ("name", "district"),
    [
        ("ירושלים", 1), ("Jerusalem", 1), ("חיפה", 3), ("haifa", 3), ("Tel Aviv", 5),
        ("תל אביב-יפו", 5), ("תל אביב", 5), ("Petah Tikva", 4), ("Herzliya", 5),
        ("Rishon LeZion", 4), ("באר שבע", 6), ("Beer Sheva", 6), ("Eilat", 6), ("Safed", 2),
        ("Acre", 2), ("Kfar Saba", 4), ("Beit Shemesh", 1), ("Bnei Brak", 5), ("Jaffa", 5),
    ],
)  # fmt: skip
def test_a_town_has_its_districts_index(name: str, district: int) -> None:
    assert series_of_town(name) == DISTRICTS[district]


def test_judea_and_samaria_has_the_national_index() -> None:
    assert series_of_town("Ariel") == series_of_town("אריאל") == NATIONAL


def test_an_unknown_town_has_none() -> None:
    assert series_of_town("Nowhere") is None and series_of_town("--") is None


def test_every_printed_name_leads_to_its_own_district() -> None:
    for he, en, district in places()["towns"]:
        expected = DISTRICTS.get(district, NATIONAL)
        assert series_of_town(he) in (expected, None), he  # None: two districts have the name
        assert series_of_town(en) in (expected, None), en


def test_which_series_are_published() -> None:
    assert is_published(NATIONAL, "IL") and is_published("cbs:60000", "IL")
    assert not is_published("cbs:1", "IL") and not is_published("fhfa:10180", "IL")
    assert is_published("fhfa:10180", "US") and not is_published("fhfa:1", "US")
    assert not is_published(NATIONAL, "US") and not is_published("fhfa:10180", "FR")


def test_an_area_is_known_by_its_exact_name() -> None:
    for code, name in places()["areas"].items():
        assert area_series(name) == f"fhfa:{code}" and index_name(f"fhfa:{code}") == name
    assert area_series(" dallas-plano-irving,  tx (msad)") == "fhfa:19124"
    assert area_series("Dallas, TX") is None and area_series("fhfa:19124") is None
    assert index_name(NATIONAL) == "national" and index_name(DISTRICTS[3]) == "district"
    assert index_name("fhfa:1") == "fhfa:1"  # one that a newer list left out


def test_the_areas_somebody_may_mean() -> None:
    dallas = "Dallas-Plano-Irving, TX (MSAD)"
    assert areas_like("Dallas, TX")[0] == areas_like("plano")[0] == [dallas]
    assert areas_like("Dallas, Texas") == ([dallas], [])  # the state by its name isn't read
    named, texas = areas_like("Nowhere, tx")  # all of the state's
    assert named == []
    assert dallas in texas and len(texas) > 5
    assert all(", TX" in name or "-TX" in name for name in texas)
    assert len(areas_like("Portland")[0]) == 2 and len(areas_like("Portland, ME")[0]) == 1
    assert areas_like("Nowhere") == areas_like("--") == areas_like("Nowhere, ZZ") == ([], [])


def _files(tmp_path: Path, district: int) -> tuple[Path, Path]:
    book = openpyxl.Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["שם יישוב", "סמל יישוב", "שם יישוב באנגלית", "סמל מחוז"])
    sheet.append(["עיר  לדוגמה", 1, "Invented - Town", district])
    sheet.append(["אזור לדוגמה", 2, None, 2])  # land of no town
    book.save(tmp_path / "towns.xlsx")
    (tmp_path / "areas.csv").write_text('"Invented, XX",12345,2020,1,-,-\n', encoding="utf-8")
    return tmp_path / "towns.xlsx", tmp_path / "areas.csv"


def test_the_lists_are_built_from_the_two_files(tmp_path: Path) -> None:
    assert build(*_files(tmp_path, 4)) == {
        "towns": [("עיר לדוגמה", "Invented-Town", 4)],
        "areas": {"12345": "Invented, XX"},
    }
    with pytest.raises(ValueError, match="unknown district 9"):
        build(*_files(tmp_path, 9))


def test_the_same_town_by_any_of_its_names() -> None:
    for a, b in [("חיפה", "Haifa"), ("תל אביב-יפו", "Tel Aviv"), ("Acre", "עכו"),
                 ("Nowhere", "nowhere"),
                 ("פתח תקוה", "Petah Tikva")]:  # fmt: skip
        assert same_town(a, b) and same_town(b, a), a
    for a, b in [("חיפה", "Acre"), ("Nowhere", "Haifa"), ("Nowhere", "Elsewhere"), ("-", "--")]:
        assert not same_town(a, b) and not same_town(b, a), a
