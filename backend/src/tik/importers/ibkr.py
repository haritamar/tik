"""Interactive Brokers: an Activity Flex Query report (XML), from the portal or `tik fetch ibkr`.

One file holds what other brokers split in two: the period's transactions (`Trades`,
`CashTransactions`) and the positions and cash at its end (`OpenPositions`, `CashReport`). It
imports as a transactions report that also records a holdings snapshot on its last day.

- **Period:** the statement's `fromDate`-`toDate`; every row is dated by its `reportDate`, the day
  IBKR books it, which always falls inside (a deposit's own `dateTime` can be days earlier).
  `AccountInformation`'s `dateOpened` is kept as the account's opening day: a young account's
  365-day report starts before it, and the account's history starts there instead.
- **Trades:** executions only. A stock or ETF trade is BUY or SELL by `buySell`; its cash effect
  is `proceeds + ibCommission` (= `netCash`), in the trade's currency. A currency trade (`CASH`,
  symbol `BASE.QUOTE`) becomes two FX_CONVERSION legs: `quantity` of the base in, `proceeds` of
  the quote out, linked by group_ref; its commission is charged in a third field's currency and
  goes on the leg in that currency.
- **Cash rows** keep their Flex `type` as raw_action (`Deposits/Withdrawals`), mapped by sign.
- **Checks:** one account per file; the sections tik needs are present (an absent section could
  hide rows); dates are `yyyyMMdd`; per currency, the rows add up to the cash report's change in
  cash; transfers, corporate actions, options and other asset classes fail loudly until
  their layout is known.

Identity: `transactionID` (stable across reports), so a later report's overlapping rows match.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import partial
from typing import ClassVar

from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException

from tik.db.enums import Institution, PriceUnit, ReportKind, SecurityKind
from tik.diagnostics import XmlLocation, vocabulary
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
    check_exponent,
    located,
)
from tik.notes import Note

ROOT = "FlexQueryResponse"
REQUIRED = ("Trades", "CashTransactions", "OpenPositions", "CashReport")
UNSUPPORTED = ("Transfers", "CorporateActions")  # rows here aren't read yet: fail loudly
STOCK, CURRENCY = "STK", "CASH"
CONVERSION = "currency conversion"
CENT = Decimal("0.01")
PRICE_TOLERANCE = Decimal("0.005")  # displayed prices are rounded: quantity x price within 0.5%
KINDS = {"ETF": SecurityKind.ETF, "COMMON": SecurityKind.STOCK}

# What the parser reads from the report, beyond ROOT, REQUIRED and UNSUPPORTED: element names, the
# attribute names of every row it reads (tests check each `get` and `_dec` name is listed) and
# the values it compares them with.
ELEMENTS = ("FlexStatements", "FlexStatement", "AccountInformation")
ATTRIBUTES = (
    "type", "accountId", "fromDate", "toDate", "dateOpened", "levelOfDetail", "assetCategory",
    "transactionID", "isin", "symbol", "currency", "description", "subCategory", "buySell",
    "quantity", "tradePrice", "proceeds", "ibCommission", "ibCommissionCurrency", "taxes",
    "netCash", "reportDate", "tradeDate", "settleDateTarget", "settleDate", "transactionType",
    "amount", "side", "position", "markPrice", "positionValue", "startingCash", "endingCash",
)  # fmt: skip
ENUM_VALUES = ("AF", "EXECUTION", "DETAIL", "SUMMARY", "Currency", "Long", "BUY", "SELL", *KINDS)
VOCABULARY: frozenset[str] = vocabulary(
    [
        ROOT, *REQUIRED, *UNSUPPORTED, STOCK, CURRENCY, CONVERSION,
        *ELEMENTS, *ATTRIBUTES, *ENUM_VALUES,
    ]
)  # fmt: skip


def _date(value: str | None, what: str) -> date:
    text = (value or "").strip()
    if len(text) < 8 or not text[:8].isdigit():
        raise ParseError(f"bad {what} {value!r}: set the Flex query's date format to yyyyMMdd")
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError as e:
        raise ParseError(f"bad {what} {value!r}") from e


def _dec(row: ET.Element, name: str) -> Decimal:
    value = (row.get(name) or "").strip()
    try:
        found = Decimal(value) if value else ZERO
    except InvalidOperation as e:
        raise ParseError(f"{row.tag} {row.get('transactionID')}: bad {name} {value!r}") from e
    check_exponent(found, value)
    return found


def _raw(row: ET.Element) -> dict[str, JSONValue]:
    return {k: v for k, v in row.attrib.items() if v != ""}


def _id(row: ET.Element) -> str:
    tid = (row.get("transactionID") or "").strip()
    if not tid:
        raise ParseError(f"{row.tag} without a transactionID")
    return tid


def _security(row: ET.Element) -> SecurityRef:
    isin = (row.get("isin") or "").strip()
    if not isin:
        raise ParseError(f"{row.tag} {row.get('symbol')!r} has no ISIN")
    return SecurityRef(
        key=isin,
        currency=row.get("currency") or None,
        currency_stated=True,
        price_unit=PriceUnit.MAJOR,
        name=row.get("description") or None,
        symbol=row.get("symbol") or None,
        isin=isin,
        kind=KINDS.get(row.get("subCategory") or "", SecurityKind.STOCK),
    )


class IbkrFlex:
    institution: ClassVar[Institution] = Institution.IBKR
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = "ibkr-flex-1"

    def detect(self, file: ReportFile) -> float:
        head = file.data[:512].lstrip(b"\xef\xbb\xbf \t\r\n")
        if head.startswith(b"<?xml"):
            head = head[head.find(b"?>") + 2 :].lstrip()
        return 1.0 if head.startswith(b"<" + ROOT.encode()) else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        try:
            root = DET.fromstring(file.data, forbid_dtd=True)
        except (ET.ParseError, DefusedXmlException) as e:
            raise ParseError(f"not a readable Flex report: {e}") from e
        if root.tag != ROOT or root.get("type") != "AF":
            raise ParseError("not an Activity Flex Query report")
        statements = root.findall("./FlexStatements/FlexStatement")
        if len(statements) != 1:
            raise ParseError(
                f"{len(statements)} accounts in one report: make the Flex query for one account"
            )
        st = statements[0]
        with located(partial(XmlLocation.of, root, st)):
            return self._statement(root, st)

    def _statement(self, root: ET.Element, st: ET.Element) -> ParseResult:
        missing = [s for s in REQUIRED + UNSUPPORTED if st.find(s) is None]
        if missing:
            raise ParseError("add these sections to the Flex query: " + ", ".join(missing))
        for section in UNSUPPORTED:
            if len(st.find(section)):  # type: ignore[arg-type]  # checked above
                raise ParseError(f"{section} rows aren't supported yet")
        result = ParseResult(self.institution, self.report_kind, self.version)
        result.external_account_no = st.get("accountId") or None
        info = st.find("AccountInformation")
        if info is not None and info.get("dateOpened"):
            with located(partial(XmlLocation.of, root, info)):
                result.opened = _date(info.get("dateOpened"), "dateOpened")
        result.period_from = _date(st.get("fromDate"), "fromDate")
        result.period_to = result.as_of = _date(st.get("toDate"), "toDate")

        skipped = 0
        index = 0
        elements: dict[int, ET.Element] = {}  # the row each file_row_index was read from
        for row in st.iterfind("./Trades/*"):
            if row.get("levelOfDetail") != "EXECUTION":
                skipped += 1
                continue
            index += 1
            elements[index] = row
            with located(partial(XmlLocation.of, root, row)):
                category = row.get("assetCategory")
                if category == STOCK:
                    result.transactions.append(self._trade(index, row))
                elif category == CURRENCY:
                    result.transactions.extend(self._conversion(index, row))
                else:
                    raise ParseError(f"trade {_id(row)}: {category} trades aren't supported yet")
        for row in st.iterfind("./CashTransactions/*"):
            if row.get("levelOfDetail") != "DETAIL":
                skipped += 1
                continue
            index += 1
            elements[index] = row
            with located(partial(XmlLocation.of, root, row)):
                result.transactions.append(self._cash(index, row))
        if skipped:
            result.warnings.append(
                Note(
                    "summary_rows_skipped",
                    f"{skipped} summary row(s) skipped (their details are read)",
                    count=skipped,
                )
            )
        for t in result.transactions:
            with located(partial(XmlLocation.of, root, elements[t.file_row_index])):
                if not result.period_from <= t.value_date <= result.period_to:
                    raise ParseError(f"row {t.external_id} is dated outside the report's period")
                if result.opened is not None and t.value_date < result.opened:
                    raise ParseError(f"row {t.external_id} is dated before the account opened")

        self._positions(root, st, result)
        self._cash_report(root, st, result)
        result.transactions.sort(key=lambda t: (t.value_date, t.file_row_index))
        return result

    def _trade(self, index: int, row: ET.Element) -> ParsedTransaction:
        tid = _id(row)
        side = row.get("buySell")
        quantity, price = _dec(row, "quantity"), _dec(row, "tradePrice")
        proceeds, commission = _dec(row, "proceeds"), _dec(row, "ibCommission")
        currency = row.get("currency") or ""
        if (side == "BUY") != (quantity > 0) or (side == "SELL") != (quantity < 0):
            raise ParseError(f"trade {tid}: side {side!r} doesn't match its quantity's sign")
        if (row.get("ibCommissionCurrency") or currency) != currency:
            raise ParseError(f"trade {tid}: commission in another currency isn't supported yet")
        if _dec(row, "taxes"):
            raise ParseError(f"trade {tid}: transaction taxes aren't supported yet")
        if _dec(row, "netCash") != proceeds + commission:
            raise ParseError(
                f"trade {tid}: net cash isn't proceeds + commission",
                gap=Gap(proceeds + commission - _dec(row, "netCash"), currency),
            )
        if abs(quantity * price + proceeds) > abs(proceeds) * PRICE_TOLERANCE:
            raise ParseError(
                f"trade {tid}: quantity x price doesn't match the proceeds",
                gap=Gap(-quantity * price - proceeds, currency),
            )
        return ParsedTransaction(
            file_row_index=index,
            value_date=_date(row.get("reportDate"), "reportDate"),
            trade_date=_date(row.get("tradeDate"), "tradeDate"),
            settle_date=_date(row.get("settleDateTarget"), "settleDateTarget"),
            raw_action=side or "",
            raw_description=row.get("transactionType") or None,
            security=_security(row),
            quantity=quantity,
            price=price,
            price_unit=PriceUnit.MAJOR,
            currency=currency,
            amount_ccy=proceeds + commission,
            amount_ils=proceeds + commission if currency == "ILS" else None,
            commission=-commission,
            external_id=f"ibkr-{tid}",
            raw=_raw(row),
        )

    def _conversion(self, index: int, row: ET.Element) -> list[ParsedTransaction]:
        tid = _id(row)
        base, _, quote = (row.get("symbol") or "").partition(".")
        quantity, price = _dec(row, "quantity"), _dec(row, "tradePrice")
        proceeds, commission = _dec(row, "proceeds"), _dec(row, "ibCommission")
        fee_currency = row.get("ibCommissionCurrency") or quote
        if len(base) != 3 or len(quote) != 3 or base == quote or row.get("currency") != quote:
            raise ParseError(f"conversion {tid}: symbol {row.get('symbol')!r} isn't BASE.QUOTE")
        if fee_currency not in (base, quote):
            raise ParseError(f"conversion {tid}: commission in a third currency isn't supported")
        if not quantity or quantity * proceeds > 0 or abs(quantity * price + proceeds) > CENT:
            raise ParseError(
                f"conversion {tid}: quantity x rate doesn't match the proceeds",
                gap=Gap(-quantity * price - proceeds, quote),
            )
        legs = []
        for currency, amount in ((quote, proceeds), (base, quantity)):
            fee = commission if currency == fee_currency else ZERO
            legs.append(
                ParsedTransaction(
                    file_row_index=index,
                    value_date=_date(row.get("reportDate"), "reportDate"),
                    trade_date=_date(row.get("tradeDate"), "tradeDate"),
                    settle_date=_date(row.get("settleDateTarget"), "settleDateTarget"),
                    raw_action=CONVERSION,
                    raw_description=row.get("symbol"),
                    currency=currency,
                    amount_ccy=amount + fee,
                    amount_ils=amount + fee if currency == "ILS" else None,
                    commission=-fee,
                    external_id=f"ibkr-{tid}-{currency}",
                    group_ref=f"ibkr-{tid}",
                    raw=_raw(row),
                )
            )
        return legs

    def _cash(self, index: int, row: ET.Element) -> ParsedTransaction:
        tid = _id(row)
        amount = _dec(row, "amount")
        currency = row.get("currency") or ""
        return ParsedTransaction(
            file_row_index=index,
            value_date=_date(row.get("reportDate"), "reportDate"),
            settle_date=_date(row.get("settleDate"), "settleDate")
            if row.get("settleDate")
            else None,
            raw_action=row.get("type") or "",
            raw_description=row.get("description") or None,
            security=_security(row) if row.get("isin") else None,
            currency=currency,
            amount_ccy=amount,
            amount_ils=amount if currency == "ILS" else None,
            external_id=f"ibkr-{tid}",
            raw=_raw(row),
        )

    def _positions(self, root: ET.Element, st: ET.Element, result: ParseResult) -> None:
        for i, row in enumerate(st.iterfind("./OpenPositions/*"), start=1):
            if row.get("levelOfDetail") != "SUMMARY":
                continue
            with located(partial(XmlLocation.of, root, row)):
                if row.get("assetCategory") != STOCK or row.get("side") != "Long":
                    raise ParseError(
                        f"position {row.get('symbol')!r}: only long stock and ETF positions are "
                        "supported yet"
                    )
                if _date(row.get("reportDate"), "reportDate") != result.as_of:
                    raise ParseError(f"position {row.get('symbol')!r} isn't dated the report's end")
                result.holdings.append(
                    ParsedHolding(
                        file_row_index=i,
                        security=_security(row),
                        quantity=_dec(row, "position"),
                        price=_dec(row, "markPrice"),
                        value_ccy=_dec(row, "positionValue"),
                        raw=_raw(row),
                    )
                )

    def _cash_report(self, root: ET.Element, st: ET.Element, result: ParseResult) -> None:
        """The closing cash per currency, after checking the rows add up to its change."""
        moved: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for t in result.transactions:
            moved[t.currency] += t.amount_ccy
        reported: set[str] = set()
        for row in st.iterfind("./CashReport/*"):
            if row.get("levelOfDetail") != "Currency":
                continue  # the base-currency summary
            with located(partial(XmlLocation.of, root, row)):
                currency = row.get("currency") or ""
                change = _dec(row, "endingCash") - _dec(row, "startingCash")
                if abs(moved[currency] - change) > CENT:
                    raise ParseError(
                        f"{currency}: the rows don't add up to the cash report's change in cash "
                        "(rows of a kind tik doesn't read yet?)",
                        # A row without a currency: a code `gap_band` reads as unknown.
                        gap=Gap(moved[currency] - change, currency or "unknown"),
                    )
                reported.add(currency)
                result.cash.append(ParsedCash(currency, _dec(row, "endingCash")))
        if unreported := sorted(c for c in moved if c not in reported):
            raise ParseError(f"no cash report for {', '.join(unreported)}")

    def finalize(self, result: ParseResult) -> None:
        return None
