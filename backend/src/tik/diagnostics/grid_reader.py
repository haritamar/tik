"""A masked excerpt of a spreadsheet-like file: .xls, .xlsx, .csv, or a .zip of them.

Per sheet: its shape, the header row, a map of the labels it holds (all masked) and, when a
location is given, the failing row with two rows around it. Cells are masked with `mask_text`;
without a location, only shapes and the label map come out. Never raises.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections import Counter
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

from tik.diagnostics.location import GridLocation
from tik.diagnostics.mask import mask_text
from tik.importers import safezip
from tik.importers.workbook import Row, Sheet, read_xls, read_xlsx
from tik.text import normalize_text

_AROUND = 2
_MAX_CELLS = 40
_MAX_LABELS = 200
_MAX_MEMBERS = 50
_MAX_MEMBER_BYTES = safezip.MAX_MEMBER_BYTES
_HEADER_SEARCH = 30
_MAX_LABEL_CELLS = 20_000  # cells scanned for the label map, per sheet
_MAX_TOTAL_BYTES = safezip.MAX_TOTAL_BYTES  # uncompressed, over all the members of a zip


@dataclass
class RowExcerpt:
    row: int
    cells: list[str]
    failing: bool = False


@dataclass
class SheetExcerpt:
    name: str
    rows: int
    columns: int
    header: RowExcerpt | None = None
    labels: dict[str, int] = field(default_factory=dict)
    sheet_not_found: bool = False
    window: list[RowExcerpt] = field(default_factory=list)


@dataclass
class MemberExcerpt:
    name: str
    sheets: list[SheetExcerpt] = field(default_factory=list)
    failed: str | None = None


@dataclass
class GridExcerpt:
    members: list[MemberExcerpt] = field(default_factory=list)
    failed: str | None = None
    reader: str = "grid"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _Masker:
    """`mask_text` with this vocabulary, each distinct string masked once."""

    def __init__(self, vocab: Collection[str]) -> None:
        self.vocab = vocab
        self._seen: dict[str, str] = {}

    def text(self, text: str) -> str:
        masked = self._seen.get(text)
        if masked is None:
            masked = self._seen[text] = mask_text(text, self.vocab)
        return masked

    def cell(self, value: object) -> str:
        if value is None:
            return ""
        return self.text(format(value, "f") if isinstance(value, Decimal) else str(value))


def _row(index: int, row: Row, mask: _Masker, failing: bool = False) -> RowExcerpt:
    return RowExcerpt(index, [mask.cell(c) for c in row[:_MAX_CELLS]], failing)


def _is_header(row: Row) -> bool:
    filled = [c for c in row if c is not None]
    return len(filled) >= 2 and all(isinstance(c, str) for c in filled)


def _labels(rows: list[Row], mask: _Masker) -> dict[str, int]:
    labels: Counter[str] = Counter()
    scanned = 0
    for row in rows:
        for c in row:
            if isinstance(c, str) and c.strip():
                labels[mask.text(c)] += 1
            scanned += 1
        if scanned >= _MAX_LABEL_CELLS:
            break
    return dict(labels.most_common(_MAX_LABELS))


def _sheet(sheet: Sheet, mask: _Masker, loc: GridLocation | None, selected: bool) -> SheetExcerpt:
    columns = max((len(r) for r in sheet.rows), default=0)
    out = SheetExcerpt(mask.text(sheet.name), len(sheet.rows), columns)
    for index, row in enumerate(sheet.rows[:_HEADER_SEARCH]):
        if _is_header(row):
            out.header = _row(index, row, mask)
            break
    out.labels = _labels(sheet.rows, mask)
    if loc is not None and selected:
        lo = max(0, loc.row - _AROUND)
        for index in range(lo, min(len(sheet.rows), loc.row + _AROUND + 1)):
            out.window.append(_row(index, sheet.rows[index], mask, index == loc.row))
    return out


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _sheets(name: str, data: bytes) -> list[Sheet]:
    lower = name.lower()
    if lower.endswith(".xlsx"):
        return read_xlsx(io.BytesIO(data))
    if lower.endswith(".xls"):
        return read_xls(data)
    if lower.endswith(".csv"):
        rows: list[Row] = [
            [c if c.strip() else None for c in r] for r in csv.reader(io.StringIO(_decode(data)))
        ]
        return [Sheet("", rows)]
    raise ValueError("unknown kind")


def _member(
    name: str, data: bytes, mask: _Masker, loc: GridLocation | None, in_zip: bool
) -> MemberExcerpt:
    out = MemberExcerpt(mask.text(name))
    try:
        sheets = _sheets(name, data)
    except Exception as e:  # a reader's failure names its type only
        out.failed = type(e).__name__
        return out
    # In a zip, rows come only from the member the location names.
    selected_member = loc is not None and (not in_zip or loc.member == name)
    chosen: int | None = 0
    if loc is not None and loc.sheet is not None:
        wanted = normalize_text(loc.sheet)
        chosen = next((i for i, s in enumerate(sheets) if normalize_text(s.name) == wanted), None)
    out.sheets = [
        _sheet(s, mask, loc, selected_member and i == chosen) for i, s in enumerate(sheets)
    ]
    if selected_member and chosen is None:
        for sheet in out.sheets:
            sheet.sheet_not_found = True
    return out


def read_grid(
    data: bytes, name: str, vocabulary: Collection[str], location: GridLocation | None = None
) -> GridExcerpt:
    """`name` decides the kind by its suffix (.xls, .xlsx, .csv, .zip)."""
    try:
        mask = _Masker(vocabulary)
        if not name.lower().endswith(".zip"):
            return GridExcerpt([_member(name, data, mask, location, False)])
        out = GridExcerpt()
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = [
                i
                for i in zf.infolist()
                if i.filename.lower().endswith((".csv", ".xls", ".xlsx"))
                and not i.filename.startswith("__MACOSX/")
            ]
            total = 0
            for info in infos[:_MAX_MEMBERS]:
                # Only members actually read count towards the total.
                if info.file_size > _MAX_MEMBER_BYTES or total + info.file_size > _MAX_TOTAL_BYTES:
                    out.members.append(MemberExcerpt(mask.text(info.filename), [], "TooLarge"))
                    continue
                total += info.file_size
                out.members.append(_member(info.filename, zf.read(info), mask, location, True))
        return out
    except Exception as e:
        return GridExcerpt(failed=type(e).__name__)
