"""Phoenix (הפניקס) pension funds: the yearly and quarterly reports and the current-balance page,
all PDFs.

A pension fund reports balances, not units: no securities, no prices. Each report gives the
account's balance before its period, the period's movements as totals per kind (deposits, money
transferred in or out, gains, management fees, insurance, the actuarial adjustment) and the
balance at its end. A movement becomes rows, all in shekels, with no security:

- **Deposits:** one row per deposit, dated, from the report's deposits table (its rows must add up
  to the deposits total).
- **Management fees and insurance:** charged monthly but reported per period, so the total is
  spread evenly over the period's months (each at its month's end, the last at the period's
  end), from the month of the first deposit when the period opens at zero. Approximate timing.
- **Gains and the actuarial adjustment:** at the period's end; the reports don't say when within
  it they were credited.
- **Anything else** (a transfer to or from another fund, a withdrawal): the report gives only its
  period (kept in `date_range`), so its date is estimated, labelled in `raw["date_basis"]`:
  money into a fund that opened the period empty came with its first deposit ("first deposit");
  otherwise the period's middle ("mid-period"). After a commit, `ingest/estimates.py` replaces an
  estimate with the date of the matching movement in another of the portfolio's accounts, when
  there is exactly one; the user can also give the date (`row_dates` on import).

Labels are classified by action mappings, so an unseen label stays UNKNOWN. Types are decided
before `finalize` places the rows in time.

Checks: every report's opening balance plus its movements must equal its closing balance (the
yearly report per column too: the total is the sum of the member's, the employer's and the
severance parts). The quarterly report and the current-balance page round to the shekel; a
difference within their rounding is booked into the gains row, with a warning. Rows the reports
haven't shown yet (an adjustment to the previous year's closing balance) fail loudly.

The yearly report (`דוח שנתי מפורט לעמיתים בקרן פנסיה חדשה`) is exact to the agora. The
quarterly report (`דוח רבעוני`) covers the year to the quarter's end and the current-balance page
(printed from the website) the year to its update date, both rounded to the shekel; a later one
replaces an earlier one, and the yearly report for the same year replaces them. A report that
starts where the previous one didn't end (the fund restated the balance) is handled on import
(ingest/staging.py, `_restate`). None has an account number (the member's ID isn't one), so
files are matched to an account by their balances, and a new account is named after the fund.
See docs/plan/05-parsers/10-phoenix-pension-funds.md.
"""

from __future__ import annotations

import calendar
import re
from bisect import bisect_right
from collections.abc import Callable
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from functools import partial
from typing import Any, ClassVar

from tik.db.enums import Institution, ReportKind, TransactionType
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
from tik.notes import Note

YEARLY_TITLE = "דוח שנתי מפורט לעמיתים בקרן פנסיה חדשה"
CURRENT_TITLE = "מה השתנה בקרן הפנסיה שלך"
FUND_PREFIX = "הפניקס פנסיה"
YEARLY_DEPOSITS = "הפקדות כספים לחשבון"
CURRENT_DEPOSITS = "כספים שהופקדו לקרן"
QUARTERLY_TITLE = "דוח רבעוני"
QUARTERLY_FUND = "בקרן הפנסיה החדשה"
OPENING = "יתרת הכספים בקרן בתחילת השנה"
# A report that starts its period away from where the account's previous report ended: the fund
# restated the balance in between (refunded an overpaid deposit, say). Staging books the
# difference as money in or out at the period's start (ingest/staging.py, `_restate`), under
# the label the yearly report's glossary gives such a change.
TRACK_MARKER = "מסלול ההשקעה"
TRACK_SEARCH_LINES = 80
# The parser versions of the yearly reports, which name the investment track (summary_json
# "track_name" of their imports).
TRACK_REPORTS = ("phoenix-yearly-", "clal-yearly-")
RESTATED = "התאמות ליתרת סגירה לשנה קודמת"
GAINS = (
    "רווחים בניכוי הוצאות ניהול השקעות",
    "רווחים/הפסדים בניכוי הוצאות ניהול השקעות",
    "הפסדים בניכוי הוצאות ניהול השקעות",
)
SPREAD = {TransactionType.FEE_MGMT, TransactionType.INSURANCE}  # charged monthly
AT_PERIOD_END = {TransactionType.FUND_RETURN}
# The sign a row of this type must have; anything else is misread or unseen.
SIGNS = {
    TransactionType.CASH_DEPOSIT: 1,
    TransactionType.CASH_WITHDRAWAL: -1,
    TransactionType.FEE_MGMT: -1,
    TransactionType.INSURANCE: -1,
}
CENT = Decimal("0.01")
# Labels the parsers find by text (section starts and ends, boxes, table markers).
FUND_LABEL = "שם הקרן"
MOVEMENTS_START, MOVEMENTS_END = "תנועות ויתרות כספים בקרן", "דמי ניהול שנגבו בפועל"
BALANCE_ROW = "יתרת החיסכון המצטבר"
YEARLY_DEPOSITS_START = "פירוט הפקדות כספים בקרן בשנת"
TOTAL_ROW = ':סה"כ'
PERIOD_SUFFIX = "דוח שנתי לתקופה"
CURRENT_BOX, CURRENT_BOX_END = "יתרה נוכחית", "פירוט יתרת הכספים"
CURRENT_BALANCE = "יתרת הכספים בקרן נכון ל"
CURRENT_DEPOSITS_START = "פירוט הפקדות"
QUARTER_CLOSING_LABEL = "יתרת הכספים בקרן ליום"
FUND_KINDS = ("מקיפה", "משלימה")
UPDATED = "מעודכנת"  # the balance row that follows an adjustment: the restated opening
ADJUSTMENT_MARKS = ("התאמות", UPDATED)
CLAL_PREFIX = "כלל פנסיה"  # a Clal report in logical order isn't Phoenix's

# Amounts have exactly two decimals; pypdf runs a row's amounts together, so they are read
# left to right by that shape ("1,234.56-7.00" is 1,234.56 and -7.00).
_AMOUNT = re.compile(r"-?\d{1,3}(?:,\d{3})*\.\d\d")
_DMY = r"(\d{1,2})\.(\d{1,2})\.(\d{4})"


def _amount(text: str) -> Decimal:
    return Decimal(text.replace(",", ""))


def _amounts(text: str) -> list[Decimal]:
    """A row's amounts, which must make up all of `text` (nothing skipped or left over)."""
    found = _AMOUNT.findall(text)
    if "".join(found) != text.replace(" ", ""):
        raise ParseError(f"unreadable amounts {text!r}")
    return [_amount(a) for a in found]


def _row_amounts(index: int, text: str) -> list[Decimal]:
    """A deposit row's amounts. A row may hold the employer's name, which no message may carry
    (nor its cause or context), so a misread names the row's index only."""
    try:
        return _amounts(text)
    except ParseError:
        pass  # raised below, outside the handler, so nothing links back to the text
    raise ParseError(f"deposit row {index}: unreadable amounts")


def _date(day: str, month: str, year: str) -> date:
    try:
        return date(int(year), int(month), int(day))
    except ValueError as e:
        raise ParseError(f"invalid date {day}.{month}.{year}") from e


def _label(text: str) -> str:
    return text.strip(" *:")


def _fund(lines: list[str], marker: str | None) -> str:
    """The fund's name, e.g. "הפניקס פנסיה מקיפה" (after `marker` on its line when given)."""
    for line in lines:
        if marker is not None and marker in line:
            name = line.split(marker, 1)[1].strip()
        elif marker is None and line.startswith(FUND_PREFIX):
            name = line
        else:
            continue
        if name.startswith(FUND_PREFIX):
            return name
    raise ParseError("fund name not found")


def track_name(lines: list[str]) -> str | None:
    """The investment track a yearly report names, from its `מסלול ההשקעה` line (in the first
    lines): what follows the marker, else what precedes it (the label and its value come out of
    the PDF on one line, in either order), plus the next line when that continues the name (not
    empty, no digit, no colon, not a numbered heading). None when the report doesn't say; never
    an error: the name only helps to suggest a track."""
    for index, line in enumerate(lines[:TRACK_SEARCH_LINES]):
        if TRACK_MARKER not in line:
            continue
        before, after = (side.strip(" :*-") for side in line.split(TRACK_MARKER, 1))
        name = after or before
        if not name:
            return None
        follow = lines[index + 1].strip() if index + 1 < len(lines) else ""
        if (
            follow
            and not re.search(r"\d", follow)
            and ":" not in follow
            and not re.match(r"^\S{1,2}[.)]\s", follow)
        ):
            name = f"{name} {follow.strip(' :*-')}".strip()
        return name
    return None


def _section(lines: list[str], start: str, end: str) -> list[tuple[int, str]]:
    """The (index, line) pairs after the first line containing `start`, up to `end`."""
    begin = next((i for i, line in enumerate(lines) if start in line), None)
    if begin is None:
        raise ParseError(f"section {start!r} not found")
    out: list[tuple[int, str]] = []
    for i in range(begin + 1, len(lines)):
        if end in lines[i]:
            return out
        out.append((i, lines[i]))
    raise ParseError(f"end of section {start!r} not found")


def _row(
    index: int, day: date, label: str, amount: Decimal, raw: dict[str, JSONValue]
) -> ParsedTransaction:
    return ParsedTransaction(
        file_row_index=index,
        value_date=day,
        raw_action=label,
        currency="ILS",
        amount_ccy=amount,
        amount_ils=amount,
        raw={"label": label, **raw},
    )


def _total(index: int, period: tuple[date, date], label: str, amount: Decimal) -> ParsedTransaction:
    """A movement the report gives as a period total: placed in time by `finalize`."""
    row = _row(index, period[1], label, amount, {"total": format(amount, "f")})
    row.date_range = period
    return row


def _month_ends(start: date, end: date) -> list[date]:
    """The last day of every month from `start`'s to `end`'s; the last one is `end` itself."""
    out = []
    year, month = start.year, start.month
    while (year, month) < (end.year, end.month):
        out.append(date(year, month, calendar.monthrange(year, month)[1]))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return [*out, end]


def folded_day(raw: dict[str, Any], anchor: date) -> date:
    """Where a row tik dated itself (a spread fee or insurance part, a period-end row) falls when
    its period ends at `anchor`: a fund that closes at zero stops charging once it is emptied, so
    the period's last transfer out ends it. A period-end row falls on `anchor`; part k of K of a
    spread falls in the month of the months from the spread's start to `anchor` that its share of
    the K parts reaches (the last in `anchor`'s month, at `anchor`). With `anchor` at the
    period's end this is the plain spread, one part a month."""
    if "part" not in raw:
        return anchor
    months = _month_ends(date.fromisoformat(str(raw["spread_from"])), anchor)
    parts, part = int(raw["parts"]), int(raw["part"])
    return months[-((-(part + 1) * len(months)) // parts) - 1]


def _spread(row: ParsedTransaction, start: date, end: date) -> list[ParsedTransaction]:
    days = _month_ends(start, end)
    share = (row.amount_ccy / len(days)).quantize(CENT, ROUND_HALF_EVEN)
    amounts = [share] * (len(days) - 1) + [row.amount_ccy - share * (len(days) - 1)]
    out: list[ParsedTransaction] = []
    for n, (day, amount) in enumerate(zip(days, amounts, strict=True)):
        part = _row(
            row.file_row_index * 100 + n,
            day,
            row.raw_action,
            amount,
            {
                **row.raw,
                "months": str(len(days)),
                "part": str(n),
                "parts": str(len(days)),
                "spread_from": start.isoformat(),
                "self": "1",
            },
        )
        part.type = row.type
        out.append(part)
    return out


def lowest_balance(opening: Decimal, events: list[tuple[date, Decimal]], gains: Decimal) -> Decimal:
    """The lowest the balance gets over `events` (a day's inflows first). A period's gains are
    dated at its end but credited through it, so they count as available from the start."""
    held = opening + gains
    low = held
    for _, amount in sorted(events, key=lambda e: (e[0], -e[1])):
        held += amount
        low = min(low, held)
    return low


PAYABLE = Decimal(-1)  # a shekel of rounding


def _estimate_date(
    row: ParsedTransaction,
    opened_empty: bool,
    deposits: list[date],
    funds: tuple[Decimal, Callable[[date], list[tuple[date, Decimal]]], Decimal] | None = None,
) -> None:
    """A date for a row the report gives only a period for (decided with the user,
    2026-11-08): money into a fund that opened empty came with its first deposit; anything else
    falls in the period's middle, but an outflow never before the fund can pay it (its opening
    and the period's movements by each day, with the gains available, never leave the balance
    below zero afterwards) and never past the period's end. `funds` is the opening, the period's
    dated movements and its gains. Labelled, never silent."""
    assert row.date_range is not None
    start, end = row.date_range
    if opened_empty and row.amount_ccy > 0:
        row.value_date, basis = (deposits[0] if deposits else start), "first deposit"
    else:
        # Money can't leave a fund that opened empty before its first deposit.
        begin = deposits[0] if opened_empty and deposits else start
        row.value_date, basis = begin + timedelta(days=(end - begin).days // 2), "mid-period"
        if funds is not None and row.amount_ccy < 0:
            opening, events_at, gains = funds
            later = sorted({d for d, _ in events_at(end) if row.value_date < d <= end})
            for when in [row.value_date, *later]:
                low = lowest_balance(opening, [*events_at(when), (when, row.amount_ccy)], gains)
                if low >= PAYABLE:
                    row.value_date = when
                    break
            else:
                row.value_date = end  # nothing before the end pays it: as late as it can be
    row.raw["date_basis"] = basis
    row.raw["estimated_date"] = row.value_date.isoformat()
    row.raw["date_within"] = f"{start.isoformat()}/{end.isoformat()}"


class PensionReport:
    """What a pension fund's reports share (Phoenix's, Clal's): the rows' dating and signs, and
    the balance checks. A subclass names its institution, and may name fee refunds."""

    institution: ClassVar[Institution]
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    # Labels of rows that are a refund of a fee: a positive FEE_MGMT amount (a negative fee),
    # dated at the period's end instead of spread over its months.
    refunds: ClassVar[frozenset[str]] = frozenset()

    def finalize(self, result: ParseResult) -> None:
        """Place the period totals in time by type, and check each type's sign."""
        assert result.period_from and result.period_to and result.statement  # set by parse
        period_end = result.period_to
        deposits = sorted(t.value_date for t in result.transactions if t.date_range is None)
        start = result.period_from
        if result.statement.opening == 0 and deposits:
            start = deposits[0]  # the fund was empty until its first deposit
        out: list[ParsedTransaction] = []
        pending: list[ParsedTransaction] = []
        for row in result.transactions:
            sign = SIGNS.get(row.type)
            refund = row.raw_action in self.refunds and row.type is TransactionType.FEE_MGMT
            if sign is not None and not refund and row.amount_ccy * sign < 0:
                raise ParseError(f"{row.raw_action}: unexpected sign for {row.type.value}")
            if row.date_range is None or row.type is TransactionType.UNKNOWN:
                out.append(row)
            elif refund:
                row.date_range = None  # a refund lands once, at the period's end
                row.raw["self"] = "1"
                out.append(row)
            elif row.type in SPREAD:
                out.extend(_spread(row, start, period_end))
            elif row.type in AT_PERIOD_END:
                row.date_range = None
                row.raw["self"] = "1"
                out.append(row)
            else:
                pending.append(row)
        # A period that closes at zero ends at its last transfer out: the rows tik dates itself
        # fall on or before it (see `folded_day`). Otherwise they follow the period's end.
        closes_empty = abs(result.statement.closing) <= 1 and any(r.amount_ccy < 0 for r in pending)
        own = [t for t in out if t.raw.get("self")]
        fixed = [t for t in out if not t.raw.get("self")]
        gains = sum(
            (
                t.amount_ccy
                for t in own
                if t.type is TransactionType.FUND_RETURN and t.amount_ccy > 0
            ),
            ZERO,
        )
        dated: list[ParsedTransaction] = []  # estimated rows placed so far

        def events_at(anchor: date) -> list[tuple[date, Decimal]]:
            end = anchor if closes_empty else period_end
            return [(t.value_date, t.amount_ccy) for t in [*fixed, *dated]] + [
                (folded_day(t.raw, end), t.amount_ccy)
                for t in own
                if not (t.type is TransactionType.FUND_RETURN and t.amount_ccy > 0)
            ]

        # Estimated rows last, inflows first, each seeing the rows dated before it.
        for row in sorted(pending, key=lambda t: -t.amount_ccy):
            funds = (result.statement.opening, events_at, gains)
            _estimate_date(row, result.statement.opening == 0, deposits, funds)
            dated.append(row)
            out.append(row)
        anchor = period_end
        if closes_empty:
            anchor = max(t.value_date for t in dated if t.amount_ccy < 0)
        for t in own:
            t.value_date = folded_day(t.raw, anchor)
            t.raw["parsed_date"] = t.value_date.isoformat()
        result.transactions = sorted(out, key=lambda t: (t.value_date, t.file_row_index))

    @staticmethod
    def _check(result: ParseResult) -> None:
        assert result.statement is not None
        moved = sum((t.amount_ccy for t in result.transactions), ZERO)
        if result.statement.opening + moved != result.statement.closing:
            raise ParseError(
                "the opening balance plus the movements doesn't make the closing balance",
                gap=Gap(result.statement.opening + moved - result.statement.closing, "ILS"),
            )

    @staticmethod
    def _absorb_rounding(result: ParseResult, figures: int, limit: Decimal | None = None) -> None:
        """Each figure is rounded to the shekel, so the balances may miss by up to half a
        shekel per figure (or by `limit`, when the report states one): book that into the
        gains row, as rounding."""
        assert result.statement is not None
        moved = sum((t.amount_ccy for t in result.transactions), ZERO)
        gap = result.statement.closing - result.statement.opening - moved
        if not gap:
            return
        if abs(gap) > (Decimal("0.5") * figures if limit is None else limit):
            raise ParseError(
                "the movements don't add up to the change in balance", gap=Gap(-gap, "ILS")
            )
        gains = next((t for t in result.transactions if t.raw_action in GAINS), None)
        if gains is None:
            raise ParseError("a rounding difference, and no gains row to book it into")
        gains.amount_ccy += gap
        gains.amount_ils = gains.amount_ccy
        gains.raw["rounding"] = format(gap, "f")
        result.warnings.append(
            Note("rounding_booked", f"₪{gap} of rounding booked into the gains", amount=gap)
        )


class _PhoenixPension(PensionReport):
    institution: ClassVar[Institution] = Institution.PHOENIX


class PhoenixYearly(_PhoenixPension):
    """The yearly report: movements and balances exact to the agora."""

    version: ClassVar[str] = "phoenix-yearly-1"

    def detect(self, file: ReportFile) -> float:
        lines = file.pdf_lines[:40]
        if any(CLAL_PREFIX in line for line in lines):
            return 0.0  # a Clal report in logical order isn't Phoenix's
        return 0.95 if any(YEARLY_TITLE in line for line in lines) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        lines = file.pdf_lines
        period = self._period(lines)
        result = ParseResult(
            institution=self.institution,
            report_kind=self.report_kind,
            parser_version=self.version,
            period_from=period[0],
            period_to=period[1],
            account_name=_fund(lines, FUND_LABEL),
            track_name=track_name(lines),
        )
        balances: list[list[Decimal]] = []
        restated_ok = False  # the middle balance row is the checked, updated opening
        adjustments: list[list[Decimal]] = []
        deposits_parts: list[Decimal] | None = None
        for index, line in _section(lines, MOVEMENTS_START, MOVEMENTS_END):
            with located(partial(file.pdf_location, "lines", index)):
                match = re.match(r"^(?:" + _DMY + r" -)?(.*?)(-?\d[\d,.\-]*)$", line)
                if match is None:
                    continue
                label, numbers = _label(match.group(4)), match.group(5)
                amounts = _amounts(numbers)
                if len(amounts) != 4 or sum(amounts[:3]) != amounts[3]:
                    raise ParseError(
                        f"{label}: expected three parts and their total",
                        gap=Gap(sum(amounts[:3]) - amounts[3], "ILS")
                        if len(amounts) == 4
                        else None,
                    )
                total = amounts[3]
                if label.startswith(BALANCE_ROW):
                    updated = UPDATED in label
                    if updated and (not adjustments or len(balances) != 1):
                        raise ParseError("an updated opening balance without an adjustment row")
                    balances.append(amounts)
                    if updated:
                        restated_ok = True
                        restated = [a + b for a, b in zip(balances[0], adjustments[0], strict=True)]
                        if restated != amounts:
                            raise ParseError(
                                "the adjustment doesn't lead to the updated opening balance",
                                gap=Gap(restated[3] - amounts[3], "ILS"),
                            )
                elif any(mark in label for mark in ADJUSTMENT_MARKS):
                    # The fund restated the previous year's closing: one adjustment row between
                    # the opening and its updated balance (a second one isn't seen yet).
                    if label != RESTATED or len(balances) != 1 or adjustments or deposits_parts:
                        raise ParseError(f"{label}: an adjustment row where none is expected")
                    adjustments.append(amounts)
                elif label == YEARLY_DEPOSITS:
                    deposits_parts = amounts
                elif total:
                    result.transactions.append(_total(index, period, label, total))
        if adjustments and not restated_ok:
            raise ParseError("an adjustment row without an updated opening balance")
        if len(balances) != (3 if restated_ok else 2):
            raise ParseError("expected an opening and a closing balance")
        # With a restated year the statement opens at the updated balance: staging books the
        # difference from the previous report's closing (`_restate`), so the adjustment is
        # checked here and never a row. The opening as printed is kept for a year whose previous
        # report is missing (reconcile/unreported.py).
        result.statement = Statement(
            balances[-2][3],
            balances[-1][3],
            printed_opening=balances[0][3] if restated_ok else None,
        )
        deposits = self._deposits(file, period, deposits_parts or [ZERO] * 4)
        listed = sum((d.amount_ccy for d in deposits), ZERO)
        deposits_total = (deposits_parts or [ZERO] * 4)[3]
        if listed != deposits_total:
            raise ParseError(
                "the deposits table doesn't add up to the deposits total",
                gap=Gap(listed - deposits_total, "ILS"),
            )
        result.transactions = deposits + result.transactions
        self._check(result)
        return result

    @staticmethod
    def _period(lines: list[str]) -> tuple[date, date]:
        for line in lines[:40]:
            match = re.search(_DMY + r" - " + _DMY + rf" {PERIOD_SUFFIX}", line)
            if match:
                end, start = _date(*match.groups()[:3]), _date(*match.groups()[3:])
                if start > end or start.year != end.year:
                    raise ParseError("the report's period isn't one year")
                return start, end
        raise ParseError("the report's period was not found")

    @staticmethod
    def _deposits(
        file: ReportFile, period: tuple[date, date], parts: list[Decimal]
    ) -> list[ParsedTransaction]:
        """The deposits table, in one of two layouts (a row fitting neither fails):

        - deposit day, salary month, then salary, the member's part, the employer's part, the
          severance part and their total. A row may start with the employer's name (even over
          several lines: the lines of words only, before the row), which is dropped, never kept.
        - deposit day, then the total and the member's part, with no salary month. The
          movements row's parts are checked against the table's columns (the table has no
          employer or severance column, so those parts must sum to what the total adds beyond
          the member's)."""
        out: list[ParsedTransaction] = []
        short: list[tuple[Decimal, Decimal]] = []
        for index, line in _section(file.pdf_lines, YEARLY_DEPOSITS_START, TOTAL_ROW):
            with located(partial(file.pdf_location, "lines", index)):
                match = re.match(r"^(.*?)(\d\d)/(\d\d)/(\d{4})(.*)$", line)
                if match is None:
                    continue
                if not re.search(r"\d", match.group(5)):
                    continue  # a date and no figures: a page header, not a row
                day = _date(*match.groups()[1:4])
                salary = re.match(r"^(\d\d)/(\d{4})(.*)$", match.group(5))
                if salary is None:
                    # No salary month: the total and the member's part.
                    if match.group(1):
                        raise ParseError(f"deposit row {index}: a layout not seen yet")
                    figures = _row_amounts(index, match.group(5))
                    if len(figures) != 2 or figures[1] > figures[0]:
                        raise ParseError(f"deposit row {index}: expected a total and a part")
                    short.append((figures[0], figures[1]))
                    if not period[0] <= day <= period[1]:
                        raise ParseError(f"deposit row {index}: dated outside the report's year")
                    raw: dict[str, JSONValue] = {"member": format(figures[1], "f")}
                    out.append(_row(index, day, YEARLY_DEPOSITS, figures[0], raw))
                    continue
                amounts = _row_amounts(index, salary.group(3))
                if len(amounts) != 5 or sum(amounts[1:4]) != amounts[4]:
                    raise ParseError(
                        f"deposit row {index}: expected salary, three parts and a total",
                        gap=Gap(sum(amounts[1:4]) - amounts[4], "ILS")
                        if len(amounts) == 5
                        else None,
                    )
                if not period[0] <= day <= period[1]:
                    raise ParseError(f"deposit row {index}: dated outside the report's year")
                raw = {
                    "salary_month": f"{salary.group(1)}/{salary.group(2)}",
                    "member": format(amounts[1], "f"),
                    "employer": format(amounts[2], "f"),
                    "severance": format(amounts[3], "f"),
                }
                out.append(_row(index, day, YEARLY_DEPOSITS, amounts[4], raw))
        if short and (
            sum(m for _, m in short) != parts[0]
            or sum(t for t, _ in short) - parts[0] != parts[1] + parts[2]
        ):
            raise ParseError("the deposits table's columns don't match the movements' parts")
        return out


class PhoenixCurrent(_PhoenixPension):
    """The current-balance page printed from the website: this year to its update date, in
    whole shekels."""

    version: ClassVar[str] = "phoenix-current-1"

    def detect(self, file: ReportFile) -> float:
        lines = file.pdf_lines
        found = any(CURRENT_TITLE in line for line in lines) and any(
            line.startswith(FUND_PREFIX) for line in lines
        )
        return 0.9 if found else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        lines = file.pdf_lines
        movements = _section(lines, CURRENT_TITLE, CURRENT_BOX)
        current, as_of = self._current(lines)
        period = (date(as_of.year, 1, 1), as_of)
        result = ParseResult(
            institution=self.institution,
            report_kind=self.report_kind,
            parser_version=self.version,
            period_from=period[0],
            period_to=period[1],
            account_name=_fund(lines, None),
        )
        opening: Decimal | None = None
        deposits_total: Decimal | None = None
        figures = 2  # the opening and closing balances
        for index, line in movements:
            with located(partial(file.pdf_location, "lines", index)):
                match = re.match(r"^(.*?)(-?)₪([\d,]+)$", line)
                if match is None:
                    continue
                label = _label(match.group(1))
                amount = _amount(match.group(3)) * (-1 if match.group(2) else 1)
                if label == OPENING:
                    opening = amount
                elif label == CURRENT_DEPOSITS:
                    deposits_total = amount
                elif CURRENT_BALANCE in label:
                    continue  # the current balance, when printed with its date line
                elif amount:
                    figures += 1
                    result.transactions.append(_total(index, period, label, amount))
        if opening is None:
            raise ParseError("the balance at the start of the year was not found")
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
    def _current(lines: list[str]) -> tuple[Decimal, date]:
        """The current balance and its date, from the "יתרה נוכחית" box."""
        after = _section(lines, CURRENT_BOX, CURRENT_BOX_END)
        for _, line in after:
            match = re.match(rf"^(\d\d)\.(\d\d)\.(\d\d)-{CURRENT_BALANCE}₪([\d,]+)$", line)
            if match:
                day, month, year = match.groups()[:3]
                return _amount(match.group(4)), _date(day, month, "20" + year)
        raise ParseError("the current balance was not found")

    @staticmethod
    def _deposits(file: ReportFile, period: tuple[date, date]) -> list[ParsedTransaction]:
        """The deposits table: a deposit's day, the employer, then salary and deposit (whole
        shekels; a row may wrap onto the next line, even across a page). Rows from last year are
        in last year's report."""
        section = _section(file.pdf_lines, CURRENT_DEPOSITS_START, TOTAL_ROW)
        text = "\n".join(line for _, line in section)
        starts = [0]  # where each section line begins in `text`
        for _, line in section:
            starts.append(starts[-1] + len(line) + 1)
        out: list[ParsedTransaction] = []
        day: date | None = None
        for token in re.finditer(r"(\d\d)\.(\d\d)\.(\d{4})|₪([\d,]+)₪([\d,]+)", text):
            line_no = section[bisect_right(starts, token.start()) - 1][0]
            with located(partial(file.pdf_location, "lines", line_no)):
                if token.group(1):
                    day = _date(*token.groups()[:3])
                elif day is not None:
                    if period[0] <= day <= period[1]:
                        raw: dict[str, JSONValue] = {"salary": token.group(4).replace(",", "")}
                        out.append(
                            _row(len(out), day, CURRENT_DEPOSITS, _amount(token.group(5)), raw)
                        )
                    day = None
        return out


class PhoenixQuarterly(_PhoenixPension):
    """The quarterly report (`דוח רבעוני`): the year to the quarter's end, in whole shekels, with
    the year's deposits."""

    version: ClassVar[str] = "phoenix-quarterly-1"

    def detect(self, file: ReportFile) -> float:
        title = self._title(file.pdf_lines[:40])
        return 0.9 if title is not None else 0.0

    @staticmethod
    def _title(lines: list[str]) -> str | None:
        return next(
            (line for line in lines if QUARTERLY_TITLE in line and QUARTERLY_FUND in line), None
        )

    def parse(self, file: ReportFile) -> ParseResult:
        lines = file.pdf_lines
        title = self._title(lines[:40])
        fund = re.search("פנסיה (" + "|".join(FUND_KINDS) + ")", title or "")
        if fund is None:
            raise ParseError("fund name not found")
        begin = next((i for i, line in enumerate(lines) if line.startswith(OPENING)), None)
        if begin is None:
            raise ParseError("the balance at the start of the year was not found")
        opening = _amount(lines[begin][len(OPENING) :])
        rows: list[tuple[int, str, Decimal]] = []
        closing: tuple[date, Decimal] | None = None
        label = ""
        for index in range(begin + 1, len(lines)):
            with located(partial(file.pdf_location, "lines", index)):
                line = lines[index]
                end = re.match(rf"^(\d\d)/(\d\d)/(\d{{4}}) ?{QUARTER_CLOSING_LABEL}([\d,]+)$", line)
                if end:
                    closing = _date(*end.groups()[:3]), _amount(end.group(4))
                    break
                # A long label wraps: its first line has no amount.
                match = re.match(r"^(.*?)(-?)([\d,]+)$", line)
                if match is None:
                    label = f"{label} {line}".strip()
                    continue
                label = _label(f"{label} {match.group(1)}")
                rows.append((index, label, _amount(match.group(3)) * (-1 if match.group(2) else 1)))
                label = ""
        if closing is None:
            raise ParseError("the balance at the quarter's end was not found")
        as_of, current = closing
        period = (date(as_of.year, 1, 1), as_of)
        result = ParseResult(
            institution=self.institution,
            report_kind=self.report_kind,
            parser_version=self.version,
            period_from=period[0],
            period_to=period[1],
            account_name=f"{FUND_PREFIX} {fund.group(1)}",
        )
        deposits_total: Decimal | None = None
        figures = 2  # the opening and closing balances
        for index, label, amount in rows:
            with located(partial(file.pdf_location, "lines", index)):
                if label == CURRENT_DEPOSITS:
                    deposits_total = amount
                elif amount:
                    figures += 1
                    result.transactions.append(_total(index, period, label, amount))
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
        """The deposits table: deposit day, salary month, salary, the member's part, the
        employer's part, the severance part and their total, in whole shekels. Its numbers run
        together in the text, so they are read as the PDF's separate cells."""
        out: list[ParsedTransaction] = []
        for cell_row, line in enumerate(file.pdf_cells):
            with located(partial(file.pdf_location, "cells", cell_row)):
                numbers = [c for c in line if re.fullmatch(r"[\d,/]+", c)]
                day = re.fullmatch(r"(\d\d)/(\d\d)/(\d{4})", numbers[0]) if numbers else None
                if day is None or len(numbers) < 2 or not re.fullmatch(r"\d\d/\d{4}", numbers[1]):
                    continue
                if len(numbers) != 7:
                    raise ParseError(
                        f"deposit row {len(out)}: expected salary, three parts, a total"
                    )
                salary, *parts, total = (_amount(n) for n in numbers[2:])
                if sum(parts) != total:
                    raise ParseError(
                        f"deposit row {len(out)}: the parts don't add up to the total",
                        gap=Gap(sum(parts) - total, "ILS"),
                    )
                when = _date(day.group(1), day.group(2), day.group(3))
                if not period[0] <= when <= period[1]:
                    raise ParseError(f"deposit row {len(out)}: dated outside the report's period")
                raw: dict[str, JSONValue] = {
                    "salary_month": numbers[1],
                    "salary": format(salary, "f"),
                    "member": format(parts[0], "f"),
                    "employer": format(parts[1], "f"),
                    "severance": format(parts[2], "f"),
                }
                out.append(_row(len(out), when, CURRENT_DEPOSITS, total, raw))
        return out


LABELS: tuple[str, ...] = (
    YEARLY_TITLE,
    CURRENT_TITLE,
    FUND_PREFIX,
    YEARLY_DEPOSITS,
    CURRENT_DEPOSITS,
    QUARTERLY_TITLE,
    QUARTERLY_FUND,
    OPENING,
    RESTATED,
    *GAINS,
    FUND_LABEL,
    MOVEMENTS_START,
    MOVEMENTS_END,
    BALANCE_ROW,
    YEARLY_DEPOSITS_START,
    TOTAL_ROW,
    PERIOD_SUFFIX,
    CURRENT_BOX,
    CURRENT_BOX_END,
    CURRENT_BALANCE,
    CURRENT_DEPOSITS_START,
    QUARTER_CLOSING_LABEL,
    *FUND_KINDS,
    *ADJUSTMENT_MARKS,
    CLAL_PREFIX,
)
"""Every label the Phoenix and Clal parsers look for by its text (Clal's own come on top)."""

VOCABULARY: frozenset[str] = vocabulary(LABELS)
