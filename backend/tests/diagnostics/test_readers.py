"""Readers, `scrub` and `gap_band`: expected excerpts and one privacy test each, built from
invented names, account numbers, amounts, dates, an email and an ISIN (none contains a 9, so a
surviving digit can't pass for a masked one)."""

from __future__ import annotations

import io
import json
import re
import zipfile
from decimal import Decimal
from typing import Any
from xml.etree import ElementTree as ET

import pytest
import xlwt

from tests.synthetic import make_synthetic as ms  # first: it configures openpyxl
from tik.diagnostics import (
    GridLocation,
    JsonLocation,
    PdfLocation,
    XmlLocation,
    gap_band,
    read_grid,
    read_json,
    read_pdf,
    read_xml,
    scrub,
    vocabulary,
)

NAME_EN = "Dana Levi"
NAME_HE = "דנה כהן"
ACCOUNT = "12-345678"
ACCOUNT_LETTERS = "AB1234567"
AMOUNT = "1,234.50"
DATE = "31/12/2024"
EMAIL = "dana.levi@example.com"
ISIN = "IL0011234567"
SECRETS = [NAME_EN, NAME_HE, "Dana", "Levi", "כהן", ACCOUNT, "345678", ACCOUNT_LETTERS]
SECRETS += ["1,234", "234.50", "example", "IL00", "1234567", "2024", "31/12"]
VOCAB = vocabulary(["Date", "Amount", "Description", "Account", "Security", "Sheet one"])
MARK = re.compile("‹\\d+›")


# Integers that are structural: indexes, counts and sizes. Anything else must be a masked string.
INT_KEYS = {
    "children",
    "row",
    "rows",
    "columns",
    "page",
    "pages",
    "line",
    "index",
    "size",
    "column",
    "pieces",
}
COUNT_MAPS = {"tags", "labels", "pieces_per_page"}  # their values are counts of masked keys


def strings(node: Any, key: str = "", parent: str = "") -> list[str]:
    """Every string in an excerpt (keys too); integers and floats only where structural."""
    out: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            out.append(str(k))
            out += strings(v, str(k), key)
    elif isinstance(node, list):
        for v in node:
            out += strings(v, key, parent)
    elif isinstance(node, str):
        out.append(node)
    elif isinstance(node, bool) or node is None:
        pass
    elif isinstance(node, float):
        assert key in {"x", "y"}, f"a float outside a position: {key}"
    elif isinstance(node, int):
        assert key in INT_KEYS or parent in COUNT_MAPS or key in COUNT_MAPS, (key, parent)
    return out


def assert_private(excerpt: dict[str, Any]) -> None:
    json.dumps(excerpt)  # serializable
    for text in strings(excerpt):
        rest = MARK.sub("", text)
        assert not re.search(r"[0-8]", rest), text  # only the mask digit 9 may remain
        for secret in SECRETS:
            assert secret not in text, text


ROWS = [
    ["Date", "Description", "Amount", "Account"],
    [DATE, NAME_EN, AMOUNT, ACCOUNT],
    [DATE, NAME_HE, f"({AMOUNT})", ACCOUNT_LETTERS],
    [DATE, EMAIL, AMOUNT, ISIN],
    ["", "", "", ""],
]


def xlsx_bytes() -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Sheet one"
    for r in ROWS:
        ws.append(r)
    ws2 = wb.create_sheet(NAME_EN)
    ws2.append(["x", NAME_HE])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def xls_bytes() -> bytes:
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("Sheet one")
    for i, r in enumerate(ROWS):
        for j, c in enumerate(r):
            ws.write(i, j, c)
    ws.write(6, 0, 1234.5)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def csv_bytes() -> bytes:
    return "\n".join(",".join(f'"{c}"' for c in r) for r in ROWS).encode()


def zip_bytes() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("ledgers_Dana.csv", csv_bytes())
        zf.writestr("notes.txt", "ignored")
        zf.writestr("other.csv", "Date,Amount\n31/12/2024,5\n")
    return out.getvalue()


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("r.xlsx", xlsx_bytes()),
        ("r.xls", xls_bytes()),
        ("r.csv", csv_bytes()),
        ("r.zip", zip_bytes()),
    ],
)
def test_grid_privacy(name: str, data: bytes) -> None:
    loc = GridLocation(row=2, sheet="Sheet one", member="ledgers_Dana.csv")
    for location in (None, loc):
        excerpt = read_grid(data, name, VOCAB, location).to_dict()
        assert excerpt["failed"] is None
        assert_private(excerpt)


def test_grid_window_header_and_labels() -> None:
    excerpt = read_grid(csv_bytes(), "r.csv", VOCAB, GridLocation(row=2)).to_dict()
    sheet = excerpt["members"][0]["sheets"][0]
    assert (sheet["rows"], sheet["columns"]) == (5, 4)
    assert sheet["header"]["cells"] == ["Date", "Description", "Amount", "Account"]
    assert [r["row"] for r in sheet["window"]] == [0, 1, 2, 3, 4]
    assert [r["row"] for r in sheet["window"] if r["failing"]] == [2]
    assert sheet["window"][2]["cells"] == ["DD/MM/YYYY", "‹7›", "(9,999.99)", "AA9999999"]
    assert sheet["labels"]["Date"] == 1
    assert sheet["labels"]["DD/MM/YYYY"] == 3
    assert "AA9999999999" in sheet["labels"]


def test_grid_without_location_has_no_rows() -> None:
    sheet = read_grid(xlsx_bytes(), "r.xlsx", VOCAB).to_dict()["members"][0]["sheets"][0]
    assert sheet["window"] == []
    assert sheet["name"] == "Sheet one"


def test_grid_picks_sheet_and_masks_unknown_sheet_name() -> None:
    data = xlsx_bytes()
    loc = GridLocation(row=0, sheet=NAME_EN)
    sheets = read_grid(data, "r.xlsx", VOCAB, loc).to_dict()["members"][0]["sheets"]
    assert sheets[0]["window"] == []
    assert sheets[1]["window"][0]["cells"] == ["\u20391\u203a", "\u20397\u203a"]
    assert sheets[1]["name"] == "‹9›"


def test_grid_zip_selects_member() -> None:
    data = zip_bytes()
    loc = GridLocation(row=0, member="other.csv")
    members = read_grid(data, "r.zip", VOCAB, loc).to_dict()["members"]
    assert [bool(m["sheets"][0]["window"]) for m in members] == [False, True]
    assert len(members) == 2  # notes.txt isn't a grid


def test_grid_failures_name_the_type_only() -> None:
    for name, data in [("r.xlsx", b"junk"), ("r.xls", b"junk"), ("r.zip", b"junk"), ("r.txt", b"")]:
        excerpt = read_grid(data, name, VOCAB, GridLocation(row=1)).to_dict()
        failed = excerpt["failed"] or excerpt["members"][0]["failed"]
        assert failed and re.fullmatch(r"\w+", failed)


def test_grid_latin1_csv() -> None:
    assert read_grid("Date\n\xe9".encode("latin-1"), "r.csv", VOCAB).to_dict()["failed"] is None


def test_grid_too_large_members(monkeypatch: pytest.MonkeyPatch) -> None:
    from tik.diagnostics import grid_reader

    monkeypatch.setattr(grid_reader, "_MAX_MEMBER_BYTES", 10)
    members = read_grid(zip_bytes(), "r.zip", VOCAB).to_dict()["members"]
    assert members[0]["failed"] == "TooLarge"
    monkeypatch.setattr(grid_reader, "_MAX_MEMBER_BYTES", 10**9)
    first = zipfile.ZipFile(io.BytesIO(zip_bytes())).infolist()[0].file_size
    monkeypatch.setattr(grid_reader, "_MAX_TOTAL_BYTES", first + 1)
    members = read_grid(zip_bytes(), "r.zip", VOCAB).to_dict()["members"]
    assert members[0]["failed"] is None and members[-1]["failed"] == "TooLarge"


def test_grid_zip_total_counts_only_members_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from tik.diagnostics import grid_reader

    sizes = {i.filename: i.file_size for i in zipfile.ZipFile(io.BytesIO(zip_bytes())).infolist()}
    # The first csv is over the member cap, so it is not read and must not use up the total.
    monkeypatch.setattr(grid_reader, "_MAX_MEMBER_BYTES", sizes["ledgers_Dana.csv"] - 1)
    monkeypatch.setattr(grid_reader, "_MAX_TOTAL_BYTES", sizes["other.csv"])
    members = read_grid(zip_bytes(), "r.zip", VOCAB).to_dict()["members"]
    assert [m["failed"] for m in members] == ["TooLarge", None]


def test_grid_label_map_stops_at_the_cell_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from tik.diagnostics import grid_reader

    monkeypatch.setattr(grid_reader, "_MAX_LABEL_CELLS", 4)
    data = "\n".join(f"w{'x' * i},w{'y' * i}" for i in range(1, 30)).encode()
    sheet = read_grid(data, "r.csv", VOCAB).to_dict()["members"][0]["sheets"][0]
    assert sum(sheet["labels"].values()) == 4  # the first two rows only, not all 29


def test_grid_sheet_not_found_gives_no_rows() -> None:
    loc = GridLocation(row=1, sheet="No such sheet")
    sheets = read_grid(xlsx_bytes(), "r.xlsx", VOCAB, loc).to_dict()["members"][0]["sheets"]
    assert all(s["window"] == [] and s["sheet_not_found"] for s in sheets)


def test_grid_zip_without_member_gives_shapes_only() -> None:
    members = read_grid(zip_bytes(), "r.zip", VOCAB, GridLocation(row=1)).to_dict()["members"]
    assert all(m["sheets"][0]["window"] == [] and m["sheets"][0]["rows"] for m in members)


def test_grid_many_huge_cells_is_fast() -> None:
    import time

    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    for i in range(40):
        ws.append(["x" * 30_000 + str(i % 3)] * 5)
    out = io.BytesIO()
    wb.save(out)
    start = time.perf_counter()
    read_grid(out.getvalue(), "r.xlsx", VOCAB, GridLocation(row=3))
    assert time.perf_counter() - start < 30  # minutes before the fix; loose for a loaded machine


def test_locations_to_dict() -> None:
    from tik.diagnostics import Location  # noqa: F401

    assert GridLocation(1, "s", 2, "m").to_dict() == {
        "kind": "grid", "member": "m", "sheet": "s", "row": 1, "column": 2,
    }  # fmt: skip
    assert PdfLocation(1, 2, "lines").to_dict() == {
        "kind": "pdf", "page": 1, "line": 2, "basis": "lines",
    }  # fmt: skip
    assert XmlLocation((1, 2)).to_dict() == {"kind": "xml", "path": [1, 2]}
    assert JsonLocation(("a", 1)).to_dict() == {"kind": "json", "path": ["a", 1]}


# --- PDF -------------------------------------------------------------------------------------


def pdf_bytes() -> bytes:
    lines = [
        ["Date\tAmount", f"Account\t{ACCOUNT}", f"{NAME_EN}\t{AMOUNT}", f"{DATE}\t{NAME_HE}"],
        ["Date", f"{EMAIL} {ISIN}"],
    ]
    return ms._pdf(lines)


def test_pdf_privacy_and_positions() -> None:
    data = pdf_bytes()
    for location in (None, PdfLocation(page=0, line=2), PdfLocation(page=1, line=0)):
        excerpt = read_pdf(data, VOCAB, location).to_dict()
        assert excerpt["failed"] is None
        assert_private(excerpt)
    excerpt = read_pdf(data, VOCAB, PdfLocation(page=0, line=2)).to_dict()
    assert excerpt["pages"] == 2
    assert [ln["line"] for ln in excerpt["lines"]] == [0, 1, 2, 3]
    failing = [ln for ln in excerpt["lines"] if ln["failing"]]
    assert len(failing) == 1
    assert failing[0]["pieces"][0]["x"] == 40.0
    assert read_pdf(data, VOCAB).to_dict()["lines"] == []


def test_pdf_lines_basis_has_no_positions() -> None:
    data = pdf_bytes()
    excerpt = read_pdf(data, VOCAB, PdfLocation(0, 1, "lines")).to_dict()
    assert excerpt["basis"] == "lines"
    assert [ln["line"] for ln in excerpt["lines"]] == [0, 1, 2, 3]
    assert all(p["x"] is None and p["y"] is None for ln in excerpt["lines"] for p in ln["pieces"])
    assert_private(excerpt)
    assert excerpt["lines"][1]["pieces"][0]["text"].startswith("A")


def test_pdf_cells_basis_matches_the_importers_rows() -> None:
    from tik.importers.base import ReportFile

    data = pdf_bytes()
    rows = ReportFile("r.pdf", data).pdf_cells
    excerpt = read_pdf(data, VOCAB, PdfLocation(0, 0)).to_dict()
    assert [len(ln["pieces"]) for ln in excerpt["lines"]] == [len(r) for r in rows[:3]]
    assert excerpt["lines"][0]["failing"]


def test_pdf_from_global_index() -> None:
    assert PdfLocation.from_global("cells", 0, [4, 3]) == PdfLocation(0, 0, "cells")
    assert PdfLocation.from_global("lines", 5, [4, 3]) == PdfLocation(1, 1, "lines")
    assert PdfLocation.from_global("cells", 7, [4, 3]) is None
    assert PdfLocation.from_global("cells", -1, [4, 3]) is None


def test_pdf_encrypted_without_open_password() -> None:
    import pypdf

    writer = pypdf.PdfWriter()
    writer.add_blank_page(100, 100)
    writer.encrypt("pw")
    out = io.BytesIO()
    writer.write(out)
    assert read_pdf(out.getvalue(), VOCAB).to_dict()["failed"] == "Encrypted"


def test_pdf_failure_and_not_a_pdf() -> None:
    assert read_pdf(b"%PDF-1.4 junk", VOCAB).to_dict()["failed"]


# --- XML -------------------------------------------------------------------------------------

XML = (
    f'<Report name="{NAME_EN}"><Account id="{ACCOUNT}" Amount="{AMOUNT}">'
    f'<Trade isin="{ISIN}" date="20240131" holder="{EMAIL}"/>'
    f'<Trade isin="{ISIN}" Date="{DATE}">{NAME_HE}</Trade>'
    f"<Trade Amount='{AMOUNT}'/><Trade/><Trade/><Trade/></Account></Report>"
).encode()


def test_xml_privacy_and_shape() -> None:
    root = ET.fromstring(XML)
    trade = root[0][1]
    location = XmlLocation.of(root, trade)
    assert location == XmlLocation((0, 1))
    for loc in (None, location, XmlLocation(()), XmlLocation((0,))):
        excerpt = read_xml(XML, VOCAB, loc).to_dict()
        assert excerpt["failed"] is None
        assert_private(excerpt)
    excerpt = read_xml(XML, VOCAB, location).to_dict()
    assert excerpt["path"] == ["‹6›", "Account", "‹5›"]
    assert [n["index"] for n in excerpt["nodes"]] == [0, 1, 2, 3]
    assert [n["failing"] for n in excerpt["nodes"]] == [False, True, False, False]
    assert excerpt["nodes"][1]["attributes"]["Date"] == "DD/MM/YYYY"
    assert read_xml(XML, VOCAB).to_dict()["tags"]


def test_xml_location_of_missing_element_and_bad_path() -> None:
    root = ET.fromstring(XML)
    assert XmlLocation.of(root, ET.Element("x")) is None
    assert XmlLocation.of(root, root) == XmlLocation(())
    assert read_xml(XML, VOCAB, XmlLocation((9, 9))).to_dict()["failed"] == "IndexError"
    assert read_xml(b"<a", VOCAB).to_dict()["failed"] == "ParseError"


def test_xml_masked_attribute_names_do_not_collide() -> None:
    data = b'<r><e aa="1" bb="2"/></r>'
    node = read_xml(data, VOCAB, XmlLocation((0,))).to_dict()["nodes"][0]
    assert len(node["attributes"]) == 2


# --- JSON ------------------------------------------------------------------------------------


def json_bytes() -> bytes:
    return json.dumps(
        {
            "error": [],
            "result": {
                NAME_EN: [{"Amount": AMOUNT, "email": EMAIL, "isin": ISIN, "ok": True, "n": None}],
                "Date": {"when": DATE, "balance": 1234.5, "count": 12, "acc": ACCOUNT},
            },
        }
    ).encode()


def test_json_privacy_and_shape() -> None:
    data = json_bytes()
    locations = [
        None,
        JsonLocation(("result", NAME_EN, 0)),
        JsonLocation(("result", "Date")),
        JsonLocation(()),
    ]
    for location in locations:
        excerpt = read_json(data, VOCAB, location).to_dict()
        assert excerpt["failed"] is None
        assert_private(excerpt)
    excerpt = read_json(data, VOCAB, JsonLocation(("result", "Date"))).to_dict()
    assert excerpt["path"] == ["‹6›", "Date"]
    pairs = {p["key"]: p["value"] for p in excerpt["value"]["object"]}
    assert pairs["‹4›"] == "DD/MM/YYYY"
    assert pairs["‹7›"] == "9999.9"
    overview = read_json(data, VOCAB).to_dict()["value"]
    assert overview["size"] == 2


def test_json_failures_and_depth() -> None:
    assert read_json(b"{", VOCAB).to_dict()["failed"] == "JSONDecodeError"
    assert read_json(b"{}", VOCAB, JsonLocation(("a",))).to_dict()["failed"] == "KeyError"
    deep = json.dumps({"a": {"b": {"c": {"d": {"e": [1, 2]}}}}}).encode()
    value = read_json(deep, VOCAB, JsonLocation(())).to_dict()["value"]
    assert "object" in value
    assert read_json(b"[1,2,3]", VOCAB, JsonLocation((1,))).to_dict()["path"] == ["[]"]
    assert read_json(b"7", VOCAB).to_dict()["value"] == {"type": "number"}


# --- scrub and gap ---------------------------------------------------------------------------


def _boom(secret: str) -> None:
    local_secret = secret  # noqa: F841 - a local value that must not come out
    err = ValueError(f"bad cell {secret} {AMOUNT}", secret, NAME_HE)
    err.add_note(f"note: {EMAIL} {ISIN}")
    raise err


def test_scrub_privacy_and_shape() -> None:
    try:
        try:
            _boom(f"{NAME_EN} {ACCOUNT}")
        except ValueError as inner:
            raise RuntimeError(f"wrapped {EMAIL}") from inner
    except RuntimeError as exc:
        out = scrub(exc)
    json.dumps(out)
    assert out["type"] == "RuntimeError"
    assert out["cause"]["type"] == "ValueError"
    frames = out["cause"]["frames"]
    assert frames[-1]["function"] == "_boom"
    assert frames[-1]["file"] == "<external>"  # the test is outside the tik package
    text = json.dumps(out, ensure_ascii=False)
    for secret in [*SECRETS, EMAIL, ISIN, "wrapped", "bad cell", "note:", "local_secret"]:
        assert secret not in text


def test_scrub_context_suppress_group_cycle_and_package_frames() -> None:
    from tik.importers.workbook import WorkbookError, read_xlsx

    try:
        read_xlsx(io.BytesIO(b"junk"))
    except WorkbookError as exc:
        out = scrub(exc)
    assert out["type"] == "tik.importers.workbook.WorkbookError"
    assert out["frames"][-1]["file"] == "importers/workbook.py"
    assert out["cause"]["type"] == "zipfile.BadZipFile"

    try:
        try:
            raise KeyError("a")
        except KeyError:
            raise OSError("b")  # noqa: B904 - the implicit context is the point
    except OSError as exc:
        assert scrub(exc)["context"]["type"] == "KeyError"

    try:
        try:
            raise KeyError("a")
        except KeyError:
            raise OSError("b") from None
    except OSError as exc:
        assert "context" not in scrub(exc)

    a, b = ValueError("a"), ValueError("b")
    a.__cause__, b.__cause__ = b, a
    assert scrub(a)["cause"]["cause"]["cycle"] is True

    group = ExceptionGroup("g", [ValueError(NAME_EN), TypeError("t")])
    out = scrub(group)
    assert [m["type"] for m in out["members"]] == ["ValueError", "TypeError"]
    assert NAME_EN not in json.dumps(out)

    chain: BaseException = ValueError("0")
    for i in range(20):
        nxt = ValueError(str(i))
        nxt.__cause__ = chain
        chain = nxt
    depth, node = 0, scrub(chain)
    while "cause" in node:
        node, depth = node["cause"], depth + 1
    assert node.get("truncated") is True
    assert depth <= 8


def test_scrub_budget_bounds_shared_and_nested_groups() -> None:
    leaf = ValueError("x")
    node: BaseException = ExceptionGroup("g", [leaf, leaf, leaf, leaf])
    for _ in range(6):
        node = ExceptionGroup("g", [node, node, node, node, node, node, node, node])
    out = scrub(node)
    text = json.dumps(out)
    assert len(text) < 200_000
    assert text.count('"type"') <= 400
    wide = ExceptionGroup("w", [ValueError(str(i)) for i in range(150)])
    nested = ExceptionGroup("n", [ExceptionGroup("m", [wide]) for _ in range(5)])
    assert json.dumps(scrub(nested)).count('"type"') <= 400


def test_scrub_keeps_only_last_frames() -> None:
    def recurse(n: int) -> None:
        if n:
            recurse(n - 1)
        else:
            raise ValueError

    try:
        recurse(100)
    except ValueError as exc:
        assert len(scrub(exc)["frames"]) == 40


@pytest.mark.parametrize(
    ("gap", "band"),
    [
        ("0", "under_1"),
        ("0.99", "under_1"),
        ("-0.5", "under_1"),
        ("1", "up_to_100"),
        ("-100", "up_to_100"),
        ("100.00", "up_to_100"),
        ("100.01", "over_100"),
        ("-12345.67", "over_100"),
    ],
)
def test_gap_band(gap: str, band: str) -> None:
    assert gap_band(Decimal(gap), "ILS") == {"band": band, "currency": "ILS"}


@pytest.mark.parametrize("value", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_gap_band_non_finite_is_unknown(value: str) -> None:
    assert gap_band(Decimal(value), "ILS") == {"band": "unknown", "currency": "ILS"}


def test_gap_band_currency_and_float() -> None:
    assert gap_band(Decimal(5), "USD")["currency"] == "USD"
    assert gap_band(Decimal(5), "Dana Levi")["currency"] == "unknown"
    with pytest.raises(TypeError):
        gap_band(1.5, "ILS")  # type: ignore[arg-type]
