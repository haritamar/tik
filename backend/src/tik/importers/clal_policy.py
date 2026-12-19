"""Clal (כלל) managers' insurance policies (ביטוח מנהלים): the yearly report, a PDF.

One policy, one account (institution `clal`, kind `pension`, retirement group, like a
Clal pension fund). The yearly report (`דוח שנתי מפורט לכל אחת מפוליסות ביטוח חיים
הכוללות מרכיב חיסכון`) follows the same regulator template as the pension reports, so it shares
their dating, sign and balance logic (`PensionReport` in importers/phoenix.py) and the visual
text order of Clal's PDFs (`logical`, importers/clal.py). What differs
(docs/PLAN.md, "Clal: managers' insurance policy"):

- **Eight money columns** in the movements table `תנועות ויתרות כספים בפוליסה`, not four: the
  total, then seven parts (the printed order). The total is the sum of the parts on every row and
  each column chains (the opening plus the rows is the closing). Rows are booked from the total
  column; the parts only check it.
- **The label wraps** over two or three lines (`רווחים בניכוי הוצאות ניהול` + `השקעות`): the row's
  first line is its label, completed from the labels known (`_complete`); an insurance cost row
  (`עלות ...`) keeps its first line.
- **A date comes on the line after its balance row** (the balance rows' labels end `ל-`), and its
  digits come out reversed: `5202.21.13` is 31.12.2025. A deposit row's two dates (salary month,
  deposit day) come out the same way.
- **Balance rows**: the opening (`יתרת החיסכון המצטבר ל-DD.MM.YYYY`, the day before the year),
  then, in a year that restates the previous closing, an adjustment row (`התאמות ליתרת סגירה
  לשנה קודמת`) and the opening again with it added (its balances are the statement's opening, so
  staging books the difference from the previous closing as a restated opening, as it does for
  the pension reports), the movements, the closing, and a redemption-value row that repeats the
  closing (never a second closing).
- **Reading order.** Rows are read only from lines printed in visual order (the amounts before
  the label); a table row in reading order fails loudly instead of being skipped.

The quarterly report of such a policy (`דו"ח רבעוני`) isn't read: it is detected, and its parse
says to upload the yearly report. Detection is by structure (the title and the movements label),
never by file name, and doesn't overlap the pension parsers' (their titles differ).
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from typing import ClassVar

from tik.db.enums import Institution, ReportKind
from tik.diagnostics import vocabulary
from tik.file_codes import FileCode
from tik.importers.base import (
    ZERO,
    Gap,
    JSONValue,
    ParsedTransaction,
    ParseError,
    ParseResult,
    ReportFile,
    Statement,
    UnreadReportError,
    located,
)
from tik.importers.clal import (
    _DMY_DOTS,
    CENT_TOLERANCE,
    FEE_REFUND,
    FUND_PREFIX,
    _split,
    logical,
)
from tik.importers.phoenix import (
    GAINS,
    RESTATED,
    PensionReport,
    _amounts,
    _date,
    _label,
    _row,
    _total,
)

ACCOUNT_NAME = "כלל ביטוח מנהלים"
COLUMNS = 8  # the total, then seven parts
TITLE_WORDS = (
    "דוח",
    "שנתי",
    "מפורט",
    "מפוליסות",
    "ביטוח",
    "חיים",
    "הכוללות",
    "מרכיב",
    "חיסכון",
)
QUARTERLY_TITLE = 'דו"ח רבעוני'
COMPANY = "כלל חברה לביטוח"
MOVEMENTS = "תנועות ויתרות כספים בפוליסה"
BALANCE = "יתרת החיסכון המצטבר"
DEPOSITS = "הפקדות כספים לפוליסה"
DEPOSITS_START = "פירוט הפקדות"
TRANSFER_IN = "כספים שהעברת לפוליסה"
TRANSFER_OUT = "כספים שהעברת מהפוליסה"
MANAGEMENT_FEE = "דמי ניהול שניגבו בשנה זו"
COST = "עלות"
TRACK_MARKER = "מסלול ההשקעה בו מנוהלים"
TOTAL_WORD = 'סה"כ'
ADJUSTMENT = RESTATED
# The labels a row's first printed line is completed to (the rest comes on the next lines).
KNOWN = (DEPOSITS, TRANSFER_IN, TRANSFER_OUT, MANAGEMENT_FEE, FEE_REFUND, RESTATED, *GAINS)
POLICY_PREFIX = "clal-policy-"  # every policy report's parser_version starts with it
VERSION = f"{POLICY_PREFIX}yearly-1"
TRACK_SEARCH_LINES = 250
CONTINUATION_LINES = 3  # lines after a row in which the rest of its label may come
AFTER_CLOSING = 6  # lines after the closing row in which its redemption-value row may come

_AMOUNT = r"-?\d{1,3}(?:,\d{3})*\.\d\d"
# A date in reading order ("31.12.2022") starts like an amount; its second dot rules it out.
_STARTS_WITH_AMOUNT = re.compile(rf"^\s*{_AMOUNT}(?!\.\d)")
_AMOUNT_TOKEN = re.compile(_AMOUNT)
# A date as the PDF stores it, in visual order: the whole text reversed (5202.21.13 is 31.12.2025).
_VISUAL_DATE = re.compile(r"(\d{4})\.(\d\d)\.(\d\d)")
# A deposit row: eight amounts, the salary month and the deposit day (each reversed as stored:
# `YY/MM` and `YY/MM/DD`), then the payer's name, which is never read.
_DEPOSIT_ROW = re.compile(rf"^((?:{_AMOUNT}\s*){{{COLUMNS}}})(\d\d/\d\d)\s+(\d\d/\d\d/\d\d)")


def _is_title(line: str) -> bool:
    words = line.split()
    return all(word in words for word in TITLE_WORDS)


def _visual_title(lines: list[str]) -> bool:
    """The yearly title is found in reading order only after reversing a line (never as stored)."""
    return any(_is_title(logical(line)) for line in lines) and not any(
        _is_title(line) for line in lines
    )


def _continuation(lines: list[str], index: int) -> list[str]:
    """The words of the lines after a row's first line, up to the next row (a wrapped label's
    rest, in reading order; page noise may sit among them: only containment is asked)."""
    words: list[str] = []
    for line in lines[index + 1 : index + 1 + CONTINUATION_LINES]:
        if _STARTS_WITH_AMOUNT.match(line):
            break
        words.extend(logical(line).split())
    return words


def _complete(label: str, following: list[str]) -> str:
    """A row's label as the first printed line gives it, completed to the known label it starts
    when the lines after it hold the rest (a wrapped label). Otherwise it stays as printed, and
    an unknown label stays UNKNOWN. An insurance cost keeps its first line."""
    if label in KNOWN or label.startswith(COST):
        return label
    found = [
        known
        for known in KNOWN
        if known.startswith(label) and set(known[len(label) :].split()) <= set(following)
    ]
    return found[0] if len(found) == 1 else label


def _day_after(lines: list[str], index: int, label: str) -> date | None:
    """The date a balance row names: in its own label, else on the lines after it (up to the
    next row). Dates come out reversed in visual order, so a line is tried both ways."""
    found = _DMY_DOTS.search(label)
    follow = index + 1
    while found is None and follow < min(index + 4, len(lines)):
        line = lines[follow]
        if _STARTS_WITH_AMOUNT.match(line):
            break
        visual = _VISUAL_DATE.search(line)
        found = _DMY_DOTS.search(visual.group(0)[::-1] if visual else line)
        follow += 1
    return _date(*found.groups()) if found else None


def _near(a: list[Decimal], b: list[Decimal]) -> bool:
    return all(abs(x - y) <= CENT_TOLERANCE for x, y in zip(a, b, strict=True))


def _read_row(line: str) -> tuple[list[Decimal], str] | None:
    """A table row printed in visual order: its eight amounts (the total, then the parts, which
    must add up to it) and its label in reading order; None for a line that isn't a row. A line
    with the amounts after its label (reading order) isn't read: fail instead of skipping it."""
    if not _STARTS_WITH_AMOUNT.match(line):
        if len(_AMOUNT_TOKEN.findall(line)) >= COLUMNS:
            raise ParseError("a table row is printed in reading order, which isn't read yet")
        return None
    numbers, text = _split(line)
    amounts = _amounts(numbers)
    if len(amounts) != COLUMNS:
        raise ParseError(f"{_label(text)}: expected {COLUMNS} amounts, found {len(amounts)}")
    if abs(sum(amounts[1:]) - amounts[0]) > CENT_TOLERANCE:
        raise ParseError(
            f"{_label(text)}: the parts don't add up to the total",
            gap=Gap(sum(amounts[1:]) - amounts[0], "ILS"),
        )
    return amounts, _label(text)


class ClalPolicyYearly(PensionReport):
    """The yearly report of a managers' insurance policy."""

    institution: ClassVar[Institution] = Institution.CLAL
    version: ClassVar[str] = VERSION
    refunds: ClassVar[frozenset[str]] = frozenset({FEE_REFUND})

    def detect(self, file: ReportFile) -> float:
        lines = file.pdf_lines
        if not _visual_title(lines):
            return 0.0
        return 0.95 if any(MOVEMENTS in logical(line) for line in lines) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        lines = file.pdf_lines
        reading = [logical(line) for line in lines]
        begin = next((i for i, line in enumerate(reading) if MOVEMENTS in line), None)
        if begin is None:
            raise ParseError(f"section {MOVEMENTS!r} not found")
        if any(MOVEMENTS in line for line in reading[begin + 1 :]):
            raise ParseError("the report holds more than one policy's movements, which isn't read")
        table = self._table(file, lines, begin)
        period = (table.opening_day + timedelta(days=1), table.closing_day)
        result = ParseResult(
            institution=self.institution,
            report_kind=self.report_kind,
            parser_version=self.version,
            period_from=period[0],
            period_to=period[1],
            account_name=ACCOUNT_NAME,
            track_name=self._track(reading),
        )
        deposits_total: Decimal | None = None
        for index, label, amounts in table.movements:
            if label == DEPOSITS:
                deposits_total = amounts[0]
            elif amounts[0]:
                row = _total(index, period, label, amounts[0])
                row.raw["parts"] = ",".join(format(p, "f") for p in amounts[1:])
                result.transactions.append(row)
        result.statement = Statement(
            table.opening[0],
            table.closing[0],
            printed_opening=table.balances[0][0][0] if len(table.balances) == 3 else None,
        )
        deposits = self._deposits(file, lines, begin, period)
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
    def _track(reading: list[str]) -> str | None:
        """The investment track the policy names: what precedes `מסלול ההשקעה בו מנוהלים`. None
        when the report doesn't say; never an error. It is parsed but not used: only pension
        reports' tracks are stored (`TRACK_REPORTS`), as the public track files cover pension
        and gemel funds, not insurance policies."""
        for line in reading[:TRACK_SEARCH_LINES]:
            if TRACK_MARKER in line:
                return line.split(TRACK_MARKER, 1)[0].strip(" :*-") or None
        return None

    @classmethod
    def _table(cls, file: ReportFile, lines: list[str], begin: int) -> _Table:
        """The movements table: its balances, checked against each other, and its movement rows
        (the adjustment row is only checked: staging books it as a restated opening)."""
        balances: list[tuple[list[Decimal], date | None]] = []
        movements: list[tuple[int, str, list[Decimal]]] = []
        adjustments: list[list[Decimal]] = []
        closing_at: int | None = None
        for index in range(begin + 1, len(lines)):
            with located(partial(file.pdf_location, "lines", index)):
                if closing_at is not None and index > closing_at + AFTER_CLOSING:
                    break
                try:
                    row = _read_row(lines[index])
                except ParseError:
                    if closing_at is not None and BALANCE not in logical(lines[index]):
                        break  # another table, after this one
                    raise
                if row is None:
                    continue
                amounts, text = row
                if closing_at is not None:
                    # The closing is read: only its redemption-value row may follow it.
                    if BALANCE not in text:
                        raise ParseError(f"{text}: a row after the closing balance")
                    if not _near(amounts, balances[-1][0]):
                        raise ParseError("the redemption value isn't the closing balance")
                    break
                if BALANCE in text:
                    day = _day_after(lines, index, text)
                    adjusted = bool(adjustments) and not movements and len(balances) == 1
                    balances.append((amounts, day))
                    if adjusted:
                        restated = [
                            opening + sum(a[j] for a in adjustments)
                            for j, opening in enumerate(balances[0][0])
                        ]
                        if not _near(restated, amounts):
                            raise ParseError("the adjustments don't lead to the opening balance")
                    elif len(balances) > 1:
                        closing_at = index
                    continue
                if not balances:
                    raise ParseError(f"{text}: a row before the opening balance")
                label = _complete(text, _continuation(lines, index))
                if label == ADJUSTMENT:
                    if movements or len(balances) != 1:
                        raise ParseError("an adjustment row after the movements has begun")
                    adjustments.append(amounts)
                else:
                    movements.append((index, label, amounts))
        if closing_at is None:
            raise ParseError("expected an opening and a closing balance")
        opening = balances[1][0] if len(balances) == 3 else balances[0][0]
        closing = balances[-1][0]
        return cls._verified(_Table(opening, closing, movements, balances))

    @staticmethod
    def _verified(table: _Table) -> _Table:
        """Each column chains (the opening plus the movements makes the closing), and the
        balances are dated the day before the year and its last day."""
        moved = [sum(m[2][j] for m in table.movements) for j in range(COLUMNS)]
        for j in range(COLUMNS):
            if abs(table.opening[j] + moved[j] - table.closing[j]) > CENT_TOLERANCE:
                raise ParseError(
                    f"column {j + 1} doesn't chain: the opening plus the rows isn't the closing",
                    gap=Gap(table.opening[j] + moved[j] - table.closing[j], "ILS"),
                )
        first, last = table.balances[0][1], table.balances[-1][1]
        if first is None or last is None:
            raise ParseError("a balance row isn't dated")
        if (first.month, first.day) != (12, 31) or (last.month, last.day) != (12, 31):
            raise ParseError("a balance row isn't dated the year's last day")
        if last.year != first.year + 1:
            raise ParseError("the report's period isn't one year")
        table.opening_day, table.closing_day = first, last
        return table

    @staticmethod
    def _deposits(
        file: ReportFile, lines: list[str], begin: int, period: tuple[date, date]
    ) -> list[ParsedTransaction]:
        """The deposits table (before the movements): per deposit its eight amounts, its salary
        month and its day. It ends at its total row; rows after it are deposits for the year's
        last salary, made after it (the next year's report's)."""
        out: list[ParsedTransaction] = []
        start = next((i for i in range(begin) if DEPOSITS_START in logical(lines[i])), begin)
        for index in range(start, begin):
            with located(partial(file.pdf_location, "lines", index)):
                match = _DEPOSIT_ROW.match(lines[index])
                if match is None:
                    numbers, text = _split(lines[index])
                    if text == TOTAL_WORD and _STARTS_WITH_AMOUNT.match(numbers or " "):
                        return out
                    continue
                amounts = _amounts(match.group(1))
                if abs(sum(amounts[1:]) - amounts[0]) > CENT_TOLERANCE:
                    raise ParseError(
                        f"deposit row {index}: the parts don't add up to the total",
                        gap=Gap(sum(amounts[1:]) - amounts[0], "ILS"),
                    )
                day, month, year = match.group(3)[::-1].split("/")
                deposited = _date(day, month, str(2000 + int(year)))
                if not period[0] <= deposited <= period[1]:
                    raise ParseError(f"deposit row {index}: dated outside the report's year")
                salary_month, salary_year = match.group(2)[::-1].split("/")
                raw: dict[str, JSONValue] = {
                    "salary_month": f"{salary_month}/20{salary_year}",
                    "parts": ",".join(format(p, "f") for p in amounts[1:]),
                }
                out.append(_row(index, deposited, DEPOSITS, amounts[0], raw))
        return out


class _Table:
    """The movements table as read: the balances before the movements and at the closing, the
    movement rows and every balance row (with its date)."""

    def __init__(
        self,
        opening: list[Decimal],
        closing: list[Decimal],
        movements: list[tuple[int, str, list[Decimal]]],
        balances: list[tuple[list[Decimal], date | None]],
    ) -> None:
        self.opening = opening
        self.closing = closing
        self.movements = movements
        self.balances = balances
        self.opening_day = self.closing_day = date.min


class ClalPolicyQuarterly:
    """The quarterly report of a Clal policy: found, so it isn't mistaken for another report,
    but not read yet (every year it falls in has a yearly report)."""

    institution: ClassVar[Institution] = Institution.CLAL
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = "clal-policy-quarterly-0"

    def detect(self, file: ReportFile) -> float:
        lines = file.pdf_lines[:40]
        named = any(QUARTERLY_TITLE in (r := logical(line)) and COMPANY in r for line in lines)
        pension = any(FUND_PREFIX in logical(line) for line in lines)
        return 0.9 if named and not pension else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        raise UnreadReportError(
            FileCode.POLICY_QUARTERLY_NOT_READ,
            "a quarterly report of an insurance policy isn't read yet: upload the yearly report",
        )

    def finalize(self, result: ParseResult) -> None:  # pragma: no cover - parse never returns
        pass


_OWN_LABELS = (
    *TITLE_WORDS,
    QUARTERLY_TITLE,
    COMPANY,
    ACCOUNT_NAME,
    MOVEMENTS,
    BALANCE,
    DEPOSITS,
    DEPOSITS_START,
    TRANSFER_IN,
    TRANSFER_OUT,
    MANAGEMENT_FEE,
    COST,
    TRACK_MARKER,
    TOTAL_WORD,
    *KNOWN,
)
# The file's text is in visual order (`logical` undoes that): a label is printed reversed, so
# both its forms are known.
VOCABULARY: frozenset[str] = vocabulary([*_OWN_LABELS, *(logical(label) for label in _OWN_LABELS)])
