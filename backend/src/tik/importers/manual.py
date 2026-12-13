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
"""

from __future__ import annotations

import csv
import io
from collections.abc import Callable
from decimal import Decimal
from typing import ClassVar

from tik.db.enums import (
    NOT_OFFERED,
    Institution,
    PriceUnit,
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

# The labels of the file's own header block, and its two kinds.
META_KEYS = ("institution", "account number", "covers", "kind")
KINDS = ("history", "correction")

VOCABULARY: frozenset[str] = vocabulary(
    [
        TITLE,
        *COLUMNS,
        *ACTIONS,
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


def _rows(file: ReportFile) -> list[list[str]]:
    members = file.csv_members
    if not members:
        return []
    return list(csv.reader(io.StringIO(members[0][1])))


def _first(row: list[str]) -> str:
    return (row[0] if row else "").strip().lower()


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

        def at(row: int | None) -> Callable[[], GridLocation | None]:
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
        for index, row in enumerate(rows[header_at + 1 :], start=header_at + 2):
            with located(at(index - 1)):  # `index` counts from 1: the row's raw index is one less
                if any(c.strip() for c in row[len(header) :]):
                    raise ParseError(f"row {index}: more cells than columns (quote numbers with "
                                     "commas, e.g. \"1,234\")")  # fmt: skip
                cells = dict(zip(header, (c.strip() for c in row), strict=False))
                if not any(cells.values()):
                    continue
                prefix = CORRECTION_ACTION if correction else HISTORY_ACTION
                result.transactions.append(_transaction(index, cells, prefix))
        if not result.transactions:
            raise ParseError("no movements")
        _check_conversions(result.transactions, lambda t_index: at(t_index - 1))
        with located(at(meta_at.get("covers"))):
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
        return result

    def finalize(self, result: ParseResult) -> None:
        return None


def _check_conversions(
    rows: list[ParsedTransaction], where: Callable[[int], Callable[[], GridLocation | None]]
) -> None:
    """A conversion is one currency out and another in on the same day, with no security: a lone
    leg would move cash without being a flow, as if gained or lost. `where` gives the location
    of a row by its `file_row_index`."""
    days: dict[object, tuple[set[str], set[str]]] = {}
    first: dict[object, int] = {}  # the day's first conversion row
    for t in rows:
        if t.type is not TransactionType.FX_CONVERSION:
            continue
        if t.security is not None:
            with located(where(t.file_row_index)):
                raise ParseError(f"row {t.file_row_index}: a conversion has no security")
        out, into = days.setdefault(t.value_date, (set(), set()))
        first.setdefault(t.value_date, t.file_row_index)
        (out if t.amount_ccy < 0 else into).add(t.currency)
    for day, (out, into) in days.items():
        if not out or not into or out & into:
            with located(where(first[day])):
                raise ParseError(f"{day}: a conversion needs a conversion_out and a conversion_in "
                                 "in two different currencies on the same day")  # fmt: skip


def _amount(cells: dict[str, str], name: str, index: int) -> Decimal:
    value = number(cells.get(name) or None)
    if value is not None and value < 0:
        raise ParseError(f"row {index}: {name} must be positive (the action gives the sign)")
    return value or ZERO


def _transaction(index: int, cells: dict[str, str], prefix: str) -> ParsedTransaction:
    day = dmy_date(cells.get("date") or None)
    if day is None:
        raise ParseError(f"row {index}: no date")
    action = (cells.get("action") or "").lower()
    if action not in ACTIONS:
        raise ParseError(f"row {index}: unknown action {action!r} (one of {', '.join(ACTIONS)})")
    currency = (cells.get("currency") or "").upper()
    if currency not in CURRENCIES:
        raise ParseError(f"row {index}: currency must be a 3-letter code: "
                         + ", ".join(sorted(CURRENCIES)))  # fmt: skip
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
