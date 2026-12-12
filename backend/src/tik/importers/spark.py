"""Spark (investment provident fund / study fund): transactions and holdings, sheet "Sheet 1".

No account number or period in either file: the import flow assigns them. cash_model = inside.
"""

from __future__ import annotations

from decimal import Decimal
from typing import ClassVar

from tik.db.enums import Institution, PriceUnit, ReportKind
from tik.diagnostics import GridLocation, vocabulary
from tik.importers.base import (
    ZERO,
    Gap,
    ParsedHolding,
    ParsedTransaction,
    ParseError,
    ParseResult,
    ReportFile,
    SecurityRef,
    Table,
    dmy_date,
    find_table,
    located,
    number,
    raw_row,
    require_number,
    roughly_equal,
    security_number,
    text,
)
from tik.importers.workbook import Sheet
from tik.notes import Note

SHEET = "Sheet 1"
CASH = "900"
CASH_SWEEP = "9999905"  # "פח\"ק בבנק": interest on cash is paid on it; cash, not a holding

TX_COLUMNS = [
    "תאריך",
    "סוג פעולה",
    "שם נייר",
    "מס' נייר / סימבול",
    "כמות",
    "שער ביצוע",
    "מטבע",
    "עמלת פעולה",
    "עמלות נלוות",
    'תמורה במט"ח',
    "תמורה בשקלים",
    "יתרה שקלית",
    "אומדן מס רווחי הון",
]
HOLDINGS_COLUMNS = [
    "שם נייר",
    "מספר נייר",
    "סימבול",
    "סוג נייר",
    "מטבע",
    "כמות נוכחית",
    "שער",
    "שווי נוכחי",
    "עלות",
    "אחוז אחזקה",
    "עלות FIFO בוקר",
]

CURRENCY_LABELS = ("₪", "שקל חדש")  # the currency column: the sign, or a name starting so

VOCABULARY: frozenset[str] = vocabulary([SHEET, *TX_COLUMNS, *HOLDINGS_COLUMNS, *CURRENCY_LABELS])


def _currency(label: str | None) -> str:
    if label is not None and (label == CURRENCY_LABELS[0] or label.startswith(CURRENCY_LABELS[1])):
        return "ILS"
    raise ParseError(f"unknown currency {label!r}")


def _table(file: ReportFile, columns: list[str]) -> Table | None:
    sheet: Sheet | None = next((s for s in file.sheets if s.name == SHEET), None)
    if sheet is None:
        return None
    try:
        table = find_table(sheet, columns)
    except ParseError:
        return None
    return table if table.header_row == 0 else None


class SparkTransactions:
    institution: ClassVar[Institution] = Institution.SPARK
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = "spark-tx-1"

    def detect(self, file: ReportFile) -> float:
        return 1.0 if _table(file, ["יתרה שקלית", "אומדן מס רווחי הון"]) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        table = _table(file, TX_COLUMNS)
        if table is None:
            raise ParseError("Spark transactions header not found in the first row")
        result = ParseResult(self.institution, self.report_kind, self.version)
        rows: list[ParsedTransaction] = []
        for index, row in table.rows:
            with located(GridLocation(index, SHEET)):
                action = text(table.get(row, "סוג פעולה"))
                value_date = dmy_date(table.get(row, "תאריך"))
                if action is None or value_date is None:
                    raise ParseError(f"row {index}: missing action or date")
                currency = _currency(text(table.get(row, "מטבע")))
                key = security_number(table.get(row, "מס' נייר / סימבול"))
                security = (
                    SecurityRef(
                        key=key,
                        currency=currency,
                        currency_stated=True,
                        price_unit=PriceUnit.AGOROT,
                        name=text(table.get(row, "שם נייר")),
                    )
                    if key not in (None, CASH, CASH_SWEEP)
                    else None
                )
                amount = require_number(table.get(row, "תמורה בשקלים"), "תמורה בשקלים")
                commission = abs(number(table.get(row, "עמלת פעולה")) or ZERO) + abs(
                    number(table.get(row, "עמלות נלוות")) or ZERO
                )
                quantity = number(table.get(row, "כמות")) if security else None
                price = number(table.get(row, "שער ביצוע")) if security else None
                if security and quantity and price is not None:
                    implied = -(quantity * price / 100 + commission)
                    if not roughly_equal(implied, amount):
                        raise ParseError(
                            f"row {index}: quantity * price / 100 + commission != amount (agorot)",
                            gap=Gap(implied - amount, currency),
                        )
                rows.append(
                    ParsedTransaction(
                        file_row_index=index,
                        value_date=value_date,
                        raw_action=action,
                        # For cash rows the "security name" column holds the description.
                        raw_description=text(table.get(row, "שם נייר")),
                        security=security,
                        quantity=quantity,
                        price=price,
                        price_unit=PriceUnit.AGOROT if security else None,
                        currency=currency,
                        amount_ccy=amount,
                        amount_ils=amount,
                        commission=commission,
                        raw=raw_row(table.header, row),
                    )
                )
        # The file is newest first; keep file_row_index and store chronologically.
        dates = [r.value_date for r in rows]
        if dates != sorted(dates, reverse=True):
            raise ParseError("rows are not in newest-first order")
        result.transactions = rows[::-1]
        return result

    def finalize(self, result: ParseResult) -> None:
        return None


class SparkHoldings:
    institution: ClassVar[Institution] = Institution.SPARK
    report_kind: ClassVar[ReportKind] = ReportKind.HOLDINGS
    version: ClassVar[str] = "spark-holdings-1"

    def detect(self, file: ReportFile) -> float:
        return 1.0 if _table(file, ["עלות FIFO בוקר"]) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        table = _table(file, HOLDINGS_COLUMNS)
        if table is None:
            raise ParseError("Spark holdings header not found in the first row")
        result = ParseResult(self.institution, self.report_kind, self.version)
        total_share = Decimal(0)
        for index, row in table.rows:
            with located(GridLocation(index, SHEET)):
                key = security_number(table.get(row, "מספר נייר"))
                if key is None:
                    raise ParseError(f"row {index}: no security number")
                if key == CASH_SWEEP:  # cash in transactions; no holdings layout known with it
                    raise ParseError(f"row {index}: the cash sweep in a holdings report")
                currency = _currency(text(table.get(row, "מטבע")))
                quantity = require_number(table.get(row, "כמות נוכחית"), "כמות נוכחית")
                price = number(table.get(row, "שער"))
                value = number(table.get(row, "שווי נוכחי"))
                if (
                    price is not None
                    and value is not None
                    and not roughly_equal(quantity * price / 100, value)
                ):
                    raise ParseError(
                        f"row {index}: quantity * price / 100 != value (agorot)",
                        gap=Gap(quantity * price / 100 - value, currency),
                    )
                total_share += number(table.get(row, "אחוז אחזקה")) or ZERO
                result.holdings.append(
                    ParsedHolding(
                        file_row_index=index,
                        security=SecurityRef(
                            key=key,
                            currency=currency,
                            currency_stated=True,
                            price_unit=PriceUnit.AGOROT,
                            name=text(table.get(row, "שם נייר")),  # may be bidi-reversed
                            symbol=text(table.get(row, "סימבול")),
                        ),
                        quantity=quantity,
                        price=price,
                        value_ils=value,
                        value_ccy=value,
                        cost_basis_ils=number(table.get(row, "עלות")),
                        raw=raw_row(table.header, row),
                    )
                )
        if total_share >= 100:
            result.warnings.append(
                Note("shares_over_100", "holding shares add up to 100% or more: is cash missing?")
            )
        return result

    def finalize(self, result: ParseResult) -> None:
        return None
