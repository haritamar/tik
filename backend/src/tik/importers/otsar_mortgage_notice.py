"""Otsar Ha-Hayal's monthly notice of fees and interest (הודעה בגין סיכום עמלות וריביות חודשי), a
PDF. See docs/plan/05-parsers/21-otsar-mortgage.md.

Of a bank account, so it also has the account's own fees and interest, which are not the
property's and are not kept. The two that are: the month's interest and fees on housing loans, for
the whole mortgage (no split by loan, no principal, no indexation). It holds no transaction.
"""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from functools import partial
from typing import ClassVar

from tik.db.enums import Institution, ReportKind
from tik.diagnostics import vocabulary
from tik.file_codes import FileCode
from tik.importers.base import (
    LoanNotice,
    ParseError,
    ParseResult,
    PdfPiece,
    ReportFile,
    UnreadReportError,
    located,
    number,
    pdf_rows,
)

VERSION = "otsar-mortgage-notice-1"
TITLE = "סיכום עמלות וריביות חודשי"
MONTH = "חודש במהלך"
ACCOUNT = "מספר חשבונך"
IN_ALL = "בסך"
INTEREST = "ריביות בגין הלוואות לדיור"
FEES = "עמלות בגין הלוואות לדיור"
INTEREST_TOTAL = 'סה"כ ריביות בגין הלוואות לדיור'

_MONTH = re.compile(r"\b(\d{2})/(\d{4})\b")
_ACCOUNT_NO = re.compile(r"\d{4,12}")
_AMOUNT = re.compile(r"-?[\d,]+\.\d\d")


class _Row:
    """One row's pieces, from the right, and its words: their order in the text isn't reliable."""

    def __init__(self, pieces: Sequence[tuple[int, PdfPiece]]) -> None:
        self.index = pieces[0][0]
        self.pieces = [p for _, p in sorted(pieces, key=lambda p: -p[1].x)]
        self.text = " ".join(p.text for p in self.pieces)
        self.words = set(self.text.replace(":", " ").split())

    def says(self, label: str) -> bool:
        return set(label.split()) <= self.words

    def amount(self) -> Decimal:
        found = _AMOUNT.findall(self.text)
        if len(found) != 1:
            raise ParseError("the amount isn't there")
        value = number(found[0])
        assert value is not None
        if value < 0:
            raise ParseError("a negative amount, which tik doesn't read yet")
        return value


def _is_notice(page: Sequence[PdfPiece]) -> bool:
    rows = [_Row(r) for r in pdf_rows(page)]
    return all(any(r.says(label) for r in rows) for label in (TITLE, MONTH, f"{INTEREST} {IN_ALL}"))


class OtsarMortgageNotice:
    institution: ClassVar[Institution] = Institution.OTSAR
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = VERSION

    def detect(self, file: ReportFile) -> float:
        return 0.95 if any(map(_is_notice, file.pdf_pieces)) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        pages = [n for n, page in enumerate(file.pdf_pieces) if _is_notice(page)]
        if len(pages) != 1:
            raise ParseError("the file has more than one month's notice")
        [n] = pages
        rows = [_Row(r) for r in pdf_rows(file.pdf_pieces[n])]

        def row(label: str, why: str) -> _Row:
            found = [r for r in rows if r.says(label)]
            if len(found) != 1:
                raise ParseError(why)
            return found[0]

        def amount(of: _Row) -> Decimal:
            with located(partial(file.pdf_piece_location, n, of.index)):
                return of.amount()

        head = row(MONTH, "the notice's month isn't there")
        with located(partial(file.pdf_piece_location, n, head.index)):
            month = _MONTH.search(head.text)
            if month is None or not 1 <= int(month.group(1)) <= 12:
                raise ParseError("the notice's month isn't there")
            numbers = [p.text for p in head.pieces if _ACCOUNT_NO.fullmatch(p.text)]
            if not head.says(ACCOUNT) or len(numbers) != 1:
                raise ParseError("the bank account's number isn't there")
        first = date(int(month.group(2)), int(month.group(1)), 1)
        interest = amount(row(f"{INTEREST} {IN_ALL}", "the housing loans' interest isn't there"))
        fees = amount(row(f"{FEES} {IN_ALL}", "the housing loans' fees aren't there"))
        for total in (r for r in rows if r.says(INTEREST_TOTAL)):
            if amount(total) != interest:
                raise ParseError("the housing loans' interest differs from its own table's total")
        result = ParseResult(self.institution, self.report_kind, VERSION)
        result.preclassified = True
        add_notice(result, LoanNotice(first, numbers[0], interest, fees))
        return result

    def finalize(self, result: ParseResult) -> None:
        return None


def month_of(first: date) -> tuple[date, date]:
    return first, first.replace(day=monthrange(first.year, first.month)[1])


def add_notice(result: ParseResult, notice: LoanNotice) -> None:
    if not notice.interest and not notice.fees:
        # Kept, it would say that the month's mortgage cost nothing.
        raise UnreadReportError(
            FileCode.NOTICE_WITHOUT_MORTGAGE,
            "this notice has no interest or fees on a mortgage, so there is nothing to keep",
        )
    result.notice = notice
    result.period_from, result.period_to = month_of(notice.month)


VOCABULARY: frozenset[str] = vocabulary(
    [TITLE, MONTH, ACCOUNT, IN_ALL, INTEREST, FEES, INTEREST_TOTAL]
)
