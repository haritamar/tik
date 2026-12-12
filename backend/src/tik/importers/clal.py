"""Clal (כלל) pension funds: the yearly and quarterly reports, PDFs.

The same regulator template and the same row kinds as Phoenix's (see importers/phoenix.py, which
holds the shared dating, sign and balance logic: `PensionReport`). What differs
(docs/plan/05-parsers/11-clal-pension-funds.md, "Clal: pension funds"):

- **Visual order.** pypdf returns these PDFs' lines as they are laid out on the page, right to
  left: a line's Hebrew words come out with their letters reversed and the words in reverse
  order, and a date or year on such a line has its digits reversed too. `logical` turns a line
  into reading order for labels and dates. The money columns come out as they are printed
  ("-1,234.56"), in the table's visual column order (the total first, then the severance, the
  employer's and the member's parts), so amounts are read from the line as it is, ahead of the
  label (which is the visual right of the line, so it follows the numbers).
- **Labels.** The yearly opening and closing balance rows are `יתרת החיסכון המצטבר ל-DD.MM.YYYY`
  (their dates are checked against the report's period); the survivors' insurance is spelled
  `עלות הביטוח לשארים`; a new row, `החזר דמי ניהול בגין תשלום דמי סליקה ע"י המעסיק`, is a refund
  of management fees paid by the employer's clearing, booked as a negative management fee (a
  positive FEE_MGMT amount) at the period's end.
- **Rounding.** The yearly report isn't exact to the agora: a row's total may differ from the
  sum of its three parts, and the opening plus the rows from the closing, by a couple of agorot
  (`CENT_TOLERANCE`). A residual is booked into the gains row, with a warning.
- **The quarterly report** (title `דוח רבעוני`, the quarter in `הרבעון <ordinal> <year>`) is the
  year to the quarter's end in whole shekels, with its rows as Phoenix's quarterly report, and
  names no fund type: it is read as the comprehensive fund's.

Detection is by structure: the title read in reading order, found only where the file's text is
in visual order (a title already in reading order isn't a Clal report), and the fund's name.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from typing import ClassVar

from tik.db.enums import Institution
from tik.diagnostics import vocabulary
from tik.importers.base import (
    ZERO,
    Gap,
    JSONValue,
    ParsedTransaction,
    ParseError,
    ParseResult,
    ReportFile,
    Statement,
    located,
)
from tik.importers.phoenix import (
    ADJUSTMENT_MARKS,
    CURRENT_DEPOSITS,
    LABELS,
    OPENING,
    QUARTERLY_TITLE,
    YEARLY_DEPOSITS,
    YEARLY_TITLE,
    PensionReport,
    _amount,
    _amounts,
    _date,
    _label,
    _row,
    _total,
    track_name,
)

FUND_PREFIX = "כלל פנסיה"
DEFAULT_TYPE = "מקיפה"  # the quarterly report doesn't name the type
FUND_TYPES = ("מקיפה", "משלימה")
CENT_TOLERANCE = Decimal("0.02")  # the yearly report's own rounding, per check
ROUNDED_PARTS = Decimal(1)  # the quarterly report's parts, each rounded to the shekel, vs its total
FEE_REFUND = 'החזר דמי ניהול בגין תשלום דמי סליקה ע"י המעסיק'
MOVEMENTS = "תנועות ויתרות כספים בקרן"
BALANCE = "יתרת החיסכון המצטבר"
QUARTER_CLOSING = "יתרת הכספים בסוף הרבעון"
QUARTERS = {"הראשון": (3, 31), "השני": (6, 30), "השלישי": (9, 30), "הרביעי": (12, 31)}
QUARTER_WORD = "הרבעון"
YEARLY_PERIOD_MARK = "שנתי לתקופה"
DEPOSITS_START = "הפקדות כספים בקרן"
TOTAL_WORD = 'סה"כ'

_HEBREW = re.compile(r"[א-ת]")
_MONEY = r"-?\d{1,3}(?:,\d{3})*\.\d\d"
_SIGNED_AMOUNT = re.compile(r"-?\d{1,3}(?:,\d{3})*\.\d\d-?")
_DMY_DOTS = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")


def logical(line: str) -> str:
    """A visual-order line in reading order: the words reversed, and each word's letters (and
    digits) reversed. Applying it twice gives the line back."""
    return " ".join(token[::-1] for token in reversed(line.split(" ")))


def _split(line: str) -> tuple[str, str]:
    """A table row's numbers (everything before its first Hebrew letter) and its label in
    reading order: visually the label is to the numbers' right, so it follows them."""
    found = _HEBREW.search(line)
    cut = found.start() if found else len(line)
    return _undecorated(line[:cut]), logical(line[cut:])


def _undecorated(numbers: str) -> str:
    """The numbers without what the layout puts between them and the label: spaces, a `*` (a
    footnote mark) and a dash that belongs to the label (the `-` of `ל-`, alone or glued to the
    date before it: `31.12.2023-`). A minus that is part of an amount (`-150.00`, `150.00-`)
    is never stripped."""
    tokens = numbers.rstrip(" *").split(" ")
    last = tokens[-1]
    if last == "-":
        tokens.pop()
    elif last.endswith("-") and not _SIGNED_AMOUNT.fullmatch(last):
        tokens[-1] = last[:-1]
    return " ".join(tokens).rstrip(" *")


def _names_clal(lines: list[str]) -> bool:
    """Whether the first lines, in reading order, name Clal's pension fund."""
    return any(FUND_PREFIX in logical(line) for line in lines[:40])


def _in_visual_order(title: str, lines: list[str]) -> bool:
    """Whether `title` is found in reading order only after reversing a line (never as stored)."""
    found = any(title in logical(line) for line in lines)
    return found and not any(title in line for line in lines)


class _ClalPension(PensionReport):
    institution: ClassVar[Institution] = Institution.CLAL
    refunds: ClassVar[frozenset[str]] = frozenset({FEE_REFUND})

    @staticmethod
    def _fund_type(reading: list[str]) -> str | None:
        for line in reading:
            for token in line.split():
                if token.strip("()") in FUND_TYPES:
                    return token.strip("()")
        return None


class ClalYearly(_ClalPension):
    """The yearly report: the year's movements and balances, to within a couple of agorot."""

    version: ClassVar[str] = "clal-yearly-1"

    def detect(self, file: ReportFile) -> float:
        lines = file.pdf_lines[:40]
        found = _names_clal(lines) and _in_visual_order(YEARLY_TITLE, lines)
        return 0.95 if found else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        lines = file.pdf_lines
        reading = [logical(line) for line in lines]
        period = self._period(reading)
        fund_type = self._fund_type(reading[:60])
        if fund_type is None:
            raise ParseError("fund name not found")
        result = ParseResult(
            institution=self.institution,
            report_kind=self.report_kind,
            parser_version=self.version,
            period_from=period[0],
            period_to=period[1],
            account_name=f"{FUND_PREFIX} {fund_type}",
            track_name=track_name(reading),
        )
        balances: list[Decimal] = []
        deposits_total: Decimal | None = None
        begin = next((i for i, line in enumerate(reading) if MOVEMENTS in line), None)
        if begin is None:
            raise ParseError(f"section {MOVEMENTS!r} not found")
        for index in range(begin + 1, len(lines)):
            with located(partial(file.pdf_location, "lines", index)):
                numbers, text = _split(lines[index])
                if not re.search(r"\d", numbers):
                    continue
                amounts = _amounts(numbers)
                label = _label(text)
                if any(mark in label for mark in ADJUSTMENT_MARKS):
                    raise ParseError(
                        f"{label}: an adjustment to the previous year isn't supported yet"
                    )
                if len(amounts) != 4 or abs(sum(amounts[1:]) - amounts[0]) > CENT_TOLERANCE:
                    raise ParseError(
                        f"{label}: expected three parts and their total",
                        gap=Gap(sum(amounts[1:]) - amounts[0], "ILS")
                        if len(amounts) == 4
                        else None,
                    )
                total = amounts[0]
                if BALANCE in label:
                    self._check_balance_date(label, len(balances), period)
                    balances.append(total)
                    if len(balances) == 2:
                        break
                    continue
                label = _label(_DMY_DOTS.sub("", label))
                if label == YEARLY_DEPOSITS:
                    deposits_total = total
                elif total:
                    result.transactions.append(_total(index, period, label, total))
        if len(balances) != 2:
            raise ParseError("expected an opening and a closing balance")
        result.statement = Statement(balances[0], balances[1])
        deposits = self._deposits(file, reading, period)
        listed = sum((d.amount_ccy for d in deposits), ZERO)
        if abs(listed - (deposits_total or ZERO)) > CENT_TOLERANCE:
            raise ParseError(
                "the deposits table doesn't add up to the deposits total",
                gap=Gap(listed - (deposits_total or ZERO), "ILS"),
            )
        result.transactions = deposits + result.transactions
        self._absorb_rounding(result, 0, CENT_TOLERANCE)
        self._check(result)
        return result

    @staticmethod
    def _check_balance_date(label: str, seen: int, period: tuple[date, date]) -> None:
        """The balance rows name their day: the day before the period, then its last day."""
        found = _DMY_DOTS.search(label)
        want = period[0] - timedelta(days=1) if seen == 0 else period[1]
        if found is None or _date(*found.groups()) != want:
            raise ParseError("a balance row isn't dated the day before the period or its end")

    @staticmethod
    def _period(reading: list[str]) -> tuple[date, date]:
        for line in reading[:40]:
            if YEARLY_PERIOD_MARK in line:
                days = sorted(_date(*m.groups()) for m in _DMY_DOTS.finditer(line))
                if len(days) != 2 or days[0].year != days[1].year:
                    raise ParseError("the report's period isn't one year")
                return days[0], days[1]
        raise ParseError("the report's period was not found")

    @staticmethod
    def _deposits(
        file: ReportFile, reading: list[str], period: tuple[date, date]
    ) -> list[ParsedTransaction]:
        """The deposits table: the total, the severance, employer's and member's parts, the
        salary, its month and the deposit day. It ends with its total row (the rows after it are
        deposits for the year's last salary, made after it: the next year's report's)."""
        lines = file.pdf_lines
        start = next((i for i, line in enumerate(reading) if DEPOSITS_START in line), None)
        if start is None:
            return []
        out: list[ParsedTransaction] = []
        row = re.compile(rf"^((?:{_MONEY}\s*){{5}})(\d\d)/(\d{{4}})\s*(\d\d)/(\d\d)/(\d{{4}})")
        for index in range(start + 1, len(lines)):
            with located(partial(file.pdf_location, "lines", index)):
                match = row.match(lines[index])
                if match is None:
                    numbers, text = _split(lines[index])
                    if text == TOTAL_WORD and len(_amounts(numbers) if numbers else []) == 4:
                        return out
                    continue
                total, severance, employer, member, salary = _amounts(match.group(1))
                if abs(severance + employer + member - total) > CENT_TOLERANCE:
                    raise ParseError(
                        f"deposit row {index}: the parts don't add up to the total",
                        gap=Gap(severance + employer + member - total, "ILS"),
                    )
                day = _date(match.group(4), match.group(5), match.group(6))
                if not period[0] <= day <= period[1]:
                    raise ParseError(f"deposit row {index}: dated outside the report's year")
                raw: dict[str, JSONValue] = {
                    "salary_month": f"{match.group(2)}/{match.group(3)}",
                    "salary": format(salary, "f"),
                    "member": format(member, "f"),
                    "employer": format(employer, "f"),
                    "severance": format(severance, "f"),
                }
                out.append(_row(index, day, YEARLY_DEPOSITS, total, raw))
        return out


class ClalQuarterly(_ClalPension):
    """The quarterly report (`דוח רבעוני`): the year to the quarter's end, in whole shekels,
    with the year's deposits."""

    version: ClassVar[str] = "clal-quarterly-1"

    def detect(self, file: ReportFile) -> float:
        lines = file.pdf_lines[:40]
        found = self._title(lines) is not None and _in_visual_order(QUARTERLY_TITLE, lines)
        return 0.9 if found else 0.0

    @staticmethod
    def _title(lines: list[str]) -> str | None:
        return next(
            (
                reading
                for line in lines
                if QUARTERLY_TITLE in (reading := logical(line)) and FUND_PREFIX in reading
            ),
            None,
        )

    @staticmethod
    def _period(reading: list[str]) -> tuple[date, date]:
        """The year to the quarter's end, from the title's `הרבעון <ordinal> <year>`."""
        for line in reading[:40]:
            ordinal = next((o for o in QUARTERS if o in line.split()), None)
            if QUARTER_WORD not in line.split() or ordinal is None:
                continue
            year = re.search(r"(?<!\d)(20\d\d)(?!\d)", line)
            if year is None:
                raise ParseError("the quarter's year was not found")
            month, day = QUARTERS[ordinal]
            return date(int(year.group(1)), 1, 1), date(int(year.group(1)), month, day)
        raise ParseError("the quarter was not found")

    def parse(self, file: ReportFile) -> ParseResult:
        lines = file.pdf_lines
        reading = [logical(line) for line in lines]
        if self._title(lines[:40]) is None:
            raise ParseError("fund name not found")
        period = self._period(reading)
        result = ParseResult(
            institution=self.institution,
            report_kind=self.report_kind,
            parser_version=self.version,
            period_from=period[0],
            period_to=period[1],
            account_name=f"{FUND_PREFIX} {self._fund_type(reading) or DEFAULT_TYPE}",
        )
        opening: Decimal | None = None
        current: Decimal | None = None
        deposits_total: Decimal | None = None
        figures = 2  # the opening and closing balances
        for index, line in enumerate(lines):
            with located(partial(file.pdf_location, "lines", index)):
                numbers, text = _split(line)
                match = re.fullmatch(r"(-?)([\d,]+)", numbers)
                if match is None:
                    continue
                label = _label(text)
                amount = _amount(match.group(2)) * (-1 if match.group(1) else 1)
                if label == OPENING:
                    opening = amount
                elif label == QUARTER_CLOSING:
                    current = amount
                elif opening is None or current is not None:
                    continue  # before the opening row or after the closing one: not a movement
                elif label == CURRENT_DEPOSITS:
                    deposits_total = amount
                elif amount:
                    figures += 1
                    result.transactions.append(_total(index, period, label, amount))
        if opening is None:
            raise ParseError("the balance at the start of the year was not found")
        if current is None:
            raise ParseError("the balance at the quarter's end was not found")
        deposits = self._deposits(file, period)
        listed = sum((d.amount_ccy for d in deposits), ZERO)
        if listed != (deposits_total or ZERO):
            raise ParseError(
                "this year's deposits don't add up to the deposits total",
                gap=Gap(listed - (deposits_total or ZERO), "ILS"),
            )
        result.transactions = deposits + result.transactions
        result.statement = Statement(opening, current, rounded=True)
        self._absorb_rounding(result, figures)
        self._check(result)
        return result

    @staticmethod
    def _deposits(file: ReportFile, period: tuple[date, date]) -> list[ParsedTransaction]:
        """The deposits table, in whole shekels: one piece of text per row holds the total, the
        severance, employer's and member's parts, the salary, its month and the deposit day."""
        row = re.compile(r"^((?:-?[\d,]+\s+){5})(\d\d/\d{4})\s+(\d\d)/(\d\d)/(\d{4})$")
        out: list[ParsedTransaction] = []
        for cell_row, line in enumerate(file.pdf_cells):
            with located(partial(file.pdf_location, "cells", cell_row)):
                for cell in line:
                    match = row.match(cell)
                    if match is None:
                        continue
                    total, severance, employer, member, salary = (
                        _amount(n) for n in match.group(1).split()
                    )
                    if abs(severance + employer + member - total) > ROUNDED_PARTS:
                        raise ParseError(
                            f"deposit row {len(out)}: the parts don't add up to the total",
                            gap=Gap(severance + employer + member - total, "ILS"),
                        )
                    day = _date(match.group(3), match.group(4), match.group(5))
                    if not period[0] <= day <= period[1]:
                        raise ParseError(
                            f"deposit row {len(out)}: dated outside the report's period"
                        )
                    raw: dict[str, JSONValue] = {
                        "salary_month": match.group(2),
                        "salary": format(salary, "f"),
                        "member": format(member, "f"),
                        "employer": format(employer, "f"),
                        "severance": format(severance, "f"),
                    }
                    out.append(_row(len(out), day, CURRENT_DEPOSITS, total, raw))
        return out


_OWN_LABELS = (
    FUND_PREFIX,
    *FUND_TYPES,
    FEE_REFUND,
    MOVEMENTS,
    BALANCE,
    QUARTER_CLOSING,
    *QUARTERS,
    QUARTER_WORD,
    YEARLY_PERIOD_MARK,
    DEPOSITS_START,
    TOTAL_WORD,
)
# The file's text is in visual order (`logical` undoes that): a label is printed reversed, so
# both its forms are known.
VOCABULARY: frozenset[str] = vocabulary(
    [*(labels := [*LABELS, *_OWN_LABELS]), *(logical(label) for label in labels)]
)
