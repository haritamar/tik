"""Otsar Ha-Hayal's yearly mortgage statement (תמצית משכנתה), a PDF. See
docs/plan/05-parsers/21-otsar-mortgage.md.

One column per loan: the twelve monthly payments and their total, the parts the total is made of,
and what is still owed at the year's end. The two layouts seen have the same sections and almost the
same labels, but their text comes out in different orders (the older one column by column, one
value per line). So a row is read by its height on the page and a number's loan by its place across
it, never by order: an indexation row often has a number for only one of the loans.

Everything must add up for each loan (the months to their total, the parts to it, the balance's
parts to the balance). A number in a row tik doesn't know the meaning of fails loudly.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from functools import partial
from typing import ClassVar

from tik.db.enums import Institution, PropertyItem, ReportKind, TransactionType
from tik.diagnostics import vocabulary
from tik.importers.base import (
    ZERO,
    Gap,
    JSONValue,
    ParsedLoan,
    ParsedTransaction,
    ParseError,
    ParseResult,
    PdfPiece,
    ReportFile,
    located,
    number,
)

VERSION = "otsar-mortgage-yearly-1"
PAYMENT_ACTION = "תשלום משכנתה"
# A statement gives a payment's month, never its day: the middle of the month stands for it.
PAYMENT_DAY = 15

MONTHS = ("ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני",
          "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר")  # fmt: skip
LOAN_NUMBERS = ("מספר הלוואה", "מס' הלוואה")
IN_YEAR = "תשלומים בשנת"
PARTS_TITLE = "פירוט מרכיבי התשלומים"
BALANCE_DAY = "יתרה ליום"
PAID = 'סה"כ תשלומי לווה'
CLOSING = 'ס"ה יתרות'  # noqa: RUF001

# The rows with a number per loan, by the field it fills. Labels differ a little by layout.
ROWS: dict[str, str] = {
    **{month: f"month_{n}" for n, month in enumerate(MONTHS, start=1)},
    PAID: "paid",
    'סה"כ תשלומים לווה': "paid",
    "קרן": "principal",
    "הפרשי הצמדה על הקרן": "principal_indexation",
    "ריבית": "interest",
    "הפרשי הצמדה על הריבית": "interest_indexation",
    "תשלומים נלווים": "other_payments",
    "עמלות פרעון מוקדם": "early_repayment_fees",
    "ריבית פיגורים שזוכתה": "late_interest",
    'ס"ה תשלומים': "parts",  # noqa: RUF001
    "קרן ההלוואה": "owed_principal",
    "קרן הלוואה": "owed_principal",
    "הפרשי הצמדה": "owed_indexation",
    "חוב בפיגור": "owed_arrears",
    "ריבית פיגורים": "owed_late_interest",
    CLOSING: "owed",
}
# Rows that have only been seen empty: what a number there does to the balance isn't known.
UNREAD = (
    "שינויים כספיים",
    "השתתפות בתשלומים",
    "סך כל התשלומים",
    'תשלום פיגורים ע"ח שנה קודמת',
    "יתרת מענקים מותנים ו/או הלוואות עומדות",
)
PARTS = ("principal", "principal_indexation", "interest", "interest_indexation",
         "other_payments", "early_repayment_fees", "late_interest")  # fmt: skip
OWED_PARTS = ("owed_principal", "owed_indexation", "owed_arrears", "owed_late_interest")

SAME_LINE = 2.0  # points between the heights of one row's pieces (rows are at least 8 apart)
LEFT_OF_COLUMN = 8.0  # a number may begin this far left of its loan's number
COLUMN_WIDTH = 80.0  # and this far right of it (columns are 88 apart)

_LOAN_START = re.compile(r"\d{2}-\d{5,9}-")
_LOAN_END = re.compile(r"\d{1,3}(?:-\d{1,3})?")
_YEAR = re.compile(r"\b(\d{4})\b")
_DAY = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
_HEBREW = re.compile(r"[\u0590-\u05ff]")
_NOT_LABEL = re.compile(r"[\d.:#()]+")


@dataclass
class _Line:
    """The pieces of one row: its label on the right and, to its left, a number per loan."""

    height: float
    index: int  # of its first piece on the page
    label: str = ""
    numbers: list[PdfPiece] = field(default_factory=list)
    text: str = ""  # all of it as printed, with a year or a date


def _lines(page: Sequence[PdfPiece]) -> Iterator[_Line]:
    """The rows of a page, top down. A row's numbers can sit a little above or below its label."""
    groups: list[list[tuple[int, PdfPiece]]] = []
    for item in sorted(enumerate(page), key=lambda p: -p[1].y):
        if groups and groups[-1][0][1].y - item[1].y <= SAME_LINE:
            groups[-1].append(item)
        else:
            groups.append([item])
    for group in groups:
        pieces = [p for _, p in sorted(group)]
        hebrew = [p for p in pieces if _HEBREW.search(p.text)]
        right = min((p.x for p in hebrew), default=float("inf"))
        yield _Line(
            height=pieces[0].y,
            index=min(i for i, _ in group),
            label=" ".join(_NOT_LABEL.sub(" ", " ".join(p.text for p in hebrew)).split()),
            numbers=[p for p in pieces if p.x < right],
            text=" ".join(p.text for p in pieces),
        )


@dataclass
class _Column:
    """One loan's column."""

    left: float
    number: str
    cells: dict[str, Decimal] = field(default_factory=dict)

    def holds(self, piece: PdfPiece) -> bool:
        return self.left - LEFT_OF_COLUMN <= piece.x < self.left + COLUMN_WIDTH

    def get(self, name: str) -> Decimal:
        return self.cells.get(name, ZERO)


def _has_labels(page: Sequence[PdfPiece]) -> bool:
    labels = {line.label for line in _lines(page)}
    wanted = {IN_YEAR, PARTS_TITLE, BALANCE_DAY, CLOSING}
    return wanted <= labels and not labels.isdisjoint(LOAN_NUMBERS)


class OtsarMortgageYearly:
    institution: ClassVar[Institution] = Institution.OTSAR
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = VERSION

    def detect(self, file: ReportFile) -> float:
        return 0.95 if any(map(_has_labels, file.pdf_pieces)) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        result = ParseResult(self.institution, self.report_kind, VERSION)
        result.preclassified = True
        years: set[int] = set()
        for n, page in enumerate(file.pdf_pieces):
            if _has_labels(page):
                years.add(self._page(file, n, page, result))
        if len(years) != 1:
            raise ParseError("the statement's pages are of different years")
        [year] = years
        if len({loan.number for loan in result.loans}) < len(result.loans):
            raise ParseError("a loan is listed twice")
        result.transactions.sort(key=lambda t: t.value_date)
        for index, row in enumerate(result.transactions, start=1):
            row.file_row_index = index
        result.period_from, result.period_to = date(year, 1, 1), date(year, 12, 31)
        return result

    def finalize(self, result: ParseResult) -> None:
        return None

    def _page(self, file: ReportFile, n: int, page: Sequence[PdfPiece], result: ParseResult) -> int:
        columns: list[_Column] = []
        year: int | None = None
        seen: set[str] = set()
        lines = list(_lines(page))
        for at, line in enumerate(lines):
            with located(partial(file.pdf_piece_location, n, line.index)):
                if line.label in LOAN_NUMBERS:
                    columns = _columns(line, lines[at + 1])
                elif line.label == IN_YEAR:
                    found = _YEAR.search(line.text)
                    if found is None:
                        raise ParseError("the payments' year isn't there")
                    year = int(found.group(1))
                elif line.label == BALANCE_DAY:
                    day = _DAY.search(line.text)
                    if day is None or day.groups() != ("31", "12", str(year)):
                        raise ParseError("the balance isn't of the end of the payments' year")
                elif line.label in ROWS:
                    if ROWS[line.label] in seen:
                        raise ParseError(f"the row {line.label} is there twice")
                    seen.add(ROWS[line.label])
                    _fill(columns, ROWS[line.label], line)
                elif line.label in UNREAD and any(
                    number(t) for t in _numbers(columns, line).values()
                ):
                    raise ParseError(f"tik doesn't read a number in the row {line.label} yet")
        if missing := {*ROWS.values()} - seen:
            raise ParseError(f"row(s) not found: {', '.join(sorted(missing))}")
        assert year is not None  # `_has_labels` found its row
        for column in columns:
            with located(partial(file.pdf_piece_location, n, 0)):
                _checked(column)
            _add(result, column, year)
        return year


def _columns(line: _Line, below: _Line) -> list[_Column]:
    """The loans, from the row of their numbers. A number wraps: its end is on the next line."""
    columns = [_Column(p.x, p.text) for p in line.numbers if _LOAN_START.fullmatch(p.text)]
    if not columns:
        raise ParseError("no loan number found")
    for column in columns:
        ends = [p.text for p in below.numbers if column.holds(p) and _LOAN_END.fullmatch(p.text)]
        if len(ends) != 1:
            raise ParseError("a loan's number isn't whole")
        column.number += ends[0]
    return columns


def _numbers(columns: list[_Column], line: _Line) -> dict[int, str]:
    """Each loan's text in a row. A piece can be a part of a number (".", then "00")."""
    texts: dict[int, str] = {}
    for piece in line.numbers:
        n = next((n for n, c in enumerate(columns) if c.holds(piece)), None)
        if n is not None:
            texts[n] = texts.get(n, "") + piece.text
        elif re.search(r"\d", piece.text):
            raise ParseError(f"a number in the row {line.label} is under no loan")
    return {n: t for n, t in texts.items() if t != "."}  # a lone point is an empty cell


def _fill(columns: list[_Column], name: str, line: _Line) -> None:
    for n, cell in _numbers(columns, line).items():
        value = number(cell)
        if value is not None:
            columns[n].cells[name] = value


def _checked(column: _Column) -> None:
    def adds_up(parts: Sequence[str], total: str, what: str) -> None:
        gap = sum((column.get(p) for p in parts), ZERO) - column.get(total)
        if gap:
            raise ParseError(f"a loan's {what}", gap=Gap(gap, "ILS"))

    adds_up([f"month_{n}" for n in range(1, 13)], "paid", "months don't add up to their total")
    adds_up(PARTS, "parts", "payments' parts don't add up to their total")
    adds_up(["parts"], "paid", "payments and their parts have different totals")
    adds_up(OWED_PARTS, "owed", "balance isn't the sum of its parts")
    if any(column.get(name) < 0 for name in (*PARTS, *OWED_PARTS, "owed")):
        raise ParseError("a negative amount, which tik doesn't read yet")


def _add(result: ParseResult, column: _Column, year: int) -> None:
    result.loans.append(
        ParsedLoan(
            column.number, year, **{name: column.get(name) for name in (*PARTS, *OWED_PARTS)}
        )
    )
    for month in range(1, 13):
        paid = column.get(f"month_{month}")
        if not paid:
            continue
        raw: dict[str, JSONValue] = {"loan": column.number, "month": f"{month:02}/{year}",
                                     "paid": format(paid, "f")}  # fmt: skip
        result.transactions.append(
            ParsedTransaction(
                file_row_index=0,
                value_date=date(year, month, PAYMENT_DAY),
                raw_action=PAYMENT_ACTION,
                raw_description=column.number,
                currency="ILS",
                amount_ccy=paid,
                amount_ils=paid,
                raw=raw,
                type=TransactionType.CASH_DEPOSIT,
                property_item=PropertyItem.MORTGAGE_PAYMENT,
            )
        )


VOCABULARY: frozenset[str] = vocabulary(
    [*LOAN_NUMBERS, IN_YEAR, PARTS_TITLE, BALANCE_DAY, PAYMENT_ACTION, *ROWS, *UNREAD]
)
