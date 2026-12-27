"""Manual history: movements the institutions' own reports can't give, typed into a CSV.

Official reports come first. A manual file fills what they can't: history older than an export
allows, or an account with no exports at all. One file is one
account's movements over the period it covers:

    tik manual history,1
    institution,otsar
    account number,12-345678          (optional: matches the account)
    covers,01/12/2021,31/12/2023      (required: the period it covers; a re-import replaces it)
    kind,correction                   (optional: see below)

    date,action,security,name,quantity,price,currency,amount,fee,tax,note
    15/12/2021,buy,2222222,an ETF,40,150.00,ILS,,9.00,,

Actions: buy, sell, deposit, withdrawal, transfer_in, transfer_out, dividend, interest, fee, tax.
Deposits and withdrawals are for accounts that hold their own cash (Excellence, Spark);
for one whose cash is outside it (Otsar's checking account) a buy is the money going in, and
staging refuses them there.
Prices are in major units (shekels, dollars). A buy or sell's amount is quantity x price when
left empty; when given, it must agree within 0.5%. Fees and taxes are positive numbers, always
paid from the row's cash; the action gives every amount its sign. Kraken isn't accepted: its full
ledger comes from its API (`tik fetch kraken`). Rows are typed by their action, so there is no
mapping step.
Staging accepts them only before the account's official coverage (`ingest/staging.py`), and
reports say when a figure includes manual history.

`kind,correction` makes it a correction instead: rows an official report left out, inside its
coverage (a purchase the export lacks and a statement shows, say). A
correction only adds rows, inside the account's official coverage: it gives no coverage of its
own, official imports never replace its rows, and a corrections file is the account's whole set
of corrections, so importing it again replaces them all (`covers` is optional there). Reports
say "includes manual corrections".
A currency conversion is two rows on one day: `conversion_out` (the currency paid) and
`conversion_in` (the currency received), each with its amount in its own currency.
`tik manual-template FILE` writes an example.

A property's rent and costs come in the same file, with the property's name in place of the
institution (#28):

    tik manual history,1
    property,Beach flat
    covers,01/01/2026,31/03/2026

    date,action,through,currency,amount,source,note
    01/01/2026,rent,manager,ILS,4000,January statement,
    01/01/2026,management_fee,manager,ILS,320,January statement,
    05/01/2026,withdrawal,manager,ILS,3680,January statement,
    12/02/2026,insurance,owner,ILS,900,insurance bill,

`through` says whose hands the money went through, and tik never guesses it: `manager` (a property
manager holds it for the owner until a withdrawal pays it out) or `owner` (paid or received
directly). `improvement` is money put into the property, which raises its value; `repair` is a
running cost, which doesn't. `property_tax` is municipal or county tax on the property itself, a
running cost; `income_tax` is tax on its rent, which counts as tax and not as a cost, and
`income_tax_refund` is such tax given back. Amounts are in the property's currency; for one in
dollars, what the owner paid directly for running costs, income tax or the purchase can be in
shekels, as it was paid (#466).
"""

from __future__ import annotations

import csv
import io
from collections.abc import Callable, Iterator, Sequence
from datetime import date
from decimal import Decimal
from typing import ClassVar

from tik.db.enums import (
    NOT_OFFERED,
    Institution,
    PaidBy,
    PriceUnit,
    PropertyItem,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.diagnostics import GridLocation, vocabulary
from tik.importers.base import (
    ZERO,
    Gap,
    JSONValue,
    ParsedTransaction,
    ParseError,
    ParseResult,
    ReportFile,
    SecurityRef,
    dmy_date,
    located,
    number,
    roughly_equal,
    security_number,
)

TITLE = "tik manual history"
MANUAL_PREFIX = "manual-"  # every manual file's parser_version starts with it
VERSION = f"{MANUAL_PREFIX}1"  # history: before the account's official reports
CORRECTION_VERSION = f"{MANUAL_PREFIX}correction-1"  # rows an official report left out
HISTORY_ACTION, CORRECTION_ACTION = "manual: ", "correction: "  # raw_action prefixes
COLUMNS = [
    "date", "action", "security", "name", "quantity", "price", "currency", "amount", "fee",
    "tax", "note",
]  # fmt: skip
ACTIONS = {
    "buy": TransactionType.BUY,
    "sell": TransactionType.SELL,
    "deposit": TransactionType.CASH_DEPOSIT,
    "withdrawal": TransactionType.CASH_WITHDRAWAL,
    "transfer_in": TransactionType.SECURITY_TRANSFER_IN,
    "transfer_out": TransactionType.SECURITY_TRANSFER_OUT,
    "dividend": TransactionType.DIVIDEND,
    "interest": TransactionType.INTEREST,
    "fee": TransactionType.FEE_OTHER,
    "tax": TransactionType.TAX,
    "conversion_out": TransactionType.FX_CONVERSION,  # one currency out ...
    "conversion_in": TransactionType.FX_CONVERSION,  # ... another in (two rows)
}
TRADES = {"buy", "sell"}
CURRENCIES = {"ILS", "USD", "EUR", "GBP", "CHF", "JPY", "CAD", "AUD"}  # ISO codes, never "NIS"
WITH_SECURITY = {"buy", "sell", "transfer_in", "transfer_out"}

# A property's rows: what each is, and the type it counts as. Costs are running costs; what is put
# into the property is a deposit, so no cost, and neither is tax on the rent
# (docs/plan/05-parsers/07-manual-history.md).
PROPERTY_COLUMNS = ["date", "action", "through", "currency", "amount", "source", "note"]
PROPERTY_ACTIONS = {
    PropertyItem.RENT: TransactionType.DIVIDEND,
    PropertyItem.MANAGEMENT_FEE: TransactionType.FEE_MGMT,
    PropertyItem.REPAIR: TransactionType.FEE_OTHER,
    PropertyItem.INSURANCE: TransactionType.FEE_OTHER,
    PropertyItem.PROPERTY_TAX: TransactionType.FEE_OTHER,
    PropertyItem.INCOME_TAX: TransactionType.TAX,
    PropertyItem.INCOME_TAX_REFUND: TransactionType.TAX_REFUND,
    PropertyItem.ACCOUNTING: TransactionType.FEE_OTHER,
    PropertyItem.OTHER_COST: TransactionType.FEE_OTHER,
    PropertyItem.IMPROVEMENT: TransactionType.CASH_DEPOSIT,
    PropertyItem.PURCHASE_COSTS: TransactionType.CASH_DEPOSIT,
    PropertyItem.PURCHASE_PAYMENT: TransactionType.CASH_DEPOSIT,
    PropertyItem.WITHDRAWAL: TransactionType.CASH_WITHDRAWAL,
    PropertyItem.DEPOSIT: TransactionType.CASH_DEPOSIT,
}
COMES_IN = {PropertyItem.RENT, PropertyItem.INCOME_TAX_REFUND}  # beside what is put in
OWNER, MANAGER = "owner", "manager"
MORTGAGE = "mortgage"  # a payment of the price its loan paid (#397)
# Those that can go only one way: the buyer pays the costs of buying, and a withdrawal or a deposit
# moves the cash a manager holds.
ONLY_THROUGH = {
    PropertyItem.PURCHASE_COSTS: OWNER,
    PropertyItem.WITHDRAWAL: MANAGER,
    PropertyItem.DEPOSIT: MANAGER,
}

# The labels of the file's own header block, and its two kinds.
META_KEYS = ("institution", "property", "account number", "covers", "kind")
KINDS = ("history", "correction")

VOCABULARY: frozenset[str] = vocabulary(
    [
        TITLE,
        *COLUMNS,
        *ACTIONS,
        *PROPERTY_COLUMNS,
        *PROPERTY_ACTIONS,
        OWNER,
        MANAGER,
        MORTGAGE,
        *META_KEYS,
        *KINDS,
        *(i.value for i in Institution),
        *CURRENCIES,
    ]
)

TEMPLATE = (
    f"{TITLE},1\n"
    "institution,otsar\n"
    "account number,\n"
    "covers,01/12/2021,31/12/2023\n"
    "\n" + ",".join(COLUMNS) + "\n"
    "15/12/2021,buy,2222222,an ETF,40,150.00,ILS,,9.00,,\n"
    "06/02/2023,sell,1111111,a money market fund,1000,3.40,ILS,3400,,,\n"
)
PROPERTY_TEMPLATE = (
    f"{TITLE},1\n"
    "property,the property's name in tik\n"
    "covers,01/01/2026,31/03/2026\n"
    "\n" + ",".join(PROPERTY_COLUMNS) + "\n"
    "01/01/2026,rent,manager,ILS,4000,January statement,\n"
    "01/01/2026,management_fee,manager,ILS,320,January statement,\n"
    "05/01/2026,withdrawal,manager,ILS,3680,January statement,\n"
    "12/02/2026,insurance,owner,ILS,900,insurance bill,\n"
    "20/02/2026,repair,owner,ILS,450,plumber's bill,a running cost\n"
    "10/03/2026,improvement,owner,ILS,25000,contractor's bill,a new kitchen: raises the value\n"
)


def _rows(file: ReportFile) -> list[list[str]]:
    members = file.csv_members
    if not members:
        return []
    return list(csv.reader(io.StringIO(members[0][1])))


def _first(row: list[str]) -> str:
    return (row[0] if row else "").strip().lower()


Where = Callable[[], GridLocation | None]


class ManualHistory:
    institution: ClassVar[Institution] = Institution.OTSAR  # per file, from its header
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = VERSION

    def detect(self, file: ReportFile) -> float:
        rows = _rows(file)
        return 1.0 if rows and _first(rows[0]) == TITLE else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        rows = _rows(file)
        if not rows or _first(rows[0]) != TITLE:
            raise ParseError(f"not a manual history file (its first cell must be {TITLE!r})")
        member = file.csv_members[0][0] if file.suffix == ".zip" else None

        def at(row: int | None) -> Where:
            return lambda: None if row is None else GridLocation(row, member=member)

        meta: dict[str, list[str]] = {}
        meta_at: dict[str, int] = {}  # the file row each header-block key sits on
        header_at = None
        for i, row in enumerate(rows[1:], start=1):
            key = _first(row)
            if key == "date":
                header_at = i
                break
            if key:
                meta[key] = [c.strip() for c in row[1:]]
                meta_at.setdefault(key, i)
        if header_at is None:
            raise ParseError("no header row starting with 'date'")
        header = [c.strip().lower() for c in rows[header_at]]
        missing = [c for c in ("date", "action", "currency") if c not in header]
        if missing:
            with located(at(header_at)):
                raise ParseError(f"missing column(s): {', '.join(missing)}")
        kind = (meta.get("kind") or [KINDS[0]])[0].lower()
        if kind not in KINDS:
            with located(at(meta_at.get("kind"))):
                raise ParseError("the 'kind' row must be 'history' or 'correction'")
        correction = kind == KINDS[1]
        if "property" in meta:
            return self._property(rows, header_at, header, meta, meta_at, correction, at)
        allowed = [i for i in Institution if i not in NOT_OFFERED and i is not Institution.KRAKEN]
        try:
            institution = Institution((meta.get("institution") or [""])[0].lower())
        except ValueError:
            institution = None
        if institution not in allowed:
            with located(at(meta_at.get("institution"))):
                raise ParseError("the 'institution' row must name one of: "
                                 + ", ".join(i.value for i in allowed)
                                 + " (Kraken's history comes from its API)")  # fmt: skip
        result = ParseResult(
            institution, ReportKind.TRANSACTIONS, CORRECTION_VERSION if correction else VERSION
        )
        result.preclassified = True
        result.external_account_no = (meta.get("account number") or [""])[0] or None
        for index, cells in _cells(rows, header_at, header, at):
            with located(at(index - 1)):
                prefix = CORRECTION_ACTION if correction else HISTORY_ACTION
                result.transactions.append(transaction_row(index, cells, prefix))
        if not result.transactions:
            raise ParseError("no movements")
        _check_conversions(result.transactions, lambda t_index: at(t_index - 1))
        with located(at(meta_at.get("covers"))):
            _covers(result, meta, correction)
        return result

    @staticmethod
    def _property(
        rows: list[list[str]], header_at: int, header: list[str], meta: dict[str, list[str]],
        meta_at: dict[str, int], correction: bool, at: Callable[[int | None], Where],
    ) -> ParseResult:  # fmt: skip
        """A property's rent and costs: the account is named, as no institution reports it."""
        with located(at(meta_at.get("property"))):
            name = (meta["property"] or [""])[0]
            if not name:
                raise ParseError("the 'property' row must give the property's name in tik")
            if "institution" in meta:
                raise ParseError("give a 'property' row or an 'institution' row, not both")
        if correction:
            with located(at(meta_at.get("kind"))):
                raise ParseError("a property has no official reports to correct: leave out the "
                                 "'kind' row")  # fmt: skip
        missing = [c for c in ("amount", "through") if c not in header]
        if missing:
            with located(at(header_at)):
                raise ParseError(f"missing column(s): {', '.join(missing)}")
        result = ParseResult(Institution.MANUAL, ReportKind.TRANSACTIONS, VERSION)
        result.preclassified = True
        result.account_name = name
        for index, cells in _cells(rows, header_at, header, at):
            with located(at(index - 1)):
                result.transactions.append(property_row(index, cells))
        if not result.transactions:
            raise ParseError("no movements")
        with located(at(meta_at.get("covers"))):
            _covers(result, meta, False)
        return result

    def finalize(self, result: ParseResult) -> None:
        return None


def _cells(
    rows: list[list[str]], header_at: int, header: Sequence[str], at: Callable[[int | None], Where]
) -> Iterator[tuple[int, dict[str, str]]]:
    """Each row with something in it, by column, with its number in the file (from 1)."""
    for index, row in enumerate(rows[header_at + 1 :], start=header_at + 2):
        with located(at(index - 1)):  # `index` counts from 1: the row's raw index is one less
            if any(c.strip() for c in row[len(header) :]):
                raise ParseError(f"row {index}: more cells than columns (quote numbers with "
                                 "commas, e.g. \"1,234\")")  # fmt: skip
        cells = dict(zip(header, (c.strip() for c in row), strict=False))
        if any(cells.values()):
            yield index, cells


def _covers(result: ParseResult, meta: dict[str, list[str]], correction: bool) -> None:
    """The period the file says it covers, which every row must fall in."""
    covers = meta.get("covers") or []
    start = dmy_date(covers[0]) if covers and covers[0] else None
    end = dmy_date(covers[1]) if len(covers) > 1 and covers[1] else None
    days = [t.value_date for t in result.transactions]
    if correction and start is None and end is None:
        start, end = min(days), max(days)
    if start is None or end is None:
        raise ParseError("the 'covers' row needs the period's first and last day "
                         "(a re-import then replaces exactly that period)")  # fmt: skip
    result.period_from, result.period_to = start, end
    if not result.period_from <= min(days) <= max(days) <= result.period_to:
        raise ParseError("a movement falls outside the 'covers' dates")


def unpaired_conversions(rows: Sequence[ParsedTransaction]) -> list[date]:
    """The days whose conversions aren't one currency out and another in: a lone leg would move
    cash without being a flow, as if gained or lost."""
    days: dict[date, tuple[set[str], set[str]]] = {}
    for t in rows:
        if t.type is TransactionType.FX_CONVERSION:
            out, into = days.setdefault(t.value_date, (set(), set()))
            (out if t.amount_ccy < 0 else into).add(t.currency)
    return [day for day, (out, into) in days.items() if not out or not into or out & into]


def _check_conversions(rows: list[ParsedTransaction], where: Callable[[int], Where]) -> None:
    """A conversion is one currency out and another in on the same day, with no security. `where`
    gives the location of a row by its `file_row_index`."""
    first: dict[date, int] = {}  # the day's first conversion row
    for t in rows:
        if t.type is not TransactionType.FX_CONVERSION:
            continue
        if t.security is not None:
            with located(where(t.file_row_index)):
                raise ParseError(f"row {t.file_row_index}: a conversion has no security")
        first.setdefault(t.value_date, t.file_row_index)
    for day in unpaired_conversions(rows):
        with located(where(first[day])):
            raise ParseError(f"{day}: a conversion needs a conversion_out and a conversion_in "
                             "in two different currencies on the same day")  # fmt: skip


def _amount(cells: dict[str, str], name: str, index: int) -> Decimal:
    value = number(cells.get(name) or None)
    if value is not None and value < 0:
        raise ParseError(f"row {index}: {name} must be positive (the action gives the sign)")
    return value or ZERO


def _day_and_currency(index: int, cells: dict[str, str]) -> tuple[date, str]:
    day = dmy_date(cells.get("date") or None)
    if day is None:
        raise ParseError(f"row {index}: no date")
    currency = (cells.get("currency") or "").upper()
    if currency not in CURRENCIES:
        raise ParseError(f"row {index}: currency must be a 3-letter code: "
                         + ", ".join(sorted(CURRENCIES)))  # fmt: skip
    return day, currency


def property_row(index: int, cells: dict[str, str]) -> ParsedTransaction:
    """A property's row. Its amount is what it moves in the cash a manager holds for the owner or,
    paid or received directly (`outside_cash`), what the owner paid or got; money put in is
    positive, as any deposit."""
    day, currency = _day_and_currency(index, cells)
    action = (cells.get("action") or "").lower()
    if action not in PROPERTY_ACTIONS:
        raise ParseError(f"row {index}: unknown action {action!r} for a property (one of "
                         f"{', '.join(PROPERTY_ACTIONS)})")  # fmt: skip
    item = PropertyItem(action)
    if used := [c for c in COLUMNS if c not in PROPERTY_COLUMNS and cells.get(c)]:
        raise ParseError(f"row {index}: a property's row has no {used[0]}")
    through, only = (cells.get("through") or "").lower(), ONLY_THROUGH.get(item)
    raw: dict[str, JSONValue] = {k: v for k, v in cells.items() if v}
    if item is PropertyItem.PURCHASE_PAYMENT:  # the owner paid it, or the mortgage did
        if through not in ("", OWNER, MORTGAGE):
            raise ParseError(f"row {index}: a {action} row is paid by the owner ({OWNER!r}) or "
                             f"the mortgage ({MORTGAGE!r})")  # fmt: skip
        raw["paid_by"] = (PaidBy.MORTGAGE if through == MORTGAGE else PaidBy.OWNER).value
        through = OWNER
    if through not in (OWNER, MANAGER) and not (only and not through):
        raise ParseError(f"row {index}: 'through' must say whether the money went through a "
                         f"property manager ({MANAGER!r}) or straight to or from you "
                         f"({OWNER!r})")  # fmt: skip
    if only and through not in ("", only):
        raise ParseError(f"row {index}: a {action} row only goes through the {only}")
    direct = (through or only) == OWNER
    amount = _amount(cells, "amount", index)
    if not amount:
        raise ParseError(f"row {index}: a {action} row needs an amount")
    kind = PROPERTY_ACTIONS[item]
    if item is PropertyItem.IMPROVEMENT and not direct:
        kind = TransactionType.INTERNAL_TRANSFER  # the manager's cash became a part of the property
    into = item in COMES_IN or kind is TransactionType.CASH_DEPOSIT
    signed = amount if into else -amount
    said = [text for text in (cells.get("note"), cells.get("source")) if text]
    return ParsedTransaction(
        file_row_index=index,
        value_date=day,
        raw_action=f"{HISTORY_ACTION}{action}",
        raw_description=" · ".join(said) or None,
        currency=currency,
        amount_ccy=signed,
        amount_ils=signed if currency == "ILS" else None,
        raw=raw,
        type=kind,
        property_item=item,
        outside_cash=direct and kind is not TransactionType.CASH_DEPOSIT,
    )


def transaction_row(index: int, cells: dict[str, str], prefix: str) -> ParsedTransaction:
    day, currency = _day_and_currency(index, cells)
    action = (cells.get("action") or "").lower()
    if action not in ACTIONS:
        raise ParseError(f"row {index}: unknown action {action!r} (one of {', '.join(ACTIONS)})")
    key = cells.get("security") or None
    if key and key.isdigit():
        key = security_number(key)  # a TASE number, written as the official parsers write it
    elif key:
        key = key.upper()  # a symbol
    if action in WITH_SECURITY and not key:
        raise ParseError(f"row {index}: a {action} needs a security")
    quantity = _amount(cells, "quantity", index)
    price = number(cells.get("price") or None)
    if price is not None and price <= 0:
        raise ParseError(f"row {index}: price must be positive")
    amount = _amount(cells, "amount", index)
    fee, tax = _amount(cells, "fee", index), _amount(cells, "tax", index)
    if action in ("fee", "tax") and (fee or tax):
        raise ParseError(f"row {index}: a {action} row's amount is the {action} itself; "
                         "leave its fee and tax columns empty")  # fmt: skip
    if action in TRADES:
        if not quantity or price is None:
            raise ParseError(f"row {index}: a {action} needs a quantity and a price")
        gross = quantity * price
        if amount and not roughly_equal(amount, gross):
            raise ParseError(
                f"row {index}: amount isn't quantity x price", gap=Gap(gross - amount, currency)
            )
        amount = amount or gross
    elif action in WITH_SECURITY:
        if not quantity:
            raise ParseError(f"row {index}: a {action} needs a quantity")
    elif not amount:
        raise ParseError(f"row {index}: a {action} needs an amount")
    # Fees and taxes are always paid from the row's cash, so `amount_ccy` (net) includes them,
    # as in every parser: costs and the pre-tax/gross views add them back.
    costs = fee + tax
    signed = {
        "buy": -amount,
        "sell": amount,
        "deposit": amount,
        "withdrawal": -amount,
        "transfer_in": ZERO,
        "transfer_out": ZERO,
        "dividend": amount,
        "interest": amount,
        "fee": -amount,
        "tax": -amount,
        "conversion_out": -amount,
        "conversion_in": amount,
    }[action] - costs
    units = -quantity if action in ("sell", "transfer_out") else quantity
    security = None
    if key:
        unit = PriceUnit.AGOROT if key.isdigit() and currency == "ILS" else PriceUnit.MAJOR
        security = SecurityRef(key=key, currency=currency, price_unit=unit, kind=SecurityKind.ETF,
                               name=cells.get("name") or None)  # fmt: skip
    raw: dict[str, JSONValue] = {k: v for k, v in cells.items() if v}
    return ParsedTransaction(
        file_row_index=index,
        value_date=day,
        raw_action=f"{prefix}{action}",
        raw_description=cells.get("note") or None,
        currency=currency,
        amount_ccy=signed,
        amount_ils=signed if currency == "ILS" else None,
        raw=raw,
        security=security,
        quantity=units if security and action in WITH_SECURITY else None,
        price=price if security else None,
        price_unit=PriceUnit.MAJOR if security and price is not None else None,
        commission=fee,
        tax_il=tax,
        type=ACTIONS[action],
    )
