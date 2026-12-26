"""Where the readers outside `importers/` failed (`LocatedError.location`) and what each knows
(`VOCABULARY`): the track files, the Maya price file and the TASE catalogs (Phase 11b follow-up
to PR C). Synthetic files only. A location is proven by feeding it to the matching
`tik.diagnostics` reader and finding the failing row or element there."""

from __future__ import annotations

import csv
import io
from datetime import date
from pathlib import Path

import pytest

from tik.diagnostics import GridLocation, XmlLocation, mask_text
from tik.importers.base import LocatedError, ReportFile, located
from tik.importers.vocabulary import PARSER_VOCABULARIES, known_vocabulary
from tik.marketdata import catalog, fund_catalog, maya, tase_history
from tik.marketdata import pension_tracks as pt

from .marketdata.test_maya import file as maya_file
from .marketdata.test_maya import row as maya_row
from .synthetic import make_synthetic as ms
from .test_parser_locations import assert_points_at, assert_xml_points_at

TODAY = date(2026, 11, 27)
TRACKS = ("pension_tracks", "maya", "catalog", "fund_catalog")
SYN = Path(__file__).parent / "synthetic"


def csv_rows(data: bytes) -> list[list[object]]:
    return [list(r) for r in csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""))]


def fails_at(data: bytes, loc: object, vocab: frozenset[str], name: str = "f.csv") -> None:
    """`loc` makes `read_grid` show the masked row the reader objected to."""
    assert_points_at(ReportFile(name, data), loc, csv_rows(data), vocab)


# --- the errors carry a location, like ParseError ---------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        pt.TrackError("x"),
        maya.MayaError("x"),
        catalog.CatalogError("x"),
        fund_catalog.FundCatalogError("x"),
    ],
)
def test_the_readers_errors_are_located_errors_with_their_own_bases(
    error: LocatedError,
) -> None:
    assert isinstance(error, LocatedError)
    assert (error.location, error.gap) == (None, None)
    assert isinstance(error, ValueError | RuntimeError)
    with pytest.raises(type(error)) as caught, located(GridLocation(4)):
        raise error
    assert caught.value.location == GridLocation(4)


# --- vocabularies ------------------------------------------------------------------------------


@pytest.mark.parametrize("name", TRACKS)
def test_the_readers_are_in_the_combined_vocabulary(name: str) -> None:
    assert name in PARSER_VOCABULARIES  # hygiene (normalized, no digit) is tested for every entry
    assert PARSER_VOCABULARIES[name] <= known_vocabulary()


def test_each_readers_labels_survive_masking_and_values_do_not() -> None:
    tracks, mix = PARSER_VOCABULARIES["pension_tracks"], PARSER_VOCABULARIES["pension_tracks"]
    assert mask_text("FUND_ID", tracks) == "FUND_ID"
    assert mask_text("ID_MASLUL_RISHUY", mix) == "ID_MASLUL_RISHUY"
    assert mask_text("מחיר פדיון", PARSER_VOCABULARIES["maya"]) == "מחיר פדיון"
    assert mask_text("Last Price (0.01 ILS)", PARSER_VOCABULARIES["catalog"]) == (
        "Last Price (9.99 ILS)"
    )
    assert mask_text("Management Fee", PARSER_VOCABULARIES["fund_catalog"]) == "Management Fee"
    for name in TRACKS:
        assert mask_text("Dana Levi", PARSER_VOCABULARIES[name]) == "\u20399\u203a"


# --- track CSV ---------------------------------------------------------------------------------


def track_csv_error(lines: list[str]) -> pt.TrackError:
    data = "\r\n".join(lines).encode("utf-8-sig")
    with pytest.raises(pt.TrackError) as caught:
        _, rows = pt.parse_csv(data, TODAY)
        list(rows)
    fails_at(data, caught.value.location, PARSER_VOCABULARIES["pension_tracks"])
    return caught.value


def test_track_csv_row_location_round_trips_through_read_grid() -> None:
    lines = ms.tracks_csv("pensia", ms.PENSIA_2023).decode("utf-8-sig").splitlines()
    lines[2] = lines[2].replace(",202312,", ",202313,", 1)  # the second data row
    e = track_csv_error(lines)
    assert e.reason == "month"
    assert e.location == GridLocation(2)  # the header is row 0


def test_track_csv_location_counts_blank_lines() -> None:
    lines = ms.tracks_csv("pensia", ms.PENSIA_2023).decode("utf-8-sig").splitlines()
    lines[1:1] = ["", ""]
    lines[3] = lines[3].replace(",1500.5,", ",abc,", 1)
    e = track_csv_error(lines)
    assert (e.reason, e.location) == ("number", GridLocation(3))


def test_track_csv_column_count_is_located() -> None:
    lines = ms.tracks_csv("gemel", ms.GEMEL_2023).decode("utf-8-sig").splitlines()
    lines[1] += ",7"
    assert track_csv_error(lines).location == GridLocation(1)


def test_track_file_errors_about_the_whole_file_have_no_location() -> None:
    with pytest.raises(pt.TrackError) as caught:
        pt.parse_csv(b"FUND_ID,x\r\n", TODAY)
    assert caught.value.location is None


# --- track XML ---------------------------------------------------------------------------------


def mix_error(text: str) -> tuple[pt.TrackError, bytes]:
    data = text.encode()
    with pytest.raises(pt.TrackError) as caught:
        pt.parse_mix(data, TODAY)
    return caught.value, data


def test_mix_row_error_points_at_the_row_element() -> None:
    text = ms.pensia_mix_xml().decode().replace(">30.75<", ">x<", 1)
    e, data = mix_error(text)
    assert e.reason == "xml_number"
    element = assert_xml_points_at(data, e.location, PARSER_VOCABULARIES["pension_tracks"])
    assert element.tag == "ROW"
    assert element.findtext("ACHUZ_SUG_NECHES") == "x"


def test_mix_structure_error_points_at_the_element() -> None:
    text = ms.pensia_mix_xml().decode().replace("<ROW/>", "<OTHER/>")
    e, data = mix_error(text)
    element = assert_xml_points_at(data, e.location, PARSER_VOCABULARIES["pension_tracks"])
    assert element.tag == "OTHER"


def test_mix_sum_error_points_at_the_first_row_of_the_track_month() -> None:
    off = tuple((c, n, p if c != 4705 else "31.5") for c, n, p in ms.MIX_MAIN)
    e, data = mix_error(ms.pensia_mix_xml(main=off).decode())
    assert e.reason == "mix_sum"
    element = assert_xml_points_at(data, e.location, PARSER_VOCABULARIES["pension_tracks"])
    assert (element.tag, element.findtext("ID_MASLUL_RISHUY")) == ("ROW", "1001")
    assert isinstance(e.location, XmlLocation)


def test_mix_errors_about_the_whole_file_have_no_location() -> None:
    e, _ = mix_error("<ROOT><ROW/></ROOT>")
    assert (e.reason, e.location) == ("no_rows", None)


# --- Maya price file ---------------------------------------------------------------------------


def maya_error(data: bytes) -> maya.MayaError:
    with pytest.raises(maya.MayaError) as caught:
        maya.parse(data)
    return caught.value


def test_maya_row_location_round_trips_through_read_grid() -> None:
    data = maya_file(maya_row(), maya_row(day="13.03.2024", price="abc"))
    e = maya_error(data)
    assert e.location == GridLocation(2)  # the header is row 0
    fails_at(data, e.location, PARSER_VOCABULARIES["maya"])


@pytest.mark.parametrize(
    ("rows", "row_no"),
    [
        (["1,2,3"], 1),  # columns
        ([maya_row(number="abc")], 1),
        ([maya_row(day="14.03.2999")], 1),
        ([maya_row(), maya_row(price="101")], 2),  # a second price for the day
    ],
)
def test_maya_errors_in_a_row_point_at_it(rows: list[str], row_no: int) -> None:
    data = maya_file(*rows)
    e = maya_error(data)
    assert e.location == GridLocation(row_no)
    fails_at(data, e.location, PARSER_VOCABULARIES["maya"])


def test_maya_file_level_errors_have_no_location() -> None:
    assert maya_error(maya_file()).location is None  # no prices
    assert maya_error(b"a,b\r\n").location is None  # unknown header


def test_a_maya_fee_error_still_keeps_the_prices_and_raises_nothing() -> None:
    bad = "07654321,14.03.2024,100.50,100.50,oops,1,0.05,0"
    parsed = maya.parse(maya_file(bad))
    assert parsed.fee_error_line == 2 and parsed.prices


# --- a bond's price history from TASE's site ---------------------------------------------------


def test_tase_history_errors_point_at_the_row() -> None:
    data = ms.tase_history_csv().replace(b"13/03/2024,", b"99/03/2024,")
    with pytest.raises(tase_history.TaseFileError) as caught:
        tase_history.parse(data)
    assert caught.value.location == GridLocation(4)  # after the title, the dates and the header
    fails_at(data, caught.value.location, PARSER_VOCABULARIES["tase_history"])


# --- TASE market-data download (ticker catalog) -----------------------------------------------


def listing_file(tmp_path: Path, as_of: str, header: str) -> Path:
    path = tmp_path / "d.csv"
    path.write_text(f"Title,,\r\n{as_of}\r\n{header}\r\nx,1,2\r\n", encoding="utf-8")
    return path


def test_catalog_header_and_date_errors_point_at_their_rows(tmp_path: Path) -> None:
    path = listing_file(tmp_path, "As of 31/02/2026", "Name,Security No,Last Price (0.01 ILS)")
    with pytest.raises(catalog.CatalogError) as caught:
        catalog.read_listings(path)
    assert caught.value.location == GridLocation(1)
    fails_at(path.read_bytes(), caught.value.location, PARSER_VOCABULARIES["catalog"])

    path = listing_file(tmp_path, "As of 02/03/2026", "Name,Security No")
    with pytest.raises(catalog.CatalogError) as caught:
        catalog.read_listings(path)
    assert caught.value.location == GridLocation(2)
    fails_at(path.read_bytes(), caught.value.location, PARSER_VOCABULARIES["catalog"])

    path = listing_file(tmp_path, "As of 02/03/2026", "Name,Security No,Last Price (0.01 ILS)")
    with pytest.raises(catalog.CatalogError) as caught:  # neither a symbol nor a manager column
        catalog.read_listings(path)
    assert caught.value.location == GridLocation(2)


def test_catalog_download_that_is_not_one_has_no_location(tmp_path: Path) -> None:
    path = tmp_path / "d.csv"
    path.write_text("a\r\nb\r\n", encoding="utf-8")
    with pytest.raises(catalog.CatalogError) as caught:
        catalog.read_listings(path)
    assert caught.value.location is None


# --- TASE fund downloads (fund catalog) --------------------------------------------------------


def fund_error(
    tmp_path: Path, name: str, old: str, new: str
) -> tuple[Path, fund_catalog.FundCatalogError]:
    data = (SYN / name).read_bytes().replace(old.encode(), new.encode(), 1)
    assert data != (SYN / name).read_bytes(), "the edit didn't apply"
    path = tmp_path / name
    path.write_bytes(data)
    with pytest.raises(fund_catalog.FundCatalogError) as caught:
        fund_catalog.read_file(path)
    return path, caught.value


def first_data_cell(name: str, column: str, kind_rows_from: int) -> str:
    rows = csv_rows((SYN / name).read_bytes())
    header = rows[kind_rows_from - 1]
    return str(rows[kind_rows_from][header.index(column)])


def test_fund_catalog_mutual_row_error_points_at_the_row(tmp_path: Path) -> None:
    name = "tase_mutual_funds.csv"
    number = first_data_cell(name, "Fund Number", 1)
    path, e = fund_error(tmp_path, name, number, "x" + number)
    assert "bad security number" in str(e)
    assert e.location == GridLocation(1)
    fails_at(path.read_bytes(), e.location, PARSER_VOCABULARIES["fund_catalog"])


def test_fund_catalog_listing_row_and_date_line(tmp_path: Path) -> None:
    name = "tase_etfs.csv"
    number = first_data_cell(name, "Security No", 3)
    path, e = fund_error(tmp_path, name, number, "x" + number)
    assert e.location == GridLocation(3)  # title, date line and header are rows 0 to 2
    fails_at(path.read_bytes(), e.location, PARSER_VOCABULARIES["fund_catalog"])

    path, e = fund_error(tmp_path, name, "As of ", "On ")
    assert "'As of' date" in str(e)
    assert e.location == GridLocation(1)


def test_fund_catalog_unknown_header_has_no_location(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text("a,b\r\n1,2\r\n", encoding="utf-8")
    with pytest.raises(fund_catalog.FundCatalogError) as caught:
        fund_catalog.read_file(path)
    assert caught.value.location is None
