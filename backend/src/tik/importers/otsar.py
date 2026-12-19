"""Otsar Ha-Hayal: transactions (.xls "תנועות בני"ע-אקסל מורחב"), holdings (.xlsx "תיק ני"ע") and
the older monthly holdings statement (.xls "תיק לתאריך DD/MM/YYYY").

cash_model = outside: `תמורה` is the net amount paid from / to the linked checking account.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import ClassVar

from tik.db.enums import Institution, PriceUnit, ReportKind, SecurityKind, TransactionType
from tik.diagnostics import GridLocation, vocabulary
from tik.importers.base import (
    ZERO,
    Gap,
    ParsedCash,
    ParsedHolding,
    ParsedTransaction,
    ParseError,
    ParseResult,
    ReportFile,
    SecurityRef,
    Table,
    all_text,
    dmy_date,
    excel_date,
    find_table,
    find_value,
    located,
    number,
    raw_row,
    require_number,
    roughly_equal,
    security_number,
    text,
)
from tik.importers.workbook import Row, Sheet
from tik.notes import Note
from tik.text import decode_entities, normalize_text

TX_SHEET = "Activities"
TX_TITLE = 'תנועות בני"ע-אקסל מורחב'
HOLDINGS_SHEET = "Portfolio"
HOLDINGS_TITLE = 'תיק ני"ע'

CURRENCIES = {'ש"ח': "ILS", "USD": "USD"}  # extend as new currencies appear; others fail loudly

# A pending off-exchange order and its expiry cancel out (the real trade is its own row); an
# exchange of securities is cancelled by a later row. Both pairs are dropped by the parser.
PENDING_EXPIRY = {
    normalize_text("קנ. מחוץ לבורסה-המ"): normalize_text("פקיעה קנ. מחוץ לבו"),
    normalize_text("מכ. מחוץ לבורסה-המ"): normalize_text("פקיעה מכ. מחוץ לבו"),
}
EXCHANGE_ACTIONS = frozenset(
    normalize_text(a) for a in ("אחוד/פצול הון נותן", "אחוד/פצול הון מקבל")
)
EXCHANGE_CANCEL = normalize_text("בטול אחוד/פצול הו")

# The labels of the header block (the words in front of each `: value`).
BRANCH_LABEL, ACCOUNT_LABEL, FROM_LABEL = "סניף", "חשבון", "מתאריך"
TO_LABEL, EXPORT_LABEL = "עד תאריך", "תאריך ייצוא"
_BRANCH = re.compile(rf"{BRANCH_LABEL}\s*:\s*(\d+)")
_ACCOUNT = re.compile(rf"{ACCOUNT_LABEL}\s*:\s*(\d+)")
_PERIOD = re.compile(rf"{FROM_LABEL}\s*:\s*(\S+)\s*{TO_LABEL}\s*:\s*(\S+)")
_EXPORT_DATE = re.compile(rf"{EXPORT_LABEL}\s*:\s*(\S+)")
CHECKING_LABEL = 'יתרה למסחר בש"ח:'
TOTAL_LABEL = ':סה"כ'

TX_COLUMNS = [
    "שם נייר",
    "הערה",
    "מספר נייר",
    "סימבול",
    "תאריך ערך",
    "תיאור פעולה",
    "כמות",
    "שער",
    "סוג מטבע",
    "תמורה ברוטו",
    "תמורה",
    "מס בארץ",
    'מס בחו"ל',
    "עמלה",
    'עמלת דנ"פ',
    "סיבת אי-ביצוע",
    "תאריך רישום",
    "תאריך תמורה",
]
HOLDINGS_COLUMNS = [
    "נייר",
    "מספר נייר",
    "סימבול",
    "ISIN",
    "כמות",
    "שער אחרון",
    "מטבע",
    "שער עלות מותאם",
    "שווי אחזקה בשח",
    "שווי אחזקה במטבע",
]
STATEMENT_TITLE_PREFIX = "תיק לתאריך"
_STATEMENT_TITLE = re.compile(rf"^{STATEMENT_TITLE_PREFIX}\s+(\d{{1,2}}/\d{{1,2}}/\d{{4}})$")
STATEMENT_COLUMNS = [
    "שם נייר",
    "מספר נייר",
    "סימבול",
    "כמות",
    "שער",
    "מטבע",
    "שער עלות מותאם",
    "שער עלות נומינלי",
    "שינוי משער עלות מותאם בשח",
    "שינוי משער עלות מותאם באחוז",
    "שינוי משער עלות נומינלי בשח",
    "שינוי משער עלות נומינלי באחוז",
    "שווי אחזקה בשח",
    "שווי אחזקה במטבע",
    "הכנסה לקבל בשח",
    "הכנסה לקבל במטבע",
    "מטבע הכנסה לקבל",
    "אחוז מהתיק",
]
STATEMENT_SUMMARY_LABEL = 'שווי תיק בש"ח:'
STATEMENT_SUBTOTAL_PREFIX = 'סה"כ'
NOT_CALCULATED = "לא חושב"  # a cost cell the bank did not calculate: unknown, not an error
STATEMENT_CURRENCIES = {'ש"ח': "ILS", "USD": "USD"}
# The holdings export's group headers: Israeli and foreign securities, each split into bonds,
# mutual funds and index trackers (an account shows only the groups it holds). Compared after
# normalize_text, so `אג״ח` (gershayim) and `אג"ח` match. Rows under a bond header are bonds.
BOND_GROUP = normalize_text('אג"ח')
GROUP_HEADERS = frozenset(
    normalize_text(g) for g in ("ניע ישראלים", "ניע זרים", BOND_GROUP, "קרנות נאמנות", "מחקי מדד")
)
HOLDING_CURRENCIES = {"₪": "ILS", "ILS": "ILS", 'ש"ח': "ILS", "USD": "USD", "$": "USD"}

VOCABULARY: frozenset[str] = vocabulary(
    [
        TX_SHEET,
        TX_TITLE,
        HOLDINGS_SHEET,
        HOLDINGS_TITLE,
        *TX_COLUMNS,
        *HOLDINGS_COLUMNS,
        *GROUP_HEADERS,
        "אג״ח",  # the form the export writes, normalized to BOND_GROUP
        STATEMENT_TITLE_PREFIX,
        *STATEMENT_COLUMNS,
        STATEMENT_SUMMARY_LABEL,
        STATEMENT_SUBTOTAL_PREFIX,
        NOT_CALCULATED,
        *STATEMENT_CURRENCIES,
        *CURRENCIES,
        *PENDING_EXPIRY,
        *PENDING_EXPIRY.values(),
        *EXCHANGE_ACTIONS,
        EXCHANGE_CANCEL,
        *HOLDING_CURRENCIES,
        BRANCH_LABEL,
        ACCOUNT_LABEL,
        FROM_LABEL,
        TO_LABEL,
        EXPORT_LABEL,
        CHECKING_LABEL,
        TOTAL_LABEL,
    ]
)


def _sheet(file: ReportFile, name: str) -> Sheet | None:
    return next((s for s in file.sheets if s.name == name), None)


def _account_no(sheet: Sheet) -> str:
    branch, account = find_value(sheet, _BRANCH), find_value(sheet, _ACCOUNT)
    if branch is None or account is None:
        raise ParseError("branch / account number not found")
    return f"{branch.group(1)}-{account.group(1)}"


def _unit(currency: str) -> PriceUnit:
    return PriceUnit.AGOROT if currency == "ILS" else PriceUnit.MAJOR


def _security_key(t: ParsedTransaction) -> str | None:
    return t.security.key if t.security else None


def _has_costs(t: ParsedTransaction) -> bool:
    return bool(t.amount_ccy or t.commission or t.custody_fee or t.tax_il or t.tax_foreign)


def _fail(t: ParsedTransaction, message: str) -> ParseError:
    error = ParseError(f"row {t.file_row_index}: {message}")
    error.location = GridLocation(t.file_row_index, TX_SHEET)
    return error


def _quoted_per_100(per_unit: Decimal, stated: Decimal) -> bool | None:
    """Whether a foreign price is per 100 units (bonds) rather than per unit: `per_unit` is
    quantity * price, and the reading that reproduces the stated value wins, the closer one when
    both do. None when neither does."""
    fits = [
        (abs(v - stated), per_100)
        for v, per_100 in ((per_unit, False), (per_unit / 100, True))
        if roughly_equal(v, stated)
    ]
    return min(fits)[1] if fits else None


def _foreign_price(
    index: int, quantity: Decimal, price: Decimal, value_ccy: Decimal | None, currency: str
) -> tuple[Decimal | None, bool]:
    """A holding's foreign price per unit, and whether the report quoted it per 100 units, decided
    by the row's value in its currency. Fails when neither reading fits or there is no value. A
    row with no units can't say which it is, so its price is left out (the raw cell stays)."""
    if value_ccy is None:
        raise ParseError(f"row {index}: no value in the security's currency")
    per_unit = quantity * price
    per_100 = _quoted_per_100(per_unit, value_ccy)
    if per_100 is None:
        raise ParseError(
            f"row {index}: quantity * price (per unit or per 100) != value",
            gap=Gap(per_unit - value_ccy, currency),
        )
    if not quantity:
        return None, False
    return (price / 100 if per_100 else price), per_100


RELABEL_RATE_TOLERANCE = Decimal("0.001")  # 0.1%
SAME_VALUE_TOLERANCE = Decimal("0.01")  # a shekel row states one value in both value columns


def _relabelled_as_usd(
    quantity: Decimal,
    price: Decimal,
    value_ils: Decimal,
    value_ccy: Decimal | None,
    usd_rates: list[Decimal],
) -> bool:
    """Whether a shekel-labelled statement row that fails the shekel check is really a dollar row
    with a wrong label (old#294): it has a value in currency and units, quantity * price (per unit
    or per 100) reproduces that value, and value in shekels / value in currency matches the rate of
    every reference row (the file's other USD rows) within 0.1%, with at least one reference."""
    if not value_ccy or not quantity or not usd_rates:
        return False
    if _quoted_per_100(quantity * price, value_ccy) is None:
        return False
    rate = value_ils / value_ccy
    return all(abs(rate - ref) <= ref * RELABEL_RATE_TOLERANCE for ref in usd_rates)


def _without_cancelled(rows: list[ParsedTransaction]) -> list[ParsedTransaction]:
    """Drop the rows that cancel out, and fail loudly on any that don't pair exactly.

    A pending off-exchange order (`...-המ`) pairs with its expiry row (`פקיעה ...`): same
    security, same value date, opposite quantity and opposite amount. A cancellation of an
    exchange (`בטול אחוד/פצול הו`) pairs with the latest earlier exchange row of the same
    security number and opposite quantity; both must carry no money and no fees (a fee would be
    lost with the pair)."""
    dropped: set[int] = set()
    expiries = set(PENDING_EXPIRY.values())
    for p in rows:
        expiry_action = PENDING_EXPIRY.get(p.raw_action)
        if expiry_action is None:
            continue
        match = next(
            (
                e
                for e in rows
                if e.file_row_index not in dropped
                and e.raw_action == expiry_action
                and _security_key(e) is not None
                and _security_key(e) == _security_key(p)
                and e.value_date == p.value_date
                and e.quantity is not None
                and p.quantity is not None
                and e.quantity == -p.quantity
                and e.amount_ccy == -p.amount_ccy
            ),
            None,
        )
        if match is None:
            raise _fail(p, "a pending order with no matching expiry row")
        dropped |= {p.file_row_index, match.file_row_index}
    for e in rows:
        if e.raw_action in expiries and e.file_row_index not in dropped:
            raise _fail(e, "an expiry row with no matching pending order")

    for c in rows:
        if c.raw_action != EXCHANGE_CANCEL:
            continue
        candidates = [
            r
            for r in rows
            if r.file_row_index not in dropped
            and r.raw_action in EXCHANGE_ACTIONS
            and _security_key(r) is not None
            and _security_key(r) == _security_key(c)
            and r.quantity is not None
            and c.quantity is not None
            and r.quantity == -c.quantity
            and r.value_date <= c.value_date
        ]
        if not candidates:
            raise _fail(c, "a cancelled exchange with no earlier exchange row to cancel")
        target = max(candidates, key=lambda r: (r.value_date, r.file_row_index))
        if _has_costs(c) or _has_costs(target):
            raise _fail(c, "cancelling an exchange row that carries an amount or fees")
        dropped |= {c.file_row_index, target.file_row_index}
    return [r for r in rows if r.file_row_index not in dropped]


class OtsarTransactions:
    institution: ClassVar[Institution] = Institution.OTSAR
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = "otsar-tx-1"

    def detect(self, file: ReportFile) -> float:
        sheet = _sheet(file, TX_SHEET)
        return 1.0 if sheet is not None and TX_TITLE in all_text(sheet, 5) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        sheet = _sheet(file, TX_SHEET)
        if sheet is None:
            raise ParseError(f"sheet {TX_SHEET!r} not found")
        result = ParseResult(self.institution, self.report_kind, self.version)
        result.external_account_no = _account_no(sheet)
        if period := find_value(sheet, _PERIOD):
            result.period_from, result.period_to = (
                dmy_date(period.group(1)),
                dmy_date(period.group(2)),
            )
        if exported := find_value(sheet, _EXPORT_DATE):
            result.as_of = dmy_date(exported.group(1))

        table = find_table(sheet, TX_COLUMNS)
        parsed: list[ParsedTransaction] = []
        for index, row in table.rows:
            with located(GridLocation(index, TX_SHEET)):
                action = text(table.get(row, "תיאור פעולה"))
                if action is None:
                    raise ParseError(f"row {index}: no action")
                if text(table.get(row, "סיבת אי-ביצוע")):
                    raise ParseError(f"row {index}: marked not executed; not supported yet")
                currency_label = text(table.get(row, "סוג מטבע")) or ""
                currency = CURRENCIES.get(currency_label)
                if currency is None:
                    raise ParseError(f"row {index}: unknown currency {currency_label!r}")

                net = require_number(table.get(row, "תמורה"), "תמורה")
                gross = number(table.get(row, "תמורה ברוטו")) or ZERO
                fee = number(table.get(row, "עמלה")) or ZERO
                custody = number(table.get(row, 'עמלת דנ"פ')) or ZERO
                tax_il = number(table.get(row, "מס בארץ")) or ZERO
                tax_foreign = number(table.get(row, 'מס בחו"ל')) or ZERO
                # A pending order and its expiry cancel out (`_without_cancelled` pairs them on
                # opposite quantity and net amount, and drops both); their net can differ from
                # the gross with no cost to explain it, so they skip this check.
                cancelling = action in PENDING_EXPIRY or action in PENDING_EXPIRY.values()
                if not cancelling and net != gross + fee + tax_il + tax_foreign:
                    raise ParseError(
                        f'row {index}: תמורה != ברוטו + עמלה + מס בארץ + מס בחו"ל',
                        gap=Gap(gross + fee + tax_il + tax_foreign - net, currency),
                    )
                if action in EXCHANGE_ACTIONS and gross != 0:
                    raise ParseError(f"row {index}: an exchange row with a gross amount")
                if abs(custody) > abs(fee):
                    raise ParseError(f'row {index}: עמלת דנ"פ exceeds עמלה (should be a subset)')

                key = security_number(table.get(row, "מספר נייר"))
                security = (
                    SecurityRef(
                        key=key,
                        currency=currency,
                        currency_stated=True,
                        price_unit=_unit(currency),
                        name=text(table.get(row, "שם נייר")),
                        symbol=text(table.get(row, "סימבול")),
                    )
                    if key is not None
                    else None
                )
                value_date = excel_date(table.get(row, "תאריך ערך"))
                if value_date is None:
                    raise ParseError(f"row {index}: no value date")
                # A row with no units (a dividend, a tax row) carries no quantity.
                quantity = (number(table.get(row, "כמות")) or None) if security else None
                price = number(table.get(row, "שער")) if security else None
                # Costs are negative columns in the file; store them as positive costs.
                parsed.append(
                    ParsedTransaction(
                        file_row_index=index,
                        value_date=value_date,
                        trade_date=excel_date(table.get(row, "תאריך רישום")),
                        settle_date=excel_date(table.get(row, "תאריך תמורה")),
                        raw_action=action,
                        raw_description=text(table.get(row, "הערה")),
                        security=security,
                        quantity=quantity,
                        price=price,
                        price_unit=security.price_unit if security else None,
                        currency=currency,
                        amount_ccy=net,
                        amount_ils=net if currency == "ILS" else None,
                        commission=-(fee - custody),
                        custody_fee=-custody,
                        tax_il=-tax_il,
                        tax_foreign=-tax_foreign,
                        raw=raw_row(table.header, row),
                    )
                )
        result.transactions.extend(_without_cancelled(parsed))
        return result

    def finalize(self, result: ParseResult) -> None:
        """Check trades' price units once rows are classified: on buys and sells the gross is
        -quantity * price (in agorot for shekels). A USD price is per unit or per 100 units
        (bonds), decided per row by which one reproduces the gross, and stored per unit. Other
        rows with a security, such as dividends, don't follow that rule, so they're not
        checked. A tax row with units fails: tax moves no units, so the row means something else
        and reading it would change the position."""
        for t in result.transactions:
            if t.security is None:
                continue
            if t.type in (TransactionType.TAX, TransactionType.TAX_REFUND) and t.quantity:
                raise _fail(t, "a tax row with a quantity; not supported")
            if t.type not in (TransactionType.BUY, TransactionType.SELL):
                # A USD price may be per unit or per 100 and a row without a gross can't say
                # which: keep it out of the price points (the raw cell stays in `raw`).
                if t.currency == "USD":
                    t.price = None
                continue
            gross = number(t.raw.get("תמורה ברוטו")) or ZERO
            if not (t.quantity and t.price is not None and gross):
                continue
            with located(GridLocation(t.file_row_index, TX_SHEET)):
                if t.security.price_unit is PriceUnit.AGOROT:
                    implied = -t.quantity * t.price / 100
                    if not roughly_equal(implied, gross):
                        raise ParseError(
                            f"row {t.file_row_index}: -quantity * price != gross (price unit)",
                            gap=Gap(implied - gross, t.currency),
                        )
                    continue
                per_unit = -t.quantity * t.price
                per_100 = _quoted_per_100(per_unit, gross)
                if per_100 is None:
                    raise ParseError(
                        f"row {t.file_row_index}: -quantity * price (per unit or per 100) != gross",
                        gap=Gap(per_unit - gross, t.currency),
                    )
                if per_100:
                    t.price = t.price / 100
                    t.raw["quoted_per_100"] = "true"


class OtsarHoldings:
    institution: ClassVar[Institution] = Institution.OTSAR
    report_kind: ClassVar[ReportKind] = ReportKind.HOLDINGS
    version: ClassVar[str] = "otsar-holdings-1"

    def detect(self, file: ReportFile) -> float:
        sheet = _sheet(file, HOLDINGS_SHEET)
        return 1.0 if sheet is not None and HOLDINGS_TITLE in all_text(sheet, 5) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        sheet = _sheet(file, HOLDINGS_SHEET)
        if sheet is None:
            raise ParseError(f"sheet {HOLDINGS_SHEET!r} not found")
        result = ParseResult(self.institution, self.report_kind, self.version)
        result.external_account_no = _account_no(sheet)
        exported = find_value(sheet, _EXPORT_DATE)
        if exported is None:
            raise ParseError("export date not found")
        result.as_of = dmy_date(exported.group(1))
        result.cash.extend(self._checking_balance(sheet))

        table = find_table(sheet, HOLDINGS_COLUMNS)
        group: str | None = None  # the innermost group header the row is under
        for index, row in table.rows:
            with located(GridLocation(index, HOLDINGS_SHEET)):
                if all(text(c) is None if isinstance(c, str) else c is None for c in row):
                    continue  # a spacer row between groups
                name = text(table.get(row, "נייר"))
                key = security_number(table.get(row, "מספר נייר"))
                if key is None:
                    label = name or ""
                    if label in GROUP_HEADERS:
                        group = label
                        continue
                    if label.startswith(TOTAL_LABEL):
                        # A group ended; the next header names the next one. Every group the
                        # export has shown closes with its total, so a row after a total and
                        # before a header is under none (not a bond).
                        group = None
                        continue
                    raise ParseError(f"row {index}: unexpected row without a security number")
                currency_label = text(table.get(row, "מטבע")) or ""
                currency = HOLDING_CURRENCIES.get(currency_label)
                if currency is None:
                    raise ParseError(f"row {index}: unknown currency {currency_label!r}")
                quantity = require_number(table.get(row, "כמות"), "כמות")
                price = number(table.get(row, "שער אחרון"))
                cost_price = number(table.get(row, "שער עלות מותאם"))
                unit = _unit(currency)
                value_ils = number(table.get(row, "שווי אחזקה בשח"))
                value_ccy = number(table.get(row, "שווי אחזקה במטבע"))
                divisor = 100 if unit is PriceUnit.AGOROT else 1
                per_100 = False
                if price is not None and value_ils is not None and currency == "ILS":
                    implied = quantity * price / divisor
                    if not roughly_equal(implied, value_ils):
                        raise ParseError(
                            f"row {index}: quantity * price / {divisor} != value",
                            gap=Gap(implied - value_ils, currency),
                        )
                elif price is not None and currency != "ILS":
                    price, per_100 = _foreign_price(index, quantity, price, value_ccy, currency)
                raw = raw_row(table.header, row)
                if per_100:
                    raw["quoted_per_100"] = "true"
                result.holdings.append(
                    ParsedHolding(
                        file_row_index=index,
                        security=SecurityRef(
                            key=key,
                            currency=currency,
                            currency_stated=True,
                            price_unit=unit,
                            name=name,
                            symbol=text(table.get(row, "סימבול")),
                            isin=text(table.get(row, "ISIN")),
                            # The report says it is a bond; other kinds are left to the catalogs.
                            kind=SecurityKind.BOND if group == BOND_GROUP else None,
                        ),
                        quantity=quantity,
                        price=price,
                        value_ils=value_ils,
                        value_ccy=value_ccy,
                        cost_basis_ils=(
                            quantity * cost_price / divisor
                            if cost_price is not None and currency == "ILS"
                            else None
                        ),
                        raw=raw,
                    )
                )
        return result

    @staticmethod
    def _checking_balance(sheet: Sheet) -> list[ParsedCash]:
        """`יתרה למסחר בש"ח` is the linked checking balance: display only (cash_model=outside)."""
        for row in sheet.rows[:15]:
            for i, cell in enumerate(row):
                if isinstance(cell, str) and text(cell) == CHECKING_LABEL:
                    value = number(row[i + 1]) if i + 1 < len(row) else None
                    if value is not None:
                        return [ParsedCash("ILS", value, display_only=True)]
        return []

    def finalize(self, result: ParseResult) -> None:
        return None


class OtsarStatement:
    """The older monthly holdings statement (`.xls`, sheet `Activities` like the transactions
    export, so detected by its title `תיק לתאריך DD/MM/YYYY`). `as_of` is the title's date, never
    the export date. Shekel prices are agorot; a USD price is per unit or per 100 units (bonds),
    decided per row by which one reproduces the row's value, and stored per unit."""

    institution: ClassVar[Institution] = Institution.OTSAR
    report_kind: ClassVar[ReportKind] = ReportKind.HOLDINGS
    version: ClassVar[str] = "otsar-statement-1"

    @staticmethod
    def _title_date(sheet: Sheet) -> str | None:
        for value in all_text(sheet, 8):
            if match := _STATEMENT_TITLE.match(value):
                return match.group(1)
        return None

    def detect(self, file: ReportFile) -> float:
        sheet = _sheet(file, TX_SHEET)
        return 1.0 if sheet is not None and self._title_date(sheet) is not None else 0.0

    @staticmethod
    def _portfolio_total(sheet: Sheet) -> Decimal:
        for row in sheet.rows[:15]:
            for i, cell in enumerate(row):
                if isinstance(cell, str) and text(cell) == STATEMENT_SUMMARY_LABEL:
                    for value in row[i + 1 :]:
                        if (n := number(value)) is not None:
                            return n
        raise ParseError(f"{STATEMENT_SUMMARY_LABEL} total not found")

    @staticmethod
    def _is_subtotal(row: Row) -> bool:
        return any(
            isinstance(c, str)
            and (t := normalize_text(c)).startswith(STATEMENT_SUBTOTAL_PREFIX)
            and t.endswith(":")
            for c in row
        )

    @staticmethod
    def _usd_rates(table: Table) -> list[Decimal]:
        """The shekels per dollar of every row labelled USD (anywhere in the table) with a
        non-zero value in both columns: the reference a mislabelled row must match."""
        rates = []
        for index, row in table.rows:
            if STATEMENT_CURRENCIES.get(text(table.get(row, "מטבע")) or "") != "USD":
                continue
            with located(GridLocation(index, TX_SHEET)):
                value_ils = number(table.get(row, "שווי אחזקה בשח"))
                value_ccy = number(table.get(row, "שווי אחזקה במטבע"))
            if value_ils and value_ccy:
                rates.append(value_ils / value_ccy)
        return rates

    def parse(self, file: ReportFile) -> ParseResult:
        sheet = _sheet(file, TX_SHEET)
        title_date = self._title_date(sheet) if sheet is not None else None
        if sheet is None or title_date is None:
            raise ParseError(
                f"sheet {TX_SHEET!r} with a {STATEMENT_TITLE_PREFIX!r} title not found"
            )
        result = ParseResult(self.institution, self.report_kind, self.version)
        result.external_account_no = _account_no(sheet)
        result.as_of = dmy_date(title_date)
        total = self._portfolio_total(sheet)

        table = find_table(sheet, STATEMENT_COLUMNS)
        usd_rates = self._usd_rates(table)
        for index, row in table.rows:
            with located(GridLocation(index, TX_SHEET)):
                key = security_number(table.get(row, "מספר נייר"))
                if key is None:
                    if self._is_subtotal(row):
                        continue
                    raise ParseError(f"row {index}: unexpected row without a security number")
                currency_label = text(table.get(row, "מטבע")) or ""
                currency = STATEMENT_CURRENCIES.get(currency_label)
                if currency is None:
                    raise ParseError(f"row {index}: unknown currency {currency_label!r}")
                quantity = require_number(table.get(row, "כמות"), "כמות")
                price = number(table.get(row, "שער"))
                cost_cell = table.get(row, "שער עלות מותאם")
                cost_price = (
                    None
                    if isinstance(cost_cell, str) and normalize_text(cost_cell) == NOT_CALCULATED
                    else number(cost_cell)
                )
                value_ils = require_number(table.get(row, "שווי אחזקה בשח"), "שווי אחזקה בשח")
                value_ccy = number(table.get(row, "שווי אחזקה במטבע"))
                unit = _unit(currency)
                per_100 = False
                relabelled = False
                name = text(table.get(row, "שם נייר"))
                if price is not None and currency == "ILS":
                    implied = quantity * price / 100
                    if not roughly_equal(implied, value_ils):
                        if not _relabelled_as_usd(quantity, price, value_ils, value_ccy, usd_rates):
                            raise ParseError(
                                f"row {index}: quantity * price / 100 != value",
                                gap=Gap(implied - value_ils, currency),
                            )
                        relabelled, currency, unit = True, "USD", _unit("USD")
                        price, per_100 = _foreign_price(index, quantity, price, value_ccy, currency)
                        shown = decode_entities(name) if name else key
                        result.warnings.append(
                            Note(
                                "currency_label_corrected",
                                f"{shown}: the report lists it in shekels, but its amounts "
                                "are in dollars, so tik read it as dollars",
                                security_key=key,
                                security_name=shown,
                            )
                        )
                elif price is not None:
                    price, per_100 = _foreign_price(index, quantity, price, value_ccy, currency)
                elif (
                    currency == "ILS"
                    and value_ccy is not None
                    and abs(value_ccy - value_ils) > SAME_VALUE_TOLERANCE
                ):
                    # Perhaps a dollar row with a wrong label, but no price to confirm it (old#398).
                    raise ParseError(
                        f"row {index}: a shekel row without a price, value in currency != value",
                        gap=Gap(value_ccy - value_ils, currency),
                    )
                raw = raw_row(table.header, row)
                if per_100:
                    raw["quoted_per_100"] = "true"
                if relabelled:
                    raw["currency_label_corrected"] = "true"
                result.holdings.append(
                    ParsedHolding(
                        file_row_index=index,
                        security=SecurityRef(
                            key=key,
                            currency=currency,
                            currency_stated=True,
                            price_unit=unit,
                            name=name,
                            symbol=text(table.get(row, "סימבול")),
                        ),
                        quantity=quantity,
                        price=price,
                        value_ils=value_ils,
                        value_ccy=value_ccy,
                        cost_basis_ils=(
                            quantity * cost_price / 100
                            if cost_price is not None and currency == "ILS"
                            else None
                        ),
                        raw=raw,
                    )
                )
        summed = sum((h.value_ils or ZERO for h in result.holdings), ZERO)
        if abs(summed - total) > 1:
            raise ParseError(
                f"{STATEMENT_SUMMARY_LABEL} total != sum of the holdings",
                gap=Gap(summed - total, "ILS"),
            )
        return result

    def finalize(self, result: ParseResult) -> None:
        return None
