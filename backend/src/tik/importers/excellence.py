"""Excellence: transactions ("תנועות היסטוריות") and holdings ("יתרות מקוונות").

cash_model = inside, cash in ILS. Transaction amounts are all positive in the file; the sign
comes from the action type, so amounts are set in `finalize`, after classification.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import ClassVar

from tik.db.enums import Institution, PriceUnit, ReportKind, TransactionType
from tik.diagnostics import GridLocation, vocabulary
from tik.importers.base import (
    ZERO,
    Gap,
    JSONValue,
    ParsedCash,
    ParsedHolding,
    ParsedTransaction,
    ParseError,
    ParseResult,
    ReportFile,
    SecurityRef,
    Table,
    dmy_date,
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
from tik.text import decode_entities

TX_SHEET = "תנועות היסטוריות"
HOLDINGS_SHEET = "יתרות מקוונות"
CASH_SWEEP = "9999905"  # "פחק בבנק": cash, not a holding

ACCOUNT_LABEL, PERIOD_LABEL, TO_LABEL = "חשבון", "תאריכים הנכללים בתקופה", "עד"
DATA_DATE_LABEL = "תאריך נכונות הנתונים"
_ACCOUNT = re.compile(rf"{ACCOUNT_LABEL}\s*:\s*([\d-]+)")
_PERIOD = re.compile(rf"{PERIOD_LABEL}\s*:\s*(\S+)\s*{TO_LABEL}\s*(\S+)")
_DATA_DATE = re.compile(rf"{DATA_DATE_LABEL}\s*:\s*(\d{{1,2}}/\d{{1,2}}/\d{{4}})")

TX_COLUMNS = [
    "שם נייר",
    "מספר נייר",
    "פעולה",
    "תאריך הזנה",
    "תאריך נכונות",
    "כמות",
    "שער",
    "שער המרה",
    'סכום מס בחו"ל',
    "סכום מס ישראל",
    "שווי כולל",
    "שווי כולל בשקלים",
    "עמלה",
]
HOLDINGS_COLUMNS = [
    "שם נייר",
    "מספר נייר",
    "שער אחרון",
    "כמות בתיק",
    "שווי אחזקה (₪)",
    "שווי במטבע",
    "שער עלות",
]

# Cash goes out (-) or in (+) for each type. The gross is the file's `שווי כולל בשקלים` for shekel
# rows and the currency amount for foreign ones (the `שווי כולל` or the quantity). Types in
# neither set (security transfers, crypto, ...) have no rule for this source yet and fail loudly.
_OUTFLOW = {
    TransactionType.BUY,
    TransactionType.CASH_WITHDRAWAL,
    TransactionType.FEE_MGMT,
    TransactionType.FEE_ACCOUNT,
    TransactionType.FEE_CUSTODY,
    TransactionType.FEE_OTHER,
    TransactionType.TAX,
}
_INFLOW_NET_OF_TAX = {
    TransactionType.SELL,
    TransactionType.CASH_DEPOSIT,
    TransactionType.INTEREST,
    TransactionType.DIVIDEND,
}


def _sheet(file: ReportFile, name: str) -> Sheet | None:
    return next((s for s in file.sheets if s.name == name), None)


def _account_no(sheet: Sheet) -> str:
    match = find_value(sheet, _ACCOUNT)
    if match is None:
        raise ParseError("account number not found")
    return match.group(1)


# Foreign activity. A foreign fund trade ("ק/חול" buys, "מ/חול" sells) is in the fund's currency,
# and on the same day rows on that currency's instruments settle it, per currency:
# - "משיכה" / "הפקדה" cash legs, which sum to the day's purchase costs and sale proceeds;
# - pairs that cancel: liabilities ("התחיבות"), "תש." / "תק." and receivables ("לקבל");
# - "מש/עמל" fee rows, the trades' commissions charged from the currency cash.
# They carry no cash of their own: they are checked and folded into the day's first trade in that
# currency. Buying a currency with shekels ("קניה") and converting one currency into another
# ("מש/המר" out, "הפ/המר" in) are FX conversions; "מש/ריב" is debit interest charged in a currency.
SETTLEMENT_ACTIONS = {"משיכה": -1, "הפקדה": 1}  # cash out / in
FEE_ACTION = "מש/עמל"  # on a trade day: the trade's commission, charged from the currency cash
TRADE_ACTIONS = {"ק/חול", "מ/חול"}  # buy, sell
CONVERSION_OUT, CONVERSION_IN = "מש/המר", "הפ/המר"
CURRENCY_ACTIONS = {
    *SETTLEMENT_ACTIONS,
    FEE_ACTION,
    "קניה",
    "מש/ריב",
    CONVERSION_OUT,
    CONVERSION_IN,
}
CENTS = Decimal("0.02")  # settlement legs equal a trade's total to the cent (two roundings)
LIABILITY_MARK = "התחיבות"
CANCELLING_MARKS = (LIABILITY_MARK, "תש.", "תק.", "לקבל")
FEE_MARK = "ע.מטח"  # the FX fee instrument, "ע.מטח<fund>": it names no currency
# Instrument names that mark cash in a foreign currency: "דולר ארהב", "דולר $XYZ L", the liability
# "התחיבות$XYZ L", "יורוXYZ G" and the euro purchase "B EUR/ILS".
CURRENCY_NAMES = {"דולר": "USD", "$": "USD", "יורו": "EUR", "EUR/ILS": "EUR"}

# Only instruments shaped like these count as cash: a shekel security whose name merely contains
# a currency word ("קרן כספית דולרית", "יורוקום") stays a security.
CURRENCY_INSTRUMENT = re.compile(r"^(?:דולר[ $]|התחיבות|יורו(?![א-ת])|\$ לקבל|B [A-Z]{3}/ILS)")
# An instrument without a currency name (the FX fee, a conversion, debit interest) gets the
# currency whose rate that day matches its own within 1% (USD and EUR are further apart).
RATE_TOLERANCE = Decimal("0.01")
RATE_PLACES = Decimal("1e-8")  # a rate worked out from the file's own ILS value and amount
NEAR_DAYS, DRIFT = 31, Decimal("0.03")  # with no named row that day: rates within a month
# Tax-shield bookkeeping ("מס עתידי", "מגן מס", "איפוס מגן מס"): deposits and withdrawals that
# net to zero and move no cash. Skipped with a warning.
TAX_SHIELD_MARKS = ("מס עתידי", "מגן מס")
INTEREST_ACTION = "ריבית"  # a negative interest row reverses an earlier one


@dataclass(frozen=True, eq=False)
class _Row:
    index: int
    action: str
    key: str | None
    name: str | None
    value_date: date
    trade_date: date | None
    quantity: Decimal
    price: Decimal
    fx: Decimal | None
    total: Decimal
    total_ils: Decimal
    commission: Decimal
    tax_il: Decimal
    tax_foreign: Decimal
    raw: dict[str, JSONValue]

    @property
    def foreign(self) -> bool:
        return self.fx is not None and self.fx not in (0, 1)

    @property
    def named_currency(self) -> str | None:
        if not CURRENCY_INSTRUMENT.match(self.name or ""):
            return None
        for marker, code in CURRENCY_NAMES.items():
            if marker in (self.name or ""):
                return code
        return None  # pragma: no cover - every instrument pattern contains a currency name

    @property
    def currency_row(self) -> bool:
        """A row on a currency instrument: priced at the FX rate, or (when the file leaves the
        rate out, as 1) a currency action on an instrument named as one. Its quantity is the
        amount in that currency; the "total" column holds something else."""
        if self.action in TRADE_ACTIONS:
            return False
        if self.foreign and self.price == self.fx:
            return True
        named = self.named_currency is not None or (self.name or "").startswith(FEE_MARK)
        return named and self.action in CURRENCY_ACTIONS

    @property
    def trade(self) -> bool:
        return self.foreign and self.action in TRADE_ACTIONS

    @property
    def cancelling(self) -> bool:
        return any(mark in (self.name or "") for mark in CANCELLING_MARKS)

    @property
    def rate(self) -> Decimal | None:
        """ILS per unit of currency: the trade's FX rate, or a currency row's own ILS / amount
        (right even when the file's rate column says 1)."""
        if self.trade or (self.foreign and self.price == self.fx):
            return self.fx
        if not self.quantity:
            return None
        return (self.total_ils / self.quantity).quantize(RATE_PLACES)


def _currency_note(key: str, name: str | None) -> Note:
    """A foreign security's currency isn't in the holdings report. Staging drops this when the
    stored security already has one (or this import's transactions give it)."""
    return Note(
        "foreign_currency_unknown",
        f"security {key}: foreign, currency not stated in the report",
        security_key=key,
        security_name=decode_entities(name) if name else key,
    )


def _read_row(table: Table, index: int, row: Row) -> _Row:
    action = text(table.get(row, "פעולה"))
    if action is None:
        raise ParseError(f"row {index}: no action")
    value_date = dmy_date(table.get(row, "תאריך נכונות"))
    if value_date is None:
        raise ParseError(f"row {index}: no value date")
    total_ils = require_number(table.get(row, "שווי כולל בשקלים"), "שווי כולל בשקלים")
    total = number(table.get(row, "שווי כולל")) or ZERO
    fx = number(table.get(row, "שער המרה"))
    name = text(table.get(row, "שם נייר")) or ""
    cancelling = bool(CURRENCY_INSTRUMENT.match(name)) and any(m in name for m in CANCELLING_MARKS)
    may_be_negative = action == INTEREST_ACTION or cancelling
    if (total_ils < 0 or total < 0) and not may_be_negative:
        raise ParseError(f"row {index}: negative amount; Excellence amounts are positive")
    key = security_number(table.get(row, "מספר נייר"))
    return _Row(
        index=index,
        action=action,
        key=None if key == CASH_SWEEP else key,
        name=text(table.get(row, "שם נייר")),
        value_date=value_date,
        trade_date=dmy_date(table.get(row, "תאריך הזנה")),
        quantity=number(table.get(row, "כמות")) or ZERO,
        price=number(table.get(row, "שער")) or ZERO,
        fx=fx,
        total=total,
        total_ils=total_ils,
        commission=number(table.get(row, "עמלה")) or ZERO,
        tax_il=number(table.get(row, "סכום מס ישראל")) or ZERO,
        tax_foreign=number(table.get(row, 'סכום מס בחו"ל')) or ZERO,
        raw=raw_row(table.header, row),
    )


def _transaction(r: _Row, **fields: object) -> ParsedTransaction:
    base: dict[str, object] = {
        "file_row_index": r.index,
        "value_date": r.value_date,
        "trade_date": r.trade_date,
        "raw_action": r.action,
        "fx_rate": r.fx,
        "commission": r.commission,
        "tax_il": r.tax_il,
        "tax_foreign": r.tax_foreign,
        "raw": r.raw,
    }
    base.update(fields)
    return ParsedTransaction(**base)  # type: ignore[arg-type]


def _shekel_row(r: _Row) -> ParsedTransaction:
    security = (
        SecurityRef(
            key=r.key,
            currency="ILS",
            currency_stated=True,
            price_unit=PriceUnit.AGOROT,
            name=r.name,
        )
        if r.key is not None
        else None
    )
    if security and r.quantity and not roughly_equal(r.quantity * r.price / 100, r.total_ils):
        raise ParseError(
            f"row {r.index}: quantity * price / 100 != total (agorot)",
            gap=Gap(r.quantity * r.price / 100 - r.total_ils, "ILS"),
        )
    return _transaction(
        r,
        security=security,
        quantity=r.quantity if security else None,
        price=r.price if security else None,
        price_unit=PriceUnit.AGOROT if security else None,
        currency="ILS",
        amount_ccy=r.total_ils,  # unsigned until finalize
        amount_ils=r.total_ils,
    )


def _symbol(name: str | None) -> str | None:
    match = re.match(r"([A-Z]{3,})\b", name or "")
    return match.group(1) if match else None


class _Currencies:
    """The currency of each foreign row. Rows on an instrument named as a currency say it;
    the others (fund trades, FX fees, conversions, debit interest) take the currency whose rate
    matches theirs: that day's named rows first, then the fund's symbol in a named instrument
    ("XYZ LN" and "דולר $XYZ L"), then the nearest day's named rows."""

    def __init__(self, rows: list[_Row]) -> None:
        self.rates: dict[str, list[tuple[date, Decimal]]] = defaultdict(list)
        self.symbols: dict[str, set[str]] = defaultdict(set)
        for r in rows:
            if r.currency_row and (code := r.named_currency) is not None:
                if (rate := r.rate) is not None and rate > 0:
                    self.rates[code].append((r.value_date, rate))
                for symbol in re.findall(r"[A-Z]{3,}", r.name or ""):
                    self.symbols[symbol].add(code)

    def _same_day(self, rate: Decimal, day: date) -> set[str]:
        """Currencies with a named row that day whose rate is within the tolerance."""
        return {
            code
            for code, known in self.rates.items()
            if any(d == day and abs(k / rate - 1) <= RATE_TOLERANCE for d, k in known)
        }

    def _closest(self, rate: Decimal, day: date) -> str | None:
        """Over the named rows within a month, the currency whose rate is clearly the closest:
        within 3%, and less than half as far as any other (rates drift between days)."""
        distance = {
            code: min(abs(k / rate - 1) for _, k in near)
            for code, known in self.rates.items()
            if (near := [(d, k) for d, k in known if abs((d - day).days) <= NEAR_DAYS])
        }
        if not distance:
            return None
        best = min(distance, key=lambda code: distance[code])
        others = [v for code, v in distance.items() if code != best]
        if distance[best] > DRIFT or any(v < 2 * distance[best] for v in others):
            return None
        return best

    def of(self, r: _Row) -> str:
        if r.currency_row and (code := r.named_currency) is not None:
            return code
        rate = r.rate
        if rate is not None and rate > 0:
            same_day = self._same_day(rate, r.value_date)
            if len(same_day) == 1:
                return same_day.pop()
            by_symbol = self.symbols.get(_symbol(r.name) or "", set())
            closest = self._closest(rate, r.value_date)
            if not same_day and r.trade and len(by_symbol) == 1:
                (code,) = by_symbol
                if closest in (None, code):  # the symbol mustn't contradict the rates
                    return code
            if not same_day and closest is not None:
                return closest
        raise ParseError(f"row {r.index}: can't tell the currency of {r.action!r} on {r.name!r}")


def _currency_leg(r: _Row, currency: str, sign: int = 1, **fields: object) -> ParsedTransaction:
    """One currency's cash: the amount is the row's quantity, its ILS value the file's own."""
    if r.quantity < 0:
        raise ParseError(f"row {r.index}: negative currency amount outside a settlement")
    if r.action in ("קניה", FEE_ACTION) and r.total != (r.quantity if r.foreign else r.total_ils):
        # Buying the currency and the FX fee always have total == amount (or == the ILS value
        # when the rate column is 1): anything else isn't a pattern this parser knows.
        raise ParseError(f"row {r.index}: currency row whose total isn't its amount")
    base: dict[str, object] = {
        "currency": currency,
        "amount_ccy": sign * r.quantity,
        "amount_ils": sign * r.total_ils,
        "fx_rate": r.rate,
    }
    base.update(fields)
    return _transaction(r, **base)


def _currency_purchase(r: _Row, currency: str) -> list[ParsedTransaction]:
    """Buying a currency with shekels: two linked legs, shekels out and the currency in."""
    ref = f"fx-{r.index}"
    shekels = _transaction(
        r, currency="ILS", amount_ccy=-r.total_ils, amount_ils=-r.total_ils, group_ref=ref
    )
    return [shekels, _currency_leg(r, currency, group_ref=ref)]


def _conversions(rows: list[_Row], currencies: _Currencies) -> list[ParsedTransaction]:
    """One currency converted into another on one day: "מש/המר" out and "הפ/המר" in, paired.
    Both legs take the outgoing leg's ILS value, so that they cancel exactly."""
    out = [r for r in rows if r.action == CONVERSION_OUT]
    into = [r for r in rows if r.action == CONVERSION_IN]
    if len(out) != 1 or len(into) != 1:
        raise ParseError(f"row {rows[0].index}: a conversion needs one row out and one in")
    (o,), (i,) = out, into
    from_ccy, to_ccy = currencies.of(o), currencies.of(i)
    if from_ccy == to_ccy:
        raise ParseError(f"row {o.index}: a conversion within one currency")
    if not roughly_equal(o.total_ils, i.total_ils, rel=Decimal("0.005")):
        raise ParseError(
            f"row {o.index}: the conversion's two sides differ in shekels",
            gap=Gap(o.total_ils - i.total_ils, "ILS"),
        )
    ref = f"fx-{o.index}"
    return [
        _currency_leg(o, from_ccy, sign=-1, group_ref=ref),
        _currency_leg(i, to_ccy, group_ref=ref, amount_ils=o.total_ils),
    ]


def _foreign_trade(r: _Row, currency: str, folded: list[_Row]) -> ParsedTransaction:
    if r.key is None:
        raise ParseError(f"row {r.index}: foreign row without a security")
    if not roughly_equal(r.quantity * r.price, r.total, floor=Decimal("0.02")):
        raise ParseError(
            f"row {r.index}: quantity * price != total (foreign, major units)",
            gap=Gap(r.quantity * r.price - r.total, currency),
        )
    raw = dict(r.raw)
    fees = [f for f in folded if f.action == FEE_ACTION and not f.cancelling]
    for i, leg in enumerate(f for f in folded if f not in fees):
        raw.update({f"settlement{i}.{k}": v for k, v in leg.raw.items()})
    for i, fee in enumerate(fees):
        raw.update({f"commission{i}.{k}": v for k, v in fee.raw.items()})
    return _transaction(
        r,
        security=SecurityRef(
            key=r.key,
            currency=currency,
            currency_stated=True,
            price_unit=PriceUnit.MAJOR,
            name=r.name,
        ),
        quantity=r.quantity,
        price=r.price,
        price_unit=PriceUnit.MAJOR,
        currency=currency,
        amount_ccy=r.total,  # unsigned until finalize
        amount_ils=r.total_ils,
        raw=raw,
    )


def _settle(
    day: date, currency: str, trades: list[_Row], rows: list[_Row], result: ParseResult
) -> list[_Row]:
    """Check one day's settlement rows in one currency against its trades; returns them, to be
    folded into the first trade. A trade without any takes its cash from the currency balance,
    with a warning: the currency may have been bought on an earlier day, and an export that lacks
    that purchase needs it added as a correction."""
    if not trades:
        raise ParseError(f"row {rows[0].index}: settlement rows in {currency} without a trade")
    if not rows:
        result.warnings.append(
            Note(
                "foreign_trade_without_settlement",
                f"row {trades[0].index}: foreign trade on {day} without settlement rows; its cash "
                "comes from the currency balance",
                row=trades[0].index,
                date=day,
            )
        )
        return []
    cancelling = [r for r in rows if r.cancelling]
    fees = [r for r in rows if r.action == FEE_ACTION and not r.cancelling]
    legs = [r for r in rows if r not in cancelling and r not in fees]
    for key in {r.key for r in cancelling}:
        if sum((r.quantity for r in cancelling if r.key == key), ZERO) != 0:
            raise ParseError(
                f"row {trades[0].index}: settlement liability rows don't cancel",
                gap=Gap(sum((r.quantity for r in cancelling if r.key == key), ZERO), currency),
            )
    cash = sum((SETTLEMENT_ACTIONS[leg.action] * leg.quantity for leg in legs), ZERO)
    traded = sum((t.total if t.action == "מ/חול" else -t.total for t in trades), ZERO)
    if not roughly_equal(cash, traded, rel=ZERO, floor=CENTS * len(trades)):
        raise ParseError(
            f"row {trades[0].index}: settlement rows don't match the trades' totals",
            gap=Gap(cash - traded, currency),
        )
    charged = sum((f.quantity for f in fees), ZERO)
    commissions = sum((t.commission for t in trades), ZERO)
    if charged != commissions:
        raise ParseError(
            f"row {trades[0].index}: the FX fee rows don't equal the commissions",
            gap=Gap(charged - commissions, currency),
        )
    return rows


class ExcellenceTransactions:
    institution: ClassVar[Institution] = Institution.EXCELLENCE
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = "excellence-tx-3"

    def detect(self, file: ReportFile) -> float:
        return 1.0 if _sheet(file, TX_SHEET) is not None else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        sheet = _sheet(file, TX_SHEET)
        if sheet is None:
            raise ParseError(f"sheet {TX_SHEET!r} not found")
        result = ParseResult(self.institution, self.report_kind, self.version)
        result.amounts_unsigned = True
        result.external_account_no = _account_no(sheet)
        if period := find_value(sheet, _PERIOD):
            result.period_from = dmy_date(period.group(1))
            result.period_to = dmy_date(period.group(2))
        if data_date := find_value(sheet, _DATA_DATE):
            result.as_of = dmy_date(data_date.group(1))

        table = find_table(sheet, TX_COLUMNS)
        all_rows: list[_Row] = []
        for index, row in table.rows:
            with located(GridLocation(index, TX_SHEET)):
                all_rows.append(_read_row(table, index, row))
        tax_shield = [
            r
            for r in all_rows
            if r.action in SETTLEMENT_ACTIONS
            and not r.currency_row
            and any(m in (r.name or "") for m in TAX_SHIELD_MARKS)
        ]
        if tax_shield:
            result.warnings.append(
                Note(
                    "tax_shield_skipped",
                    f"{len(tax_shield)} tax-shield row(s) skipped (not cash)",
                    count=len(tax_shield),
                )
            )
            if sum((SETTLEMENT_ACTIONS[r.action] * r.total_ils for r in tax_shield), ZERO):
                # Over a whole history they net to zero; one file may cut a pair in two.
                result.warnings.append(
                    Note(
                        "tax_shield_unbalanced",
                        "the tax-shield rows don't net to zero in this file",
                    )
                )
        rows = [r for r in all_rows if r not in tax_shield]
        currencies = _Currencies(rows)

        # Each day's trades and settlement rows, per currency.
        trades: dict[tuple[date, str], list[_Row]] = defaultdict(list)
        for r in rows:
            if r.trade:
                with located(GridLocation(r.index, TX_SHEET)):
                    trades[(r.value_date, currencies.of(r))].append(r)
        trade_days = {day for day, _ in trades}
        settlement: dict[tuple[date, str], list[_Row]] = defaultdict(list)
        for r in rows:
            if (
                r.currency_row
                and r.value_date in trade_days
                and (r.action in SETTLEMENT_ACTIONS or r.action == FEE_ACTION or r.cancelling)
            ):
                with located(GridLocation(r.index, TX_SHEET)):
                    settlement[(r.value_date, currencies.of(r))].append(r)
        folded: dict[_Row, list[_Row]] = {}
        for day, currency in sorted({*trades, *settlement}):
            day_trades = trades.get((day, currency), [])
            day_rows = settlement.get((day, currency), [])
            with located(GridLocation((day_trades or day_rows)[0].index, TX_SHEET)):
                legs = _settle(day, currency, day_trades, day_rows, result)
            folded[day_trades[0]] = legs
        absorbed = {r for legs in settlement.values() for r in legs}

        conversion_days: dict[date, list[_Row]] = defaultdict(list)
        for r in rows:
            if r.currency_row and r.action in (CONVERSION_OUT, CONVERSION_IN):
                conversion_days[r.value_date].append(r)
        for r in rows:
            with located(GridLocation(r.index, TX_SHEET)):
                if r in absorbed:
                    continue
                if r.trade:
                    result.transactions.append(
                        _foreign_trade(r, currencies.of(r), folded.get(r, []))
                    )
                elif r.currency_row and r.action in (CONVERSION_OUT, CONVERSION_IN):
                    pair = conversion_days.pop(r.value_date, None)
                    if pair is not None:
                        result.transactions.extend(_conversions(pair, currencies))
                elif r.currency_row and r.action == "קניה":
                    result.transactions.extend(_currency_purchase(r, currencies.of(r)))
                elif r.currency_row:
                    result.transactions.append(_currency_leg(r, currencies.of(r)))
                elif r.foreign:
                    raise ParseError(f"row {r.index}: foreign-currency row outside a known pattern")
                else:
                    result.transactions.append(_shekel_row(r))
        return result

    def finalize(self, result: ParseResult) -> None:
        """Sign amounts by type: cash out is negative, and costs and taxes are netted in."""
        for t in result.transactions:
            with located(GridLocation(t.file_row_index, TX_SHEET)):
                gross = t.amount_ccy
                file_ils = t.amount_ils  # the report's own ILS figure, before signing
                presigned = (t.group_ref or "").startswith(
                    "fx-"
                )  # conversion legs, signed in parse
                if presigned and t.type not in (
                    TransactionType.FX_CONVERSION,
                    TransactionType.UNKNOWN,
                ):
                    raise ParseError(
                        f"row {t.file_row_index}: a currency conversion leg can only be "
                        "FX_CONVERSION"
                    )
                if t.type is TransactionType.UNKNOWN:
                    net = gross  # resolved on re-parse once the action is mapped
                elif t.type in _OUTFLOW:
                    net = -(gross + t.commission)
                elif t.type in _INFLOW_NET_OF_TAX:
                    net = gross - t.commission - t.tax_il - t.tax_foreign
                elif t.type is TransactionType.TAX_REFUND:
                    net = gross
                elif t.type is TransactionType.FX_CONVERSION:
                    net = gross  # the legs are signed when parsed: one currency out, another in
                else:
                    raise ParseError(
                        f"row {t.file_row_index}: {t.type.value} has no amount rule for "
                        "Excellence yet"
                    )
                if t.type is TransactionType.BUY and t.quantity is not None:
                    t.quantity = abs(t.quantity)
                elif t.type is TransactionType.SELL and t.quantity is not None:
                    t.quantity = -abs(t.quantity)
                t.amount_ccy = net
                if t.currency == "ILS":
                    t.amount_ils = net
                elif t.type is TransactionType.FX_CONVERSION and file_ils is not None:
                    t.amount_ils = (
                        file_ils  # what was actually paid, so the two legs cancel exactly
                    )
                elif t.fx_rate is not None:
                    t.amount_ils = net * t.fx_rate
                else:
                    t.amount_ils = None
        result.amounts_unsigned = False


class ExcellenceHoldings:
    institution: ClassVar[Institution] = Institution.EXCELLENCE
    report_kind: ClassVar[ReportKind] = ReportKind.HOLDINGS
    version: ClassVar[str] = "excellence-holdings-1"

    def detect(self, file: ReportFile) -> float:
        return 1.0 if _sheet(file, HOLDINGS_SHEET) is not None else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        sheet = _sheet(file, HOLDINGS_SHEET)
        if sheet is None:
            raise ParseError(f"sheet {HOLDINGS_SHEET!r} not found")
        result = ParseResult(self.institution, self.report_kind, self.version)
        result.external_account_no = _account_no(sheet)
        data_date = find_value(sheet, _DATA_DATE)
        if data_date is None:
            raise ParseError("data date not found")
        result.as_of = dmy_date(data_date.group(1))

        table = find_table(sheet, HOLDINGS_COLUMNS)
        for index, row in table.rows:
            with located(GridLocation(index, HOLDINGS_SHEET)):
                key = security_number(table.get(row, "מספר נייר"))
                if key is None:
                    raise ParseError(f"row {index}: no security number")
                quantity = require_number(table.get(row, "כמות בתיק"), "כמות בתיק")
                value_ils = number(table.get(row, "שווי אחזקה (₪)"))
                value_ccy = number(table.get(row, "שווי במטבע"))
                if key == CASH_SWEEP:
                    result.cash.append(ParsedCash("ILS", value_ils or ZERO))
                    continue
                # No currency column: equal values mean shekels (quoted in agorot); otherwise the
                # security is foreign and quoted in its own currency, which the file doesn't name.
                is_ils = value_ils is not None and value_ils == value_ccy
                price = number(table.get(row, "שער אחרון"))
                if (
                    is_ils
                    and price is not None
                    and value_ils is not None
                    and not roughly_equal(quantity * price / 100, value_ils)
                ):
                    raise ParseError(
                        f"row {index}: quantity * price / 100 != value (agorot)",
                        gap=Gap(quantity * price / 100 - value_ils, "ILS"),
                    )
                cost_price = number(table.get(row, "שער עלות"))
                divisor = 100 if is_ils else 1
                if not is_ils:
                    result.warnings.append(_currency_note(key, text(table.get(row, "שם נייר"))))
                result.holdings.append(
                    ParsedHolding(
                        file_row_index=index,
                        security=SecurityRef(
                            key=key,
                            currency="ILS" if is_ils else None,
                            currency_stated=is_ils,
                            price_unit=PriceUnit.AGOROT if is_ils else PriceUnit.MAJOR,
                            name=text(table.get(row, "שם נייר")),
                        ),
                        quantity=quantity,
                        price=price,
                        value_ils=value_ils,
                        value_ccy=value_ccy,
                        cost_basis_ils=(
                            quantity * cost_price / divisor
                            if cost_price is not None and is_ils
                            else None
                        ),
                        raw=raw_row(table.header, row),
                    )
                )
        return result

    def finalize(self, result: ParseResult) -> None:
        return None


EOD_SHEET = "תיק סוף יום"
EOD_COLUMNS = [
    "שם נייר",
    "מספר נייר",
    "כמות בתיק",
    "מחיר ממוצע",
    "שער בסיס",
    "ערך",
    "תאריך פעולה אחרונה",
]
SHEKEL_CASH_NAME = "יתרת מזומן שקלי"


def _eod_cash_currency(index: int, name: str | None, key: str | None) -> str:
    if name == SHEKEL_CASH_NAME or key == CASH_SWEEP:
        return "ILS"
    for marker, code in CURRENCY_NAMES.items():
        if marker in (name or ""):
            return code
    raise ParseError(f"row {index}: a cash-like line in an unknown currency: {name!r}")


class ExcellenceEndOfDay:
    """The end-of-day portfolio ("תיק סוף יום"): positions plus cash per currency.

    Preferred over "יתרות מקוונות", which has no cash. `ערך` is in each line's own currency:
    shekel funds are quantity * price / 100 (agorot); a foreign fund is quantity * price in its
    currency; cash lines ("יתרת מזומן שקלי", a currency instrument such as "דולר ארהב") have
    value == quantity.
    """

    institution: ClassVar[Institution] = Institution.EXCELLENCE
    report_kind: ClassVar[ReportKind] = ReportKind.HOLDINGS
    version: ClassVar[str] = "excellence-eod-1"

    def detect(self, file: ReportFile) -> float:
        return 1.0 if _sheet(file, EOD_SHEET) is not None else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        sheet = _sheet(file, EOD_SHEET)
        if sheet is None:
            raise ParseError(f"sheet {EOD_SHEET!r} not found")
        result = ParseResult(self.institution, self.report_kind, self.version)
        result.external_account_no = _account_no(sheet)
        data_date = find_value(sheet, _DATA_DATE)
        if data_date is None:
            raise ParseError("data date not found")
        result.as_of = dmy_date(data_date.group(1))

        table = find_table(sheet, EOD_COLUMNS)
        cash: dict[str, Decimal] = defaultdict(Decimal)
        seen: set[str] = set()
        for index, row in table.rows:
            with located(GridLocation(index, EOD_SHEET)):
                name = text(table.get(row, "שם נייר"))
                quantity = require_number(table.get(row, "כמות בתיק"), "כמות בתיק")
                price = number(table.get(row, "שער בסיס"))
                value = require_number(table.get(row, "ערך"), "ערך")
                key = security_number(table.get(row, "מספר נייר"))
                # A fund's value is exactly quantity * price (/ 100 in agorot); a cash line's is its
                # quantity, which its price doesn't explain. A fund whose name mentions "$" or
                # "דולר" and whose price happens to be 1 is still a fund.
                if key == CASH_SWEEP:  # "פחק בבנק": cash by definition, whatever its price
                    cash["ILS"] += value
                    continue
                if name == SHEKEL_CASH_NAME:  # the shekel cash line, by its name
                    cash["ILS"] += quantity
                    continue
                if price is None and not any(m in (name or "") for m in CURRENCY_NAMES):
                    raise ParseError(f"row {index}: no price")
                agorot = price is not None and quantity * price / 100 == value
                major = price is not None and quantity * price == value
                if value == quantity and not (agorot or major):
                    cash[_eod_cash_currency(index, name, key)] += quantity
                    continue
                if key is None:
                    raise ParseError(f"row {index}: unexpected line without a security number")
                if key in seen:
                    raise ParseError(f"row {index}: security {key} appears twice")
                seen.add(key)
                if price is None:
                    raise ParseError(f"row {index}: no price")
                if not (agorot or major):
                    # Displayed values may be rounded: allow 0.5%, without any absolute floor, so a
                    # tiny position can't match both forms.
                    agorot = roughly_equal(quantity * price / 100, value, floor=ZERO)
                    major = not agorot and roughly_equal(quantity * price, value, floor=ZERO)
                average = number(table.get(row, "מחיר ממוצע"))
                if agorot:
                    ref = SecurityRef(
                        key=key,
                        currency="ILS",
                        currency_stated=True,
                        price_unit=PriceUnit.AGOROT,
                        name=name,
                    )
                    value_ils: Decimal | None = value
                    cost = quantity * average / 100 if average is not None else None
                elif major:
                    # Foreign: valued in its own currency, which the report doesn't name (the
                    # transactions do, so it's filled in from them).
                    ref = SecurityRef(key=key, currency=None, price_unit=PriceUnit.MAJOR, name=name)
                    value_ils, cost = None, None
                    result.warnings.append(_currency_note(key, name))
                else:
                    raise ParseError(f"row {index}: value is neither quantity * price nor / 100")
                result.holdings.append(
                    ParsedHolding(
                        file_row_index=index,
                        security=ref,
                        quantity=quantity,
                        price=price,
                        value_ils=value_ils,
                        value_ccy=value,
                        cost_basis_ils=cost,
                        raw=raw_row(table.header, row),
                    )
                )
        result.cash.extend(ParsedCash(ccy, amount) for ccy, amount in sorted(cash.items()))
        return result

    def finalize(self, result: ParseResult) -> None:
        return None


VOCABULARY: frozenset[str] = vocabulary(
    [
        TX_SHEET,
        HOLDINGS_SHEET,
        EOD_SHEET,
        *TX_COLUMNS,
        *HOLDINGS_COLUMNS,
        *EOD_COLUMNS,
        SHEKEL_CASH_NAME,
        ACCOUNT_LABEL,
        PERIOD_LABEL,
        TO_LABEL,
        DATA_DATE_LABEL,
        *SETTLEMENT_ACTIONS,
        *TRADE_ACTIONS,
        *CURRENCY_ACTIONS,
        INTEREST_ACTION,
        LIABILITY_MARK,
        *CANCELLING_MARKS,
        FEE_MARK,
        *TAX_SHIELD_MARKS,
        *CURRENCY_NAMES,
    ]
)
