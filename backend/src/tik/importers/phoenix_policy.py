"""Phoenix (הפניקס) managers' insurance policies (ביטוח מנהלים): the yearly report, a PDF.

One policy, one account (institution `phoenix`, kind `pension`, retirement group), never a Phoenix
pension fund's (ingest/account_match.py). The report follows the regulator template of Clal's
policy report (importers/clal_policy.py) and shares the pension reports' dating, sign and balance
logic (`PensionReport` in importers/phoenix.py). What differs
(docs/plan/05-parsers/20-phoenix-managers-insurance-policy.md):

- **Text in reading order:** a row is its label, then eight amounts run together: seven parts and
  **the total last**. The label wraps onto the next lines, and so does a balance row's date.
- **The disability part** (`אובדן כושר עבודה`) of the deposits is inside their total but outside
  the savings: it pays its fee and the covers' costs. What it doesn't use, the report takes out of
  the gains row's total (`_check_gains`).
- **Deposits** come from the deposits table, up to its total row. Those listed after it ("made
  after the year's end") are never booked: the next report has them, in its own table or in an
  adjusted opening, which is the statement's opening (staging books the difference).

Rows are booked from the total column; the parts only check it. Anything else fails loudly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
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
from tik.importers.clal_policy import TITLE_WORDS, _is_title
from tik.importers.phoenix import (
    _AMOUNT,
    GAINS,
    MOVEMENTS_END,
    PERIOD_SUFFIX,
    RESTATED,
    PensionReport,
    PhoenixYearly,
    _amounts,
    _date,
    _label,
    _row,
    _section,
    _total,
)

ACCOUNT_NAME = "הפניקס ביטוח מנהלים"
POLICY_PREFIX = "phoenix-policy-"  # every policy report's parser_version starts with it
VERSION = f"{POLICY_PREFIX}yearly-1"
COMPANY = "הפניקס חברה לביטוח"
COMPANY_LINES = 5  # the insurer is named within these lines of the title
MOVEMENTS = "תנועות ויתרות כספים בפוליסה"
BALANCE, BALANCE_REST, UPDATED = "יתרת החיסכון", "המצטבר", "מעודכנת"
DEPOSITS = "הפקדות כספים לפוליסה"
TRANSFER_IN = "כספים שהעברת לפוליסה"
TRANSFER_OUT = "כספים שהעברת מהפוליסה"
WITHDRAWAL = "כספים שמשכת מהפוליסה"
MANAGEMENT_FEE = "דמי ניהול שנגבו בשנה זו"
COST = "עלות הביטוח למקרה"  # a cover's cost: its first line; which cover comes on the next ones
DEPOSITS_START = "פירוט הפקדות כספים לפוליסה בשנת"
NO_DEPOSITS = "לא היו הפקדות שוטפות"
TOTAL_WORD = 'סה"כ'
# The labels a row's first printed line is completed to.
KNOWN = (DEPOSITS, TRANSFER_IN, TRANSFER_OUT, WITHDRAWAL, MANAGEMENT_FEE, RESTATED, *GAINS)

PARTS = 7  # then the total
DISABILITY = 5  # the part that pays for the disability cover
# The deposits table's four parts (after the salary), as columns of the movements table.
DEPOSIT_COLUMNS = (0, 3, 4, DISABILITY)
PART_TOLERANCE = Decimal("0.02")  # a row's parts against its total, each rounded
CHAIN_TOLERANCE = Decimal("0.05")  # the total column's chain, over the year's rows
CONTINUATION_LINES = 3  # lines after a row in which the rest of its label may come

_SHORT_DATE = re.compile(r"(?<!\d)(\d\d)/(\d\d)/(\d\d)(?!\d)")
_DEPOSIT_ROW = re.compile(r"(\d\d)/(\d\d)/(\d{4})(\d\d/\d{4})(.*)")
_EMPTY_SALARY = re.compile(r"\d\d/\d{4}0\.00")  # a split total row's month and salary cells


@dataclass
class _Line:
    """A row of the movements table: its line, its label, its parts and its total."""

    index: int
    label: str
    parts: list[Decimal]
    total: Decimal

    @property
    def off(self) -> Decimal:
        """How far the parts are above the total."""
        return sum(self.parts, ZERO) - self.total


@dataclass
class _Table:
    """The movements table, checked: the opening (adjusted, when the report adjusts it), the
    closing and the movements between them; `printed_opening` is the total before an adjustment."""

    opening: _Line
    closing: _Line
    movements: list[_Line] = field(default_factory=list)
    printed_opening: Decimal | None = None


def _following(section: list[tuple[int, str]], at: int) -> list[str]:
    """The lines after a row, up to the next row: the rest of its label."""
    out: list[str] = []
    for _, line in section[at + 1 : at + 1 + CONTINUATION_LINES]:
        if _AMOUNT.search(line):
            break
        out.append(line)
    return out


def _complete(first: str, following: list[str]) -> str:
    """The known label a row's first line starts, when the next lines are exactly its rest; else
    the first line as printed (a cover's cost, or an unseen label, which stays UNKNOWN)."""
    text = first
    for rest in ["", *following]:
        text = f"{text} {_label(rest)}".strip()
        if text in KNOWN:
            return text
    return first


def _read(index: int, line: str) -> _Line:
    start = _AMOUNT.search(line)
    assert start is not None  # the caller found an amount
    label, amounts = _label(line[: start.start()]), _amounts(line[start.start() :])
    if not label or len(amounts) != PARTS + 1:
        raise ParseError(
            f"{label}: expected {PARTS} parts and their total, found {len(amounts)} amounts"
        )
    return _Line(index, label, amounts[:PARTS], amounts[PARTS])


def _require(gap: Decimal, message: str, tolerance: Decimal = ZERO) -> None:
    if abs(gap) > tolerance:
        raise ParseError(message, gap=Gap(gap, "ILS"))


def _balance_day(following: list[str]) -> date:
    """A balance row's date, on the lines after it."""
    text = " ".join(following)
    found = _SHORT_DATE.search(text)
    if BALANCE_REST not in text or found is None:
        raise ParseError("a balance row isn't dated")
    day, month, year = found.groups()
    return _date(day, month, f"20{year}")


def _check_gains(table: _Table) -> None:
    """The disability part never stays in the savings: the deposits' part pays its fee and the
    covers' costs, and what is left unused is taken out of the gains row's total, so the gains'
    parts exceed their total by exactly that.

    The gains are booked at that printed total, like every other row (proposed, the maintainer
    may still choose otherwise: docs/plan/05-parsers/20-phoenix-managers-insurance-policy.md)."""
    _require(table.opening.parts[DISABILITY], "the opening balance holds disability cover money")
    _require(table.closing.parts[DISABILITY], "the closing balance holds disability cover money")
    unused = sum((m.parts[DISABILITY] for m in table.movements), ZERO)
    if unused < -PART_TOLERANCE:
        raise ParseError("the disability cover cost more than its deposits", gap=Gap(unused, "ILS"))
    off = sum((m.off for m in table.movements if m.label in GAINS), ZERO)
    _require(
        off - unused,
        "the gains' parts and total don't differ by the unused disability deposits",
        PART_TOLERANCE,
    )


class PhoenixPolicyYearly(PensionReport):
    """The yearly report of a managers' insurance policy."""

    institution: ClassVar[Institution] = Institution.PHOENIX
    version: ClassVar[str] = VERSION

    def detect(self, file: ReportFile) -> float:
        lines = file.pdf_lines
        title = next((i for i, line in enumerate(lines) if _is_title(line)), None)
        if title is None or not any(MOVEMENTS in line for line in lines):
            return 0.0
        named = any(COMPANY in line for line in lines[title : title + COMPANY_LINES])
        return 0.95 if named else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        lines = file.pdf_lines
        if sum(MOVEMENTS in line for line in lines) > 1:
            raise ParseError("the report holds more than one policy's movements, which isn't read")
        period = PhoenixYearly._period(lines)
        table = self._table(file, period)
        result = ParseResult(
            institution=self.institution,
            report_kind=self.report_kind,
            parser_version=self.version,
            period_from=period[0],
            period_to=period[1],
            account_name=ACCOUNT_NAME,
            statement=Statement(
                table.opening.total, table.closing.total, printed_opening=table.printed_opening
            ),
        )
        result.transactions = self._deposits(file, period, table)
        for move in table.movements:
            if move.label != DEPOSITS and move.total:
                row = _total(move.index, period, move.label, move.total)
                row.raw["columns"] = ",".join(format(p, "f") for p in move.parts)
                result.transactions.append(row)
        self._absorb_rounding(result, 0, CHAIN_TOLERANCE)
        self._check(result)
        return result

    @classmethod
    def _table(cls, file: ReportFile, period: tuple[date, date]) -> _Table:
        section = _section(file.pdf_lines, MOVEMENTS, MOVEMENTS_END)
        balances: list[_Line] = []
        adjustments: list[_Line] = []
        movements: list[_Line] = []
        closed = False
        before = period[0] - timedelta(days=1)
        for at, (index, line) in enumerate(section):
            if not _AMOUNT.search(line):
                continue
            with located(partial(file.pdf_location, "lines", index)):
                row = _read(index, line)
                following = _following(section, at)
                if closed:
                    raise ParseError(f"{row.label}: a row after the closing balance")
                if row.label.startswith(BALANCE):
                    _require(row.off, f"{row.label}: the parts don't add up to the total")
                    updated = any(UPDATED in text for text in following)
                    if updated != (len(balances) == 1 and bool(adjustments) and not movements):
                        raise ParseError("an adjusted opening balance without its adjustment")
                    closed = bool(balances) and not updated
                    if _balance_day(following) != (period[1] if closed else before):
                        raise ParseError("a balance row isn't dated at the period's start or end")
                    balances.append(row)
                    continue
                if not balances:
                    raise ParseError(f"{row.label}: a row before the opening balance")
                row.label = _complete(row.label, following)
                if row.label == RESTATED:
                    if movements or len(balances) != 1:
                        raise ParseError("an adjustment row after the movements has begun")
                    _require(row.off, f"{row.label}: the parts don't add up to the total")
                    adjustments.append(row)
                    continue
                if adjustments and len(balances) == 1:
                    raise ParseError("an adjustment without the adjusted opening balance")
                if row.label == DEPOSITS:
                    _require(row.off, f"{row.label}: the parts don't add up to the total")
                elif row.label not in GAINS and row.label != COST:
                    _require(
                        row.off, f"{row.label}: the parts don't add up to the total", PART_TOLERANCE
                    )
                movements.append(row)
        if not closed:
            raise ParseError("expected an opening and a closing balance")
        if adjustments:
            first, adjusted = balances[0], balances[1]
            for j in range(PARTS):
                moved = sum((a.parts[j] for a in adjustments), ZERO)
                _require(
                    first.parts[j] + moved - adjusted.parts[j],
                    "the adjustments don't lead to the adjusted opening balance",
                )
        table = _Table(
            balances[-2], balances[-1], movements, balances[0].total if adjustments else None
        )
        cls._verify(table)
        return table

    @staticmethod
    def _verify(table: _Table) -> None:
        """Every part but the disability one chains exactly (that one, and the gains: see
        `_check_gains`), and the covers' costs add up together: the report may split a cost
        between the covers differently in the total column. The total column's own chain is
        checked when its rounding is booked."""
        for j in range(PARTS):
            if j == DISABILITY:
                continue
            moved = sum((m.parts[j] for m in table.movements), ZERO)
            _require(
                table.opening.parts[j] + moved - table.closing.parts[j],
                f"column {j + 1} doesn't chain: the opening plus the rows isn't the closing",
            )
        costs = sum((m.off for m in table.movements if m.label == COST), ZERO)
        _require(costs, f"{COST}: the parts don't add up to the totals", PART_TOLERANCE)
        _check_gains(table)

    @classmethod
    def _deposits(
        cls, file: ReportFile, period: tuple[date, date], table: _Table
    ) -> list[ParsedTransaction]:
        """The deposits table: per deposit its day, its salary month, the salary, four parts and
        their total. It ends at its total row; a year without deposits says so instead."""
        out: list[ParsedTransaction] = []
        sums = [ZERO] * (len(DEPOSIT_COLUMNS) + 1)
        section = _section(file.pdf_lines, DEPOSITS_START, MOVEMENTS)
        ended = False
        for at, (index, line) in enumerate(section):
            with located(partial(file.pdf_location, "lines", index)):
                if line.startswith(NO_DEPOSITS) and not out:
                    ended = True
                    break
                # The table's heading `סה"כ הפקדות` has a word after it; the total row, amounts.
                if line == TOTAL_WORD or re.match(rf"{TOTAL_WORD} ?\d", line):
                    if cls._totals(section, at) != sums:
                        raise ParseError("the deposits table doesn't add up to its total row")
                    ended = True
                    break
                match = _DEPOSIT_ROW.fullmatch(line)
                if match is None:
                    if _AMOUNT.search(line) or re.match(r"\d\d/\d\d/", line):
                        raise ParseError(f"deposit row {index}: an unknown layout")
                    continue
                amounts = _amounts(match.group(5))
                if len(amounts) != len(sums) + 1:
                    raise ParseError(
                        f"deposit row {index}: expected salary, {len(DEPOSIT_COLUMNS)} parts "
                        "and a total"
                    )
                parts, total = amounts[1:-1], amounts[-1]
                _require(
                    sum(parts, ZERO) - total,
                    f"deposit row {index}: the parts don't add up to the total",
                )
                day = _date(*match.groups()[:3])
                if not period[0] <= day <= period[1]:
                    raise ParseError(f"deposit row {index}: dated outside the report's year")
                sums = [a + b for a, b in zip(sums, amounts[1:], strict=True)]
                raw: dict[str, JSONValue] = {
                    "salary_month": match.group(4),
                    "columns": ",".join(format(p, "f") for p in parts),
                }
                out.append(_row(index, day, DEPOSITS, total, raw))
        if not ended:
            raise ParseError("the deposits table's total row was not found")
        booked = [m for m in table.movements if m.label == DEPOSITS]
        stated = [sum((m.parts[j] for m in booked), ZERO) for j in range(PARTS)]
        listed = [ZERO] * PARTS
        for column, value in zip(DEPOSIT_COLUMNS, sums, strict=False):
            listed[column] = value
        _require(
            sums[-1] - sum((m.total for m in booked), ZERO),
            "the deposits table doesn't add up to the deposits total",
        )
        if listed != stated:
            raise ParseError("the deposits table's parts aren't the movements table's")
        return out

    @staticmethod
    def _totals(section: list[tuple[int, str]], at: int) -> list[Decimal]:
        """The total row's amounts: on its own line, or on the lines after it, where the row's
        empty month and salary cells may come first."""
        text = section[at][1].removeprefix(TOTAL_WORD)
        rest = [line for _, line in section[at + 1 : at + 3]]
        if not text and rest and _EMPTY_SALARY.fullmatch(rest[0]):
            rest = rest[1:]
        return _amounts(text or (rest[0] if rest else ""))


VOCABULARY: frozenset[str] = vocabulary(
    [
        *TITLE_WORDS,
        ACCOUNT_NAME,
        COMPANY,
        MOVEMENTS,
        MOVEMENTS_END,
        PERIOD_SUFFIX,
        BALANCE,
        BALANCE_REST,
        UPDATED,
        COST,
        DEPOSITS_START,
        NO_DEPOSITS,
        TOTAL_WORD,
        *KNOWN,
    ]
)
