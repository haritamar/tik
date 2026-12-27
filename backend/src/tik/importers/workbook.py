"""Minimal, tolerant spreadsheet readers.

Broker exports are often malformed for strict readers (e.g. numeric cells holding a space, cells
without positions), so .xlsx is read straight from its XML with the standard library. Numbers are
taken from their XML text into Decimal, never through float. Legacy .xls goes through xlrd, whose
floats are converted with repr(), the shortest exact round-trip form.

A sheet is a list of rows; a row is a list of cells: str, Decimal, or None for blank.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import IO
from xml.etree import ElementTree as ET

import xlrd
from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException

from tik.importers.safezip import SafeZip, UnsafeZipError

Cell = str | Decimal | None
Row = list[Cell]

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_CELL_REF = re.compile(r"([A-Z]+)(\d+)")


class WorkbookError(ValueError):
    pass


# A sheet has at most 1,048,576 rows and 16,384 columns (Excel's own limits, `XFD`): a reference
# beyond them is a crafted file, not a report. The cap on cells is for what a file can ask tik to
# allocate: a row's list is padded with blanks up to its last cell, and the sheet with empty rows
# up to its last row (an empty list weighs as 8 slots), so a few bytes saying `XFD1048576` would
# otherwise cost 17 billion slots.
# The padding is counted, per workbook (every sheet), and checked BEFORE it is allocated. A
# report of 5,000 rows by 40 columns needs 200,000 cells, a tenth of the cap, and the XML limit
# (`safezip`, 10 MB a part) means only padding can reach it: 2,000,000 slots is about 16 MB of
# lists.
MAX_ROWS = 1_048_576
MAX_COLUMNS = 16_384
MAX_CELLS = 2_000_000
MAX_EXPONENT = 400
MAX_TRAILING_EMPTY_ROWS = 100  # for the whole workbook, not per sheet
# A report is one to a dozen sheets. The list is checked before any sheet is read: a workbook may
# name one small part many times, and each sheet is a list, a name and a parse.
MAX_SHEETS = 200
MAX_RELATIONSHIPS = 10_000  # a sheet, a style, a theme and so on: a few dozen in a real file


class WorkbookTooLargeError(WorkbookError):
    """The sheet's rows or columns pass Excel's limits, or it needs more cells than tik reads."""


def _too_many_columns() -> WorkbookTooLargeError:
    return WorkbookTooLargeError(f"the spreadsheet has more than {MAX_COLUMNS:,} columns")


class _Budget:
    """The cells (padding included) a workbook has asked to allocate so far."""

    def __init__(self) -> None:
        self.cells = 0
        self.trailing_rows = 0

    def keep_trailing(self, n: int) -> bool:
        """Whether `n` more empty rows after a sheet's last value may be kept: a few in all."""
        if self.trailing_rows + n > MAX_TRAILING_EMPTY_ROWS:
            return False
        self.trailing_rows += n
        return True

    def spend(self, n: int) -> None:
        if n > 0:
            self.cells += n
            if self.cells > MAX_CELLS:
                raise WorkbookTooLargeError(
                    f"the spreadsheet needs more than {MAX_CELLS:,} cells (empty ones included)"
                )


@dataclass(frozen=True)
class Sheet:
    name: str
    rows: list[Row]


def _decimal(text: str | None) -> Decimal | None:
    if text is None or not text.strip():
        return None
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    # Excel's numbers run from about 1E-308 to 1E+308. A longer exponent (`1E+10000000`) is a
    # crafted file: int() or a plain format of it would run for minutes and fill the memory.
    if value and not -MAX_EXPONENT <= value.adjusted() <= MAX_EXPONENT:
        raise WorkbookError("a number in the spreadsheet is beyond Excel's range")
    return value


def _column_index(letters: str) -> int | None:
    """The 0-based column of a reference's letters; None past XFD (checked before folding a long
    run of letters into a number)."""
    if len(letters) > 3:
        return None
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return index - 1 if index <= MAX_COLUMNS else None


def _text(element: ET.Element) -> str:
    """The text of a string item: its own <t> and rich-text runs, but not phonetic (rPh) runs."""
    parts = []
    for child in element:
        if child.tag == f"{_NS}t":
            parts.append(child.text or "")
        elif child.tag == f"{_NS}r":
            parts.extend(t.text or "" for t in child.iterfind(f"{_NS}t"))
    return "".join(parts)


def _shared_strings(zf: SafeZip) -> list[str]:
    try:
        root = DET.fromstring(zf.read("xl/sharedStrings.xml"), forbid_dtd=True)
    except KeyError:
        return []
    return [_text(si) for si in root.iterfind(f"{_NS}si")]


def _elements(xml: bytes, tag: str, limit: int, what: str) -> list[dict[str, str]]:
    """The attributes of each `tag` element, read as a stream and dropped as it goes (a workbook
    part of 10 MB isn't built into a tree), refused as soon as there are more than `limit`."""
    found: list[dict[str, str]] = []
    for _, el in DET.iterparse(io.BytesIO(xml), events=("end",), forbid_dtd=True):
        if el.tag == tag:
            if len(found) >= limit:
                raise WorkbookTooLargeError(f"the spreadsheet has more than {limit} {what}")
            found.append(dict(el.attrib))
        el.clear()
    return found


def _sheet_paths(zf: SafeZip) -> list[tuple[str, str]]:
    sheets = _elements(zf.read("xl/workbook.xml"), f"{_NS}sheet", MAX_SHEETS, "sheets")
    try:
        rels = _elements(
            zf.read("xl/_rels/workbook.xml.rels"),
            f"{_PKG_REL_NS}Relationship",
            MAX_RELATIONSHIPS,
            "relationships",
        )
        targets = {r.get("Id"): r.get("Target", "") for r in rels}
    except KeyError:
        targets = {}
    result: list[tuple[str, str]] = []
    for i, sheet in enumerate(sheets, start=1):
        target = targets.get(sheet.get(f"{_REL_NS}id"), f"worksheets/sheet{i}.xml")
        path = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
        if any(path == other for _, other in result):
            raise WorkbookError("two sheets of the spreadsheet are the same part of the file")
        result.append((sheet.get("name", f"Sheet{i}"), path))
    return result


def _row_index(r_attr: str | None, next_row: int) -> int:
    """The row's 0-based index: its `r`, else the one after the last. Only digits are read, and
    only as many as Excel's limit has (a longer number is not folded into an int first)."""
    if r_attr and r_attr.isascii() and r_attr.isdigit():
        if len(r_attr) > len(str(MAX_ROWS)):
            raise WorkbookTooLargeError(f"the spreadsheet has more than {MAX_ROWS:,} rows")
        index = int(r_attr) - 1  # row 0 gives -1: dropped, as it always was
    elif (
        r_attr and r_attr.isdigit()
    ):  # digits int() would read (or choke on) that Excel never writes
        raise WorkbookError("a row number in the spreadsheet isn't a number")
    else:
        index = next_row
    if index >= MAX_ROWS:
        raise WorkbookTooLargeError(f"the spreadsheet has more than {MAX_ROWS:,} rows")
    return index


def _parse_sheet(xml: bytes, shared: list[str], budget: _Budget) -> list[Row]:
    rows: dict[int, Row] = {}  # only rows with a value
    next_row = 0
    end = -1  # the last row element's index, empty or not
    root = DET.fromstring(xml, forbid_dtd=True)
    for row_el in root.iterfind(f"{_NS}sheetData/{_NS}row"):
        row_index = _row_index(row_el.get("r"), next_row)
        next_row = row_index + 1
        row: Row = []
        next_col = 0
        for c in row_el.iterfind(f"{_NS}c"):
            ref = _CELL_REF.fullmatch(c.get("r") or "")
            col = _column_index(ref.group(1)) if ref else next_col
            if col is not None and col >= MAX_COLUMNS:  # a cell with no reference, after XFD
                col = None
            if col is not None:
                next_col = col + 1
            kind = c.get("t", "n")
            v = c.find(f"{_NS}v")
            value: Cell
            if kind == "s":
                idx = _decimal(v.text if v is not None else None)
                # Checked on the Decimal: int() of a huge exponent never ends.
                value = shared[int(idx)] if idx is not None and 0 <= idx < len(shared) else None
            elif kind == "inlineStr":
                is_el = c.find(f"{_NS}is")
                value = _text(is_el) if is_el is not None else None
            elif kind in ("str", "e", "d"):  # formula string, error, ISO date: kept as text
                value = v.text if v is not None else None
            elif kind == "b":
                value = None if v is None else ("TRUE" if v.text == "1" else "FALSE")
            else:
                value = _decimal(v.text if v is not None else None)
            if isinstance(value, str) and not value.strip():
                value = None
            if value is not None:
                if col is None:  # a value past XFD (an empty cell there is ignored)
                    raise _too_many_columns()
                budget.spend(col + 1 - len(row))  # before the padding is allocated
                row.extend([None] * (col + 1 - len(row)))
                row[col] = value
        end = max(end, row_index)
        if row:
            rows[row_index] = row
        else:  # an empty row element holds nothing (and a repeated number replaces what was there)
            rows.pop(row_index, None)
    valued = [i for i in rows if i >= 0]
    last = max(valued, default=-1)  # the last row with a value
    budget.spend(len(valued))
    # Every other row up to the last value is padding and counts: an empty list is about 56
    # bytes, as much as 8 slots. Empty rows after it are never charged (a re-saved file may end
    # with `<row r="1048576"/>`): a few are kept, as they always were, 100 in the whole workbook,
    # and more than that are dropped.
    budget.spend(8 * (last + 1 - len(valued)))
    if end > last and not budget.keep_trailing(end - last):
        end = last
    return [rows.get(i, []) for i in range(end + 1)]


def read_xlsx(source: Path | IO[bytes]) -> list[Sheet]:
    try:
        with zipfile.ZipFile(source) as raw:
            zf = SafeZip(raw)
            budget = _Budget()
            shared = _shared_strings(zf)
            budget.spend(len(shared))
            paths = _sheet_paths(zf)
            budget.spend(len(paths))
            return [
                Sheet(name, _parse_sheet(zf.read(path), shared, budget)) for name, path in paths
            ]
    except (zipfile.BadZipFile, KeyError, ET.ParseError, DefusedXmlException, UnsafeZipError) as e:
        raise WorkbookError(f"not a readable .xlsx file: {e}") from e


def _xls_cell(cell: xlrd.sheet.Cell) -> Cell:
    if cell.ctype in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_DATE):
        return Decimal(repr(float(cell.value)))
    if cell.ctype == xlrd.XL_CELL_TEXT:
        text = str(cell.value)
        return text if text.strip() else None
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return "TRUE" if cell.value else "FALSE"
    return None


def read_xls(source: Path | bytes) -> list[Sheet]:
    """The sheets of an .xls. xlrd reads a sheet whole when it is asked for, one at a time here
    (`on_demand`), with rows as long as their last cell (`ragged_rows`, no padding). BIFF has at
    most 65,536 rows by 256 columns, so the limits are checked on what xlrd says it read, and the
    cells of every sheet are counted before tik's own rows are built from them."""
    try:
        book = (
            xlrd.open_workbook(file_contents=source, on_demand=True, ragged_rows=True)
            if isinstance(source, bytes)
            else xlrd.open_workbook(str(source), on_demand=True, ragged_rows=True)
        )
    except xlrd.XLRDError as e:
        raise WorkbookError(f"not a readable .xls file: {e}") from e
    budget = _Budget()
    sheets = []
    try:
        if book.nsheets > MAX_SHEETS:
            raise WorkbookTooLargeError(f"the spreadsheet has more than {MAX_SHEETS} sheets")
        for index in range(book.nsheets):
            try:
                sh = book.sheet_by_index(index)
            except xlrd.XLRDError as e:
                raise WorkbookError(f"not a readable .xls file: {e}") from e
            if sh.nrows > MAX_ROWS:
                raise WorkbookTooLargeError(f"the spreadsheet has more than {MAX_ROWS:,} rows")
            if sh.ncols > MAX_COLUMNS:
                raise WorkbookTooLargeError(
                    f"the spreadsheet has more than {MAX_COLUMNS:,} columns"
                )
            budget.spend(sh.nrows + sum(sh.row_len(i) for i in range(sh.nrows)))
            rows = []
            for i in range(sh.nrows):
                row = [_xls_cell(c) for c in sh.row(i)]
                while row and row[-1] is None:
                    row.pop()
                rows.append(row)
            sheets.append(Sheet(sh.name, rows))
            book.unload_sheet(index)
    finally:
        book.release_resources()
    return sheets
