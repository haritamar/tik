"""The tolerant spreadsheet readers and the cell helpers."""

from __future__ import annotations

import contextlib
import io
import re
import signal
import time
import tracemalloc
import zipfile
from collections.abc import Callable
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
import xlrd
import xlwt

from tik.importers import base, workbook
from tik.importers.base import ParseError
from tik.importers.workbook import (
    Sheet,
    WorkbookError,
    WorkbookTooLargeError,
    _Budget,
    read_xls,
    read_xlsx,
)

NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def xlsx(sheet_xml: str, shared: list[str] | None = None, rels: bool = True) -> io.BytesIO:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            f'<workbook {NS} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships"><sheets><sheet name="S" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        if rels:
            zf.writestr(
                "xl/_rels/workbook.xml.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
                'relationships"><Relationship Id="rId1" Target="/xl/worksheets/sheet1.xml"/>'
                "</Relationships>",
            )
        if shared is not None:
            items = "".join(f"<si><r><t>{s}</t></r></si>" for s in shared)
            zf.writestr("xl/sharedStrings.xml", f"<sst {NS}>{items}</sst>")
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            f"<worksheet {NS}><sheetData>{sheet_xml}</sheetData></worksheet>",
        )
    out.seek(0)
    return out


def test_xlsx_cell_kinds() -> None:
    sheet_xml = (
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="b"><v>1</v></c>'
        '<c r="D1" t="str"><v>formula</v></c><c r="E1"><v>1.10</v></c>'
        '<c r="F1"><v> </v></c><c r="G1"><v>NaN</v></c><c r="H1" t="s"><v>9</v></c></row>'
        '<row r="3"><c><v>7</v></c><c t="inlineStr"><is><t>inline</t></is></c></row>'
    )
    (sheet,) = read_xlsx(xlsx(sheet_xml, shared=["shared"]))
    assert sheet.rows == [
        ["shared", None, "TRUE", "formula", D("1.10")],
        [],
        [D(7), "inline"],
    ]


def test_xlsx_dates_and_phonetic_runs() -> None:
    sheet_xml = '<row r="1"><c r="A1" t="d"><v>2025-01-05</v></c><c r="B1" t="s"><v>0</v></c></row>'
    shared = xlsx("", shared=[]).getvalue()  # just to keep the helper exercised
    assert shared
    out = io.BytesIO()
    with zipfile.ZipFile(xlsx(sheet_xml, shared=["x"])) as src, zipfile.ZipFile(out, "w") as dst:
        for name in src.namelist():
            data = src.read(name)
            if name == "xl/sharedStrings.xml":
                data = (
                    f"<sst {NS}><si><r><t>מנ</t></r><r><t>יה</t></r><rPh><t>phonetic</t></rPh></si>"
                    "</sst>"
                ).encode()
            dst.writestr(name, data)
    out.seek(0)
    (sheet,) = read_xlsx(out)
    assert sheet.rows == [["2025-01-05", "מניה"]]


def test_xlsx_reads_rows_cells_and_runs_only_where_the_format_puts_them() -> None:
    inner = '<row r="5"><c r="A5"><v>5</v></c></row>'
    sheet_xml = (
        f'<row r="1">{inner}<c r="A1"><v>1</v><c r="B1"><v>2</v></c></c>'
        '<extLst><c r="C1"><v>3</v></c></extLst>'
        '<c r="D1" t="inlineStr"><is><r><t>in</t><r><t>no</t></r></r><r><t>line</t></r></is></c>'
        "</row>"
    )
    (sheet,) = read_xlsx(xlsx(sheet_xml))
    assert sheet.rows == [[D(1), None, None, "inline"]]

    strings = xlsx('<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>', [])
    out = io.BytesIO()
    with zipfile.ZipFile(strings) as src, zipfile.ZipFile(out, "w") as dst:
        for name in src.namelist():
            data = src.read(name)
            if name == "xl/sharedStrings.xml":
                nested = "<si><t>nested</t></si>"
                data = (
                    f"<sst {NS}><si><t>one</t>{nested}</si><extLst>{nested}</extLst>"
                    "<si><r><t>t</t></r><r><t>wo</t></r></si></sst>"
                ).encode()
            dst.writestr(name, data)
    out.seek(0)
    (sheet,) = read_xlsx(out)
    assert sheet.rows == [["one", "two"]]


def test_xlsx_without_rels_and_empty() -> None:
    (sheet,) = read_xlsx(xlsx("", rels=False))
    assert sheet == Sheet("S", [])


def test_xlsx_and_xls_errors() -> None:
    with pytest.raises(WorkbookError):
        read_xlsx(io.BytesIO(b"nope"))
    with pytest.raises(WorkbookError):
        read_xls(b"nope")


def test_xls_cells(tmp_path: object) -> None:
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("A")
    ws.write(0, 0, "  ")
    ws.write(0, 1, True)
    ws.write(0, 2, 0.1)
    ws.write(0, 3, "x")
    buf = io.BytesIO()
    wb.save(buf)
    (sheet,) = read_xls(buf.getvalue())
    assert sheet.rows == [[None, "TRUE", D("0.1"), "x"]]


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("1,234.50", D("1234.50")),
        ("-0.25%", D("-0.25")),
        ("₪ 5", D(5)),
        ("-", None),
        ("  ", None),
        ("(1,234.50)", D("-1234.50")),
        ("1,234.50-", D("-1234.50")),
        ("12,345,678.9", D("12345678.9")),
        ("₪ 1,000", D(1000)),
        ("\N{MINUS SIGN}5", D(-5)),
        ("€5", D(5)),
        (None, None),
        (D(3), D(3)),
    ],
)
def test_number(cell: object, expected: D | None) -> None:
    assert base.number(cell) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "cell", ["abc", "NaN", "1.234,50", "12abc", "0,25", "12,5", "1,23", "1,2345"]
)
def test_number_rejects_unreadable_text(cell: str) -> None:
    with pytest.raises(ParseError):
        base.number(cell)


def test_date_helpers() -> None:
    assert base.excel_date(D(45658)) == date(2025, 1, 1)
    assert base.excel_date(None) is None
    for bad in (D("45658.5"), D(0)):
        with pytest.raises(ParseError):
            base.excel_date(bad)
    assert base.dmy_date("תאריך: 05.03.2025") == date(2025, 3, 5)
    assert base.dmy_date(None) is None
    for bad in ("no date", "31/02/2025"):
        with pytest.raises(ParseError):
            base.dmy_date(bad)


def test_security_number_and_require() -> None:
    assert base.security_number(D(1234567)) == "1234567"
    assert base.security_number(" 0012 ") == "12"
    assert base.security_number("-") is None
    for bad in (D("1.5"), "ABC"):
        with pytest.raises(ParseError):
            base.security_number(bad)
    with pytest.raises(ParseError):
        base.require_number(None, "x")


def test_table_helpers() -> None:
    sheet = Sheet("S", [["title"], ["a", "b"], [D(1)], [], [D(2), D(3)]])
    table = base.find_table(sheet, ["a", "b"])
    assert [i for i, _ in table.rows] == [2, 4]
    assert table.get([D(1)], "b") is None
    with pytest.raises(ParseError, match="missing column"):
        table.column("c")
    with pytest.raises(ParseError, match="header row"):
        base.find_table(sheet, ["zzz"])
    assert base.find_value(sheet, __import__("re").compile("nothing")) is None


def test_report_file_kinds() -> None:
    assert base.ReportFile("a.txt", b"x").sheets == []
    assert base.ReportFile("a.txt", b"x").csv_members == []
    assert base.ReportFile("a.xlsx", b"x").sheets == []
    assert base.ReportFile("a.zip", b"x").csv_members == []


# --- limits: a crafted file can't make tik allocate what it names ---------------------------


def cell(ref: str, v: str = "1") -> str:
    return f'<c r="{ref}"><v>{v}</v></c>'


@pytest.mark.parametrize(
    "sheet_xml",
    [
        f'<row r="1048577">{cell("A1048577")}</row>',  # one row past Excel's last
        f'<row r="{"9" * 5000}">{cell("A1")}</row>',  # not folded into an int first
        '<row r="1"><c r="XFE1"><v>1</v></c></row>',  # one column past XFD
        '<row r="1"><c r="' + "A" * 5000 + '1"><v>1</v></c></row>',
        '<row r="1048576"><c r="XFD1048576"><v>1</v></c></row>',  # the last cell: 17 billion slots
    ],
)
def test_xlsx_refuses_rows_and_columns_past_excels(sheet_xml: str) -> None:
    with pytest.raises(WorkbookTooLargeError):
        read_xlsx(xlsx(sheet_xml))


def test_xlsx_takes_the_last_row_and_column_when_little_is_padded() -> None:
    sheet = read_xlsx(xlsx(f'<row r="1">{cell("XFD1")}</row>'))[0]
    assert len(sheet.rows[0]) == 16_384 and sheet.rows[0][-1] == 1


def test_xlsx_counts_padding_before_allocating(monkeypatch: pytest.MonkeyPatch) -> None:
    """Many rows, each inside the limits, whose blanks together pass the cap."""
    monkeypatch.setattr(workbook, "MAX_CELLS", 1_000)
    rows = "".join(f'<row r="{i}">{cell(f"Z{i}")}</row>' for i in range(1, 60))  # 59 x (1 + 26)
    with pytest.raises(WorkbookTooLargeError, match="cells"):
        read_xlsx(xlsx(rows))
    few = "".join(f'<row r="{i}">{cell(f"Z{i}")}</row>' for i in range(1, 30))  # 29 x 27 < 1000
    assert len(read_xlsx(xlsx(few))[0].rows) == 29


def test_xlsx_counts_empty_rows_and_every_sheet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workbook, "MAX_CELLS", 1_000)
    with pytest.raises(WorkbookTooLargeError):  # two rows a million apart: the gap is padding
        read_xlsx(xlsx(f'<row r="1">{cell("A1")}</row><row r="1000000">{cell("A1")}</row>'))
    one = _Budget()
    workbook._parse_sheet(
        (
            f'<worksheet {NS}><sheetData><row r="1">{cell("Z1")}</row></sheetData></worksheet>'
        ).encode(),
        [],
        one,
    )
    assert one.cells == 27
    for _ in range(40):  # the budget is the workbook's: more sheets, more cells
        with contextlib.suppress(WorkbookTooLargeError):
            one.spend(27)
    with pytest.raises(WorkbookTooLargeError):
        one.spend(27)


def test_the_default_cap_is_far_above_a_real_report() -> None:
    rows = "".join(f'<row r="{i}">{cell(f"AZ{i}")}</row>' for i in range(1, 2001))
    assert len(read_xlsx(xlsx(rows))[0].rows) == 2000  # 2,000 rows x 52 columns, 4% of the cap


def test_xls_counts_cells_and_refuses_what_is_over_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    book = xlwt.Workbook()
    sh = book.add_sheet("S")
    for r in range(20):
        sh.write(r, 5, r)
    out = io.BytesIO()
    book.save(out)
    assert len(read_xls(out.getvalue())[0].rows) == 20
    monkeypatch.setattr(workbook, "MAX_CELLS", 100)  # 20 rows + 20 x 6 cells
    with pytest.raises(WorkbookTooLargeError):
        read_xls(out.getvalue())


def test_xls_limits_are_checked_on_the_sheet_size(monkeypatch: pytest.MonkeyPatch) -> None:
    book = xlwt.Workbook()
    book.add_sheet("S").write(30, 3, 1)
    out = io.BytesIO()
    book.save(out)
    monkeypatch.setattr(workbook, "MAX_ROWS", 10)
    with pytest.raises(WorkbookTooLargeError, match="rows"):
        read_xls(out.getvalue())
    monkeypatch.setattr(workbook, "MAX_ROWS", 1_048_576)
    monkeypatch.setattr(workbook, "MAX_COLUMNS", 2)
    with pytest.raises(WorkbookTooLargeError, match="columns"):
        read_xls(out.getvalue())


def test_a_workbook_over_the_cap_is_named_in_the_unrecognized_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tik.importers.base import ReportFile
    from tik.importers.detect import UnrecognizedFormatError, detect

    monkeypatch.setattr(workbook, "MAX_CELLS", 10)
    data = xlsx(f'<row r="1">{cell("Z1")}</row>').getvalue()
    file = ReportFile("big.xlsx", data)
    with pytest.raises(UnrecognizedFormatError, match="more than 10 cells"):
        detect(file)


# --- what costs nothing: empty rows at the end, empty cells far right -------------------------

SYNTHETIC = Path(__file__).parent / "synthetic"


def with_sheet_xml(data: bytes, change: Callable[[str], str]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as zin, zipfile.ZipFile(out, "w") as zout:
        for name in zin.namelist():
            body = zin.read(name)
            if name.startswith("xl/worksheets/sheet"):
                body = change(body.decode()).encode()
            zout.writestr(name, body)
    return out.getvalue()


def styled_far_right(xml: str) -> str:
    """An empty, styled cell at XFD and one past it at the end of every row."""
    return re.sub(
        r'(<row [^>]*?r="(\d+)"[^>]*>)(.*?)(</row>)',
        lambda m: f'{m[1]}{m[3]}<c r="XFD{m[2]}" s="1"/><c r="XFE{m[2]}" s="1"/>{m[4]}',
        xml,
        flags=re.S,
    )


def last_empty_row(xml: str) -> str:
    return xml.replace("</sheetData>", '<row r="1048576"/></sheetData>')


def values_only(sheets: list[Sheet]) -> list[tuple[str, list[list[object]]]]:
    out = []
    for sheet in sheets:
        rows = list(sheet.rows)
        while rows and not rows[-1]:
            rows.pop()
        out.append((sheet.name, rows))
    return out


@pytest.mark.parametrize("path", sorted(SYNTHETIC.glob("*.xlsx")), ids=lambda p: p.name)
@pytest.mark.parametrize(
    "change",
    [last_empty_row, styled_far_right, lambda x: last_empty_row(styled_far_right(x))],
    ids=["empty row at 1048576", "styled empty cells far right", "both"],
)
def test_empty_rows_and_cells_at_the_end_change_nothing(
    path: Path, change: Callable[[str], str]
) -> None:
    """A re-saved file may end with an empty row at the last row and carry styled cells to the
    last column: what it holds is what the file without them holds."""
    data = path.read_bytes()
    original = read_xlsx(io.BytesIO(data))
    changed = read_xlsx(io.BytesIO(with_sheet_xml(data, change)))
    assert values_only(changed) == values_only(original)


def test_a_few_trailing_empty_rows_are_kept_as_they_always_were() -> None:
    sheet = read_xlsx(xlsx(f'<row r="1">{cell("A1")}</row><row r="4"/>'))[0]
    assert sheet.rows == [[D(1)], [], [], []]


def test_an_empty_cell_far_right_is_ignored_but_a_value_there_is_refused() -> None:
    sheet = read_xlsx(xlsx(f'<row r="1">{cell("A1")}<c r="XFE1" s="3"/><c r="{"Z" * 9}1"/></row>'))
    assert sheet[0].rows == [[D(1)]]
    with pytest.raises(WorkbookTooLargeError, match="columns"):
        read_xlsx(xlsx(f'<row r="1">{cell("XFE1")}</row>'))


def test_row_zero_is_dropped_as_it_always_was() -> None:
    sheet = read_xlsx(xlsx(f'<row r="0">{cell("A1", "9")}</row><row r="1">{cell("A1")}</row>'))[0]
    assert sheet.rows == [[D(1)]]


@pytest.mark.parametrize("r", ["²", "١٢"])
def test_a_row_number_that_is_not_ascii_digits_is_a_clean_error(r: str) -> None:
    with pytest.raises(WorkbookError, match="isn't a number"):
        read_xlsx(xlsx(f'<row r="{r}">{cell("A1")}</row>'))


# --- a number's exponent can't hang a reader --------------------------------------------------


def within(seconds: int, call: Callable[[], object]) -> None:
    def alarm(*_: object) -> None:
        raise TimeoutError("took too long")

    old = signal.signal(signal.SIGALRM, alarm)
    signal.alarm(seconds)
    try:
        call()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


@pytest.mark.parametrize("number", ["1E+10000000", "1E+999999999999", "1E-10000000", "9E+401"])
def test_a_huge_exponent_is_refused_at_once(number: str) -> None:
    for kind in ("n", "s"):
        xml = f'<row r="1"><c r="A1" t="{kind}"><v>{number}</v></c></row>'
        with pytest.raises(WorkbookError):
            within(5, lambda xml=xml: read_xlsx(xlsx(xml, shared=["a"])))


def test_a_shared_string_index_is_checked_before_it_is_an_int() -> None:
    for idx in ("-1", "1", "2.9", "1E+2"):
        xml = f'<row r="1"><c r="A1" t="s"><v>{idx}</v></c></row>'
        within(5, lambda xml=xml: read_xlsx(xlsx(xml, shared=["a", "b"])))
    sheet = read_xlsx(xlsx('<row r="1"><c r="A1" t="s"><v>1.9</v></c></row>', shared=["a", "b"]))
    assert sheet[0].rows == [["b"]]  # main's int() truncation, kept


def test_numbers_within_excels_range_are_read() -> None:
    sheet = read_xlsx(xlsx(f'<row r="1">{cell("A1", "1E+308")}{cell("B1", "1E-300")}</row>'))[0]
    assert sheet.rows[0] == [D("1E+308"), D("1E-300")]
    assert read_xlsx(xlsx(f'<row r="1">{cell("A1", "0E+9999")}</row>'))[0].rows == [[D("0E+9999")]]


def test_xls_reads_a_path_and_names_a_sheet_xlrd_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = xlwt.Workbook()
    book.add_sheet("S").write(0, 0, 1)
    path = tmp_path / "a.xls"
    book.save(str(path))
    assert read_xls(path)[0].rows == [[D(1)]]

    def broken(self: object, index: int) -> None:
        raise xlrd.XLRDError("damaged sheet")

    monkeypatch.setattr(xlrd.Book, "sheet_by_index", broken)
    with pytest.raises(WorkbookError, match=r"not a readable \.xls"):
        read_xls(path)


def test_a_too_large_workbook_has_its_own_code_through_the_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.importers.detect import SpreadsheetTooLargeError, detect

    monkeypatch.setattr(workbook, "MAX_CELLS", 10)
    file = base.ReportFile("big.xlsx", xlsx(f'<row r="1">{cell("Z1")}</row>').getvalue())
    with pytest.raises(SpreadsheetTooLargeError):
        detect(file)


def test_rows_without_a_number_follow_each_other_and_text_in_a_number_cell_is_blank() -> None:
    sheet = read_xlsx(
        xlsx(f'<row>{cell("A1")}</row><row><c r="A2"><v>x</v></c>{cell("B2", "2")}</row>')
    )
    assert sheet[0].rows == [[D(1)], [None, D(2)]]


def test_trailing_empty_rows_never_use_up_the_budget() -> None:
    """One value and an empty row far below it, then a sheet of 3,000 x 20 values: read, as the
    old reader read it (the empty row is dropped past a few)."""
    book = io.BytesIO()
    big = "".join(
        f'<row r="{r}">' + "".join(cell(f"{chr(65 + c)}{r}") for c in range(20)) + "</row>"
        for r in range(1, 3001)
    )
    with zipfile.ZipFile(book, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            f'<workbook {NS} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships"><sheets><sheet name="A" sheetId="1" r:id="rId1"/>'
            '<sheet name="B" sheetId="2" r:id="rId2"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>',
        )
        one = f'<row r="1">{cell("A1")}</row><row r="245000"/>'
        zf.writestr(
            "xl/worksheets/sheet1.xml", f"<worksheet {NS}><sheetData>{one}</sheetData></worksheet>"
        )
        zf.writestr(
            "xl/worksheets/sheet2.xml", f"<worksheet {NS}><sheetData>{big}</sheetData></worksheet>"
        )
    first, second = read_xlsx(io.BytesIO(book.getvalue()))
    assert first.rows == [[D(1)]] and len(second.rows) == 3000


def test_the_16385th_cell_of_a_row_without_references_is_refused() -> None:
    cells = "".join("<c><v>1</v></c>" for _ in range(16_385))
    with pytest.raises(WorkbookTooLargeError, match="columns"):
        read_xlsx(xlsx(f'<row r="1">{cells}</row>'))
    assert len(read_xlsx(xlsx(f'<row r="1">{cells[: 16_384 * 15]}</row>'))[0].rows[0]) == 16_384


def test_a_number_stored_as_text_with_a_huge_exponent_is_a_parse_error() -> None:
    for text in ("1E+10000000", "-1E+999999999999", "1E-10000000"):
        with pytest.raises(ParseError, match="beyond Excel"):
            within(5, lambda text=text: base.number(text))
    assert base.number("1E+300") == D("1E+300") and base.number("0E+9999") == D("0E+9999")


# --- many sheets: what each costs ------------------------------------------------------------


def workbook_of(sheet_parts: list[str], listed: list[int]) -> io.BytesIO:
    """A workbook with `sheet_parts` (each a part's rows) and one `<sheet>` per entry of `listed`
    (the part's number): a part may be listed many times."""
    out = io.BytesIO()
    sheets = "".join(
        f'<sheet name="S{n}" sheetId="{i + 1}" r:id="rId{p}"/>'
        for i, (n, p) in enumerate(zip(range(len(listed)), listed, strict=True))
    )
    rels = "".join(
        f'<Relationship Id="rId{i}" Target="worksheets/sheet{i}.xml"/>'
        for i in range(len(sheet_parts))
    )
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            f'<workbook {NS} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
            f'relationships"><sheets>{sheets}</sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{rels}</Relationships>",
        )
        for i, rows in enumerate(sheet_parts):
            zf.writestr(
                f"xl/worksheets/sheet{i}.xml",
                f"<worksheet {NS}><sheetData>{rows}</sheetData></worksheet>",
            )
    return out


def peak_of(call: Callable[[], object]) -> int:
    tracemalloc.start()
    try:
        with contextlib.suppress(WorkbookError):
            call()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(
    "rows", ['<row r="100"/>', f'<row r="1">{cell("A1")}</row><row r="100"/>', ""]
)
def test_a_workbook_listing_one_part_many_times_is_refused_fast_and_small(rows: str) -> None:
    for count in (150_000, 150):  # past the cap of sheets, and within it
        data = workbook_of([rows], [0] * count)
        start = time.monotonic()
        with pytest.raises(WorkbookError):
            within(10, lambda data=data: read_xlsx(data))
        assert time.monotonic() - start < 5
        assert peak_of(lambda data=data: read_xlsx(data)) < 60_000_000
    with pytest.raises(WorkbookTooLargeError, match="sheets"):
        read_xlsx(workbook_of([rows], [0] * (workbook.MAX_SHEETS + 1)))


def test_sheets_of_their_own_share_one_allowance_of_trailing_empty_rows() -> None:
    parts = [f'<row r="1">{cell("A1")}</row><row r="100"/>'] * 150
    data = workbook_of(parts, list(range(150)))
    sheets = read_xlsx(data)
    assert len(sheets) == 150
    trailing = sum(len(s.rows) - 1 for s in sheets)  # rows after each sheet's value
    assert trailing <= workbook.MAX_TRAILING_EMPTY_ROWS
    assert peak_of(lambda: read_xlsx(data)) < 60_000_000


def test_empty_row_elements_are_not_stored() -> None:
    rows = "".join(f'<row r="{i}"/>' for i in range(1, 50_000, 2))
    assert peak_of(lambda: read_xlsx(xlsx(rows))) < 15_000_000
    assert read_xlsx(xlsx(rows + f'<row r="7">{cell("A7")}</row><row r="7"/>'))[0].rows == []


def test_more_sheets_than_a_report_has_is_refused_for_xls_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    book = xlwt.Workbook()
    for i in range(3):
        book.add_sheet(f"S{i}").write(0, 0, 1)
    out = io.BytesIO()
    book.save(out)
    monkeypatch.setattr(workbook, "MAX_SHEETS", 2)
    with pytest.raises(WorkbookTooLargeError, match="sheets"):
        read_xls(out.getvalue())


def test_importers_that_build_decimals_themselves_refuse_a_huge_exponent() -> None:
    import xml.etree.ElementTree as ET

    from tik.importers import ibkr, kraken

    for call in (
        lambda: kraken._decimal("1E+10000000", "amount", "T1"),
        lambda: ibkr._dec(ET.fromstring('<Trade quantity="-1E+999999999"/>'), "quantity"),
    ):
        with pytest.raises(ParseError, match="beyond Excel"):
            within(5, call)
    assert kraken._decimal("1.5", "amount", "T1") == D("1.5")
    assert ibkr._dec(ET.fromstring('<Trade quantity="2"/>'), "quantity") == D(2)


def test_more_relationships_than_a_workbook_has_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workbook, "MAX_RELATIONSHIPS", 2)
    with pytest.raises(WorkbookTooLargeError, match="relationships"):
        read_xlsx(workbook_of([f'<row r="1">{cell("A1")}</row>'] * 3, [0, 1, 2]))
