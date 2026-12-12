"""Kraken spot Ledgers export: a CSV, usually inside a zip.

Unique key: txid. `time` is UTC; value_date is that moment's date in Asia/Jerusalem. USD.HOLD is
USD cash; FEE rows are fee credits with no value and are skipped. spend + receive sharing a refid
become one CRYPTO_BUY. cash_model = inside, cash in USD.
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import ClassVar
from zoneinfo import ZoneInfo

from tik.db.enums import Institution, PriceUnit, ReportKind, SecurityKind
from tik.diagnostics import GridLocation, vocabulary
from tik.importers.base import (
    ZERO,
    JSONValue,
    ParsedTransaction,
    ParseError,
    ParseResult,
    ReportFile,
    SecurityRef,
    check_exponent,
    located,
)
from tik.notes import Note

HEADER = [
    "txid",
    "refid",
    "time",
    "type",
    "subtype",
    "aclass",
    "subclass",
    "asset",
    "wallet",
    "amount",
    "fee",
    "balance",
    "amountusd",
    "feeusd",
    "balanceusd",
    "feecurrency",
]
LOCAL_TZ = ZoneInfo("Asia/Jerusalem")
PRICE_STEP = Decimal("1E-12")
CASH_ASSETS = {"USD.HOLD": "USD", "USD": "USD", "ZUSD": "USD"}
FEE_ASSET = "FEE"
LEGACY_ASSETS = {"XXBT": "BTC", "XBT": "BTC", "XETH": "ETH", "ZUSD": "USD"}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
VOCABULARY: frozenset[str] = vocabulary(HEADER)
_PERIOD_IN_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})-(\d{4}-\d{2}-\d{2})")


def _asset(raw: str) -> str:
    return LEGACY_ASSETS.get(raw, raw)


def _decimal(value: str, what: str, txid: str) -> Decimal:
    try:
        found = Decimal(value) if value.strip() else ZERO
    except InvalidOperation as e:
        raise ParseError(f"{txid}: bad {what} {value!r}") from e
    check_exponent(found, value)
    return found


def _timestamp(value: str, txid: str) -> datetime:
    """Kraken times are UTC; an explicit offset, if ever present, is respected."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as e:
        raise ParseError(f"{txid}: bad time {value!r}") from e
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _check_row(row: dict[str, str]) -> None:
    """Assumptions every row must meet before its amounts can be trusted."""
    if not row["refid"].strip():
        raise ParseError(f"{row['txid']}: blank refid")
    fee_currency = row["feecurrency"].strip()
    if fee_currency and fee_currency != row["asset"]:
        raise ParseError(
            f"{row['txid']}: fee charged in {fee_currency}, not in the row's asset;"
            " not supported yet"
        )


def _crypto(asset: str) -> SecurityRef:
    return SecurityRef(
        key=asset,
        currency="USD",
        price_unit=PriceUnit.CRYPTO,
        symbol=asset,
        kind=SecurityKind.CRYPTO,
    )


class KrakenLedgers:
    institution: ClassVar[Institution] = Institution.KRAKEN
    report_kind: ClassVar[ReportKind] = ReportKind.TRANSACTIONS
    version: ClassVar[str] = "kraken-ledgers-1"

    @staticmethod
    def _member(file: ReportFile) -> tuple[str, list[dict[str, str]], list[int]] | None:
        """The ledger's name, its rows and each row's raw index in the CSV (blank lines count)."""
        for name, content in file.csv_members:
            reader = csv.reader(io.StringIO(content))
            header = next(reader, None)
            if header is not None and [h.strip() for h in header] == HEADER:
                kept = [(raw, r) for raw, r in enumerate(reader, start=1) if any(r)]
                return (
                    name,
                    [dict(zip(HEADER, r, strict=False)) for _, r in kept],
                    [raw for raw, _ in kept],
                )
        return None

    def detect(self, file: ReportFile) -> float:
        return 1.0 if self._member(file) is not None else 0.0

    def parse(self, file: ReportFile) -> ParseResult:
        member = self._member(file)
        if member is None:
            raise ParseError("Kraken ledger CSV not found")
        name, rows, raw_index = member
        member_name = name if file.suffix == ".zip" else None

        def where(index: int) -> Callable[[], GridLocation]:
            """The CSV row of the row numbered `index` (1-based among the ledger's rows), built
            only when an error escapes."""
            return lambda: GridLocation(raw_index[index - 1], member=member_name)

        result = ParseResult(self.institution, self.report_kind, self.version)

        indexed = list(enumerate(rows, start=1))  # file row index, after the header
        by_ref: dict[str, list[tuple[int, dict[str, str]]]] = defaultdict(list)
        skipped_fee_rows = 0
        for index, row in indexed:
            if row["asset"] == FEE_ASSET:
                skipped_fee_rows += 1
                continue
            with located(where(index)):
                _check_row(row)
            by_ref[row["refid"]].append((index, row))
        if skipped_fee_rows:
            result.warnings.append(
                Note(
                    "fee_credit_rows_skipped",
                    f"{skipped_fee_rows} FEE-credit row(s) skipped (no value)",
                    count=skipped_fee_rows,
                )
            )

        for ref, group in by_ref.items():
            with located(where(group[0][0])):
                result.transactions.extend(self._group(ref, group, where))
        result.transactions.sort(
            key=lambda t: (t.ts_utc or datetime.min.replace(tzinfo=UTC), t.file_row_index)
        )
        if match := _PERIOD_IN_NAME.search(name):
            result.period_from = date.fromisoformat(match.group(1))
            result.period_to = date.fromisoformat(match.group(2))
        if result.transactions:
            result.as_of = max(t.value_date for t in result.transactions)
        return result

    def _group(
        self,
        ref: str,
        group: list[tuple[int, dict[str, str]]],
        where: Callable[[int], Callable[[], GridLocation]],
    ) -> list[ParsedTransaction]:
        """One refid's rows as transactions."""
        out: list[ParsedTransaction] = []
        types = sorted(r["type"] for _, r in group)
        if types == ["receive", "spend"]:
            return [self._crypto_buy(ref, group)]
        if any(t in ("spend", "receive") for t in types):
            raise ParseError(f"refid {ref}: spend/receive not paired one-to-one")
        if any(r["type"] == "earn" and r["subtype"] == "autoallocation" for _, r in group):
            net = sum((_decimal(r["amount"], "amount", r["txid"]) for _, r in group), ZERO)
            fees = [_decimal(r["fee"], "fee", r["txid"]) for _, r in group]
            if (
                len(group) != 2
                or len({r["asset"] for _, r in group}) != 1
                or not all(r["subtype"] == "autoallocation" for _, r in group)
                or net != 0
                or any(fees)
            ):
                raise ParseError(
                    f"refid {ref}: autoallocation must be one asset moved between two "
                    "wallets, netting to zero with no fee"
                )
        for index, row in group:
            with located(where(index)):
                out.append(self._single(index, row))
        return out

    def _single(self, index: int, row: dict[str, str]) -> ParsedTransaction:
        txid = row["txid"]
        ts = _timestamp(row["time"], txid)
        asset = _asset(row["asset"])
        amount = _decimal(row["amount"], "amount", txid)
        fee = _decimal(row["fee"], "fee", txid)
        cash_currency = CASH_ASSETS.get(row["asset"]) or CASH_ASSETS.get(asset)
        is_cash = cash_currency is not None
        return ParsedTransaction(
            file_row_index=index,
            value_date=ts.astimezone(LOCAL_TZ).date(),
            ts_utc=ts,
            raw_action=row["type"],
            raw_description=row["subtype"] or None,
            security=None if is_cash else _crypto(asset),
            quantity=None if is_cash else amount - fee,
            price_unit=None if is_cash else PriceUnit.CRYPTO,
            currency=cash_currency or "USD",
            # Net effect on cash: a deposit's gross amount less its fee; crypto rows move no cash.
            amount_ccy=amount - fee if is_cash else ZERO,
            commission=fee if is_cash else ZERO,
            external_id=txid,
            group_ref=row["refid"],
            raw=dict[str, JSONValue](row),
        )

    def _crypto_buy(self, ref: str, group: list[tuple[int, dict[str, str]]]) -> ParsedTransaction:
        (_, spend), (r_index, receive) = sorted(group, key=lambda g: g[1]["type"] != "spend")
        if spend["asset"] not in CASH_ASSETS:
            raise ParseError(f"refid {ref}: crypto-to-crypto trades are not supported yet")
        txid = receive["txid"]
        ts = _timestamp(receive["time"], txid)
        paid = abs(_decimal(spend["amount"], "amount", spend["txid"]))
        spend_fee = _decimal(spend["fee"], "fee", spend["txid"])
        received = _decimal(receive["amount"], "amount", txid) - _decimal(
            receive["fee"], "fee", txid
        )
        if received <= 0:
            raise ParseError(f"refid {ref}: nothing received")
        return ParsedTransaction(
            file_row_index=r_index,
            value_date=ts.astimezone(LOCAL_TZ).date(),
            ts_utc=ts,
            raw_action="receive",
            security=_crypto(_asset(receive["asset"])),
            quantity=received,
            # Derived and informational (cost and quantity are exact); the division may not
            # terminate, so round to the money type's 12 places.
            price=(paid / received).quantize(PRICE_STEP, ROUND_HALF_EVEN),
            price_unit=PriceUnit.CRYPTO,
            currency=CASH_ASSETS[spend["asset"]],
            amount_ccy=-(paid + spend_fee),
            commission=spend_fee,
            external_id=txid,
            group_ref=ref,
            raw={
                **{f"spend.{k}": v for k, v in spend.items()},
                **{f"receive.{k}": v for k, v in receive.items()},
            },
        )

    def finalize(self, result: ParseResult) -> None:
        return None
