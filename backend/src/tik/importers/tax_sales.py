"""The deals export of the Tax Authority's real-estate information system, which a person downloads
by hand: sales of homes near one of theirs (docs/plan/05-parsers/22-tax-authority-deals.md; #361).

It is an HTML table saved with an `.xls` name. This module only reads it, row by row as written:
`tik.ingest.sales_file` joins the rows of one sale and compares them with a property. It isn't a
report of an account, so it isn't one of `detect`'s parsers.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser

from tik.importers.base import LocatedError, ParseError, dmy_date
from tik.text import plain_name

MAX_BYTES = 5 * 1024 * 1024  # some thousands of rows: far more sales than an estimate takes
MAX_NAME = 60  # of a text of the file's own that an error repeats

# Each column by the names it may have, compared without what is in brackets (a unit).
COLUMNS = {
    "parcel": ("גוש חלקה",),
    "day": ("יום מכירה",),
    "price": ('תמורה מוצהרת בש"ח',),
    "value": ('שווי מכירה בש"ח',),
    "kind": ("מהות",),
    "share": ("חלק נמכר",),
    "city": ("ישוב", "יישוב"),
    "built": ("שנת בניה", "שנת בנייה"),
    "area": ("שטח", 'שטח במ"ר'),
    "rooms": ("חדרים",),
}
_FIELD_OF = {name: field for field, names in COLUMNS.items() for name in names}
# Names that no other file has: two of them are enough to know the export by, so that one that
# lost a column is still refused by that column's name.
_TELLING = [COLUMNS[f][0] for f in ("parcel", "day", "price", "value", "share")]

# What is said above the table, as far as it is found there: none of it is needed.
_STREET = ("רחוב", "שם רחוב")
_TYPE = ("סוג נכס", "סוג הנכס", "מהות")
_RESULTS = r"(?:תוצאות|עסקאות|רשומות)"
_COUNT = re.compile(
    # "מספר תוצאות: 10" or with no colon, "נמצאו 10", "עסקאות: 10"; but not "עסקאות 2024", a title.
    rf"(?:(?:מספר|כמות|סה\"כ) ה?{_RESULTS}[^\d:/]{{0,20}}:?|נמצאו|^{_RESULTS} ?:|^תוצאות)"
    rf" ?\(?([\d,]+)\)?\.?$|(?:^|\D )([\d,]+) {_RESULTS}"
)
_OF = "מתוך"  # "10 results of 50": which of the two the rows are isn't clear, so neither is used

_NUMBER = re.compile(r"(\d{1,3}(?:,\d{3})+|\d{1,15})(\.\d{1,6})?")
_DAY = re.compile(r"\d{1,2}/\d{1,2}/\d{4}")
_BREAKS = {"br", "div", "p", "li", "table", "caption", "h1", "h2", "h3", "h4", "h5", "h6"}


class SalesFileError(LocatedError, ValueError):
    """The file isn't a usable export. `reason` and `params` say why in a form the UI translates
    (the text is English, for the CLI)."""

    def __init__(self, text: str, reason: str, **params: int | str) -> None:
        super().__init__(text)
        self.reason = reason
        self.params = params


@dataclass(frozen=True)
class Deal:
    """A row as it is in the file: a sale, or the sale of one part of a home."""

    parcel: str
    day: date
    price: Decimal | None  # as declared, of the share sold; None: the cell is blank
    value: Decimal | None  # what the Tax Authority put the same share at
    kind: str
    share: Decimal
    city: str
    built: int | None
    area: Decimal | None  # the whole home's
    rooms: Decimal | None


@dataclass(frozen=True)
class SalesFile:
    deals: tuple[Deal, ...]
    property_type: str | None  # what was searched for, where the file says it
    street: str | None
    counted: bool  # the file states how many results it has, and has them all


def looks_like_sales(data: bytes) -> bool:
    """Whether it is the export, or nearly: `parse` is the real check."""
    if not data[:200].removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
        return False
    head = plain_name(html.unescape(data[:65536].decode("utf-8", errors="ignore")))
    return sum(name in head for name in _TELLING) >= 2


class _Table:
    def __init__(self) -> None:
        self.rows: list[list[str]] = []
        self.row: list[str] | None = None
        self.cell: list[str] | None = None


class _Reader(HTMLParser):
    """Every table's rows of cells, and all the text in order, broken where a page breaks it. A row
    or a cell that isn't closed ends where the next one starts, as in a browser."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[_Table] = []
        self.open: list[_Table] = []
        # Each with where it came from, so that what is above the deals can be told from them.
        self.texts: list[tuple[_Table | None, str]] = []
        self._loose: list[str] = []
        self._hidden = 0

    def _flush(self) -> None:
        if said := plain_name("".join(self._loose)):
            self.texts.append((None, said))
        self._loose = []

    def _end_cell(self, table: _Table) -> None:
        if table.cell is not None and table.row is not None:
            said = plain_name("".join(table.cell))
            table.row.append(said)
            self.texts.append((table, said))
        table.cell = None

    def _end_row(self, table: _Table) -> None:
        self._end_cell(table)
        if table.row is not None:
            table.rows.append(table.row)
        table.row = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        table = self.open[-1] if self.open else None
        if tag in ("style", "script", "title"):
            self._hidden += 1
        if tag in _BREAKS:
            if table is not None and table.cell is not None:
                table.cell.append(" ")
            else:
                self._flush()
        if tag == "table":
            self.open.append(_Table())
            self.tables.append(self.open[-1])
        elif table is not None and tag == "tr":
            self._end_row(table)
            table.row = []
        elif table is not None and tag in ("td", "th"):
            self._end_cell(table)
            if table.row is None:
                table.row = []
            table.cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("style", "script", "title"):
            self._hidden = max(self._hidden - 1, 0)
        if not self.open:
            if tag in _BREAKS:
                self._flush()
            return
        table = self.open[-1]
        if tag in ("td", "th"):
            self._end_cell(table)
        elif tag == "tr":
            self._end_row(table)
        elif tag == "table":
            self._end_row(table)
            self.open.pop()

    def handle_data(self, data: str) -> None:
        if self._hidden:
            return
        if self.open and self.open[-1].cell is not None:
            self.open[-1].cell.append(data)
        else:
            self._loose.append(data)

    def close(self) -> None:
        super().close()
        self._flush()
        while self.open:
            self._end_row(self.open.pop())


def _column(name: str) -> str:
    """A column's name as it is compared."""
    return plain_name(re.sub(r"\([^()]*\)", " ", name))


def _header_of(reader: _Reader) -> tuple[_Table, int]:
    """Where the deals are: the table and the row of their columns' names."""
    found = [
        (table, n)
        for table in reader.tables
        for n, row in enumerate(table.rows)
        if sum(_column(cell) in _TELLING for cell in row) >= 2
    ]
    if not found:
        raise SalesFileError("this isn't the Tax Authority's deals export", "header")
    if len(found) > 1:
        raise SalesFileError("the file has more than one table of deals", "tables")
    return found[0]


def _columns(header: Sequence[str]) -> list[str]:
    """The field each column is; a missing, an unknown or a repeated one is refused by its name."""
    fields: list[str] = []
    for cell in header:
        field = _FIELD_OF.get(_column(cell))
        if field is None or field in fields:
            name = cell[:MAX_NAME]
            raise SalesFileError(f"unknown column {name!r}", "unknown_column", column=name)
        fields.append(field)
    for field, names in COLUMNS.items():
        if field not in fields:
            raise SalesFileError(
                f"the column {names[0]!r} is missing", "missing_column", column=names[0]
            )
    return fields


def _unreadable(row: int, field: str) -> SalesFileError:
    column = COLUMNS[field][0]
    return SalesFileError(f"row {row}: can't read {column!r}", "cell", row=row, column=column)


def _number(cells: dict[str, str], field: str, row: int, places: int) -> Decimal | None:
    """A cell's number, at most `places` after the point; None when it is blank."""
    raw = cells[field].removesuffix("₪").strip()
    if not raw:
        return None
    if not _NUMBER.fullmatch(raw):
        raise _unreadable(row, field)
    value = Decimal(raw.replace(",", ""))
    if value != round(value, places):
        raise _unreadable(row, field)
    return value


def _deal(cells: dict[str, str], row: int) -> Deal:
    for field in ("parcel", "city"):
        if not cells[field]:
            raise _unreadable(row, field)
    if not _DAY.fullmatch(cells["day"]):
        raise _unreadable(row, "day")
    try:
        day = dmy_date(cells["day"])
    except ParseError:
        raise _unreadable(row, "day") from None
    assert day is not None  # the cell isn't blank
    share = _number(cells, "share", row, 6)
    if share is None or not 0 < share <= 1:
        raise _unreadable(row, "share")
    area, rooms = _number(cells, "area", row, 2), _number(cells, "rooms", row, 2)
    built = _number(cells, "built", row, 0)
    for field, value, most in (
        ("area", area, 999_999),
        ("rooms", rooms, 999),
        ("built", built, 2999),
    ):
        if value is not None and value > most:
            raise _unreadable(row, field)
    return Deal(
        parcel=cells["parcel"], day=day, price=_number(cells, "price", row, 2),
        value=_number(cells, "value", row, 2), kind=cells["kind"], share=share, city=cells["city"],
        # A home has none of these at 0: the list has nothing to say there.
        built=int(built) if built else None, area=area or None, rooms=rooms or None,
    )  # fmt: skip


def _said(texts: Sequence[str], labels: Sequence[str]) -> str | None:
    """What is written beside a label, in the same piece of text or in the next one."""
    for n, text in enumerate(texts):
        label, _, rest = text.partition(":")
        if label.strip() not in labels:
            continue
        found = rest.strip() or "".join(texts[n + 1 : n + 2])
        if found and ":" not in found and found not in (*_STREET, *_TYPE):
            return found[:MAX_NAME]
    return None


def _count(texts: Sequence[str]) -> int | None:
    """How many results the file says it has. The label and its number can be apart."""
    if any(_OF in text for text in texts):
        return None
    for n, text in enumerate(texts):
        for said in (text, " ".join(texts[n : n + 2])):
            if match := _COUNT.search(said):
                digits = (match[1] or match[2]).replace(",", "")
                if digits and len(digits) < 9:
                    return int(digits)
    return None


def parse(data: bytes) -> SalesFile:
    """Read the whole file; anything that isn't as expected raises `SalesFileError`."""
    if len(data) > MAX_BYTES:
        raise SalesFileError("the file is larger than 5 MB: search a smaller area", "too_large")
    try:
        page = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SalesFileError("the file isn't UTF-8 text", "encoding") from None
    reader = _Reader()
    reader.feed(page)
    reader.close()
    table, at = _header_of(reader)
    fields = _columns(table.rows[at])
    deals: list[Deal] = []
    for cells in table.rows[at + 1 :]:
        if not any(cells):
            continue
        row = len(deals) + 1
        if len(cells) != len(fields):
            raise SalesFileError(f"row {row} doesn't have the table's columns", "cells", row=row)
        deals.append(_deal(dict(zip(fields, cells, strict=True)), row))

    above = [said for of, said in reader.texts if of is not table]
    above += [cell for row_ in table.rows[:at] for cell in row_]
    count = _count(above)
    if count is not None and count != len(deals):
        raise SalesFileError(
            f"the file says it has {count} results, and {len(deals)} are in it",
            "count", count=count, rows=len(deals),
        )  # fmt: skip
    if not deals:
        raise SalesFileError("there are no sales in the file", "empty")
    return SalesFile(tuple(deals), _said(above, _TYPE), _said(above, _STREET), count is not None)
