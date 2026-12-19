"""Row fingerprints: stable identities that make re-imports idempotent. See
docs/plan/06-import-pipeline.md.

sha1(account_id | value_date | security_key | type | raw_action | round(quantity, 8) |
     round(amount_ccy, 2) | currency | occurrence), where occurrence counts rows identical in every
other field, in file order, so two identical buys on one day stay two rows. Kraken: the txid.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal

from tik.db.enums import PropertyItem
from tik.importers.base import ParsedTransaction

CASH_KEY = "CASH"
_Q8 = Decimal("1E-8")
_Q2 = Decimal("0.01")


@dataclass(frozen=True)
class RowIdentity:
    """The fields a fingerprint and the diff look at, for parsed and stored rows alike."""

    value_date: date
    security_key: str
    type: str
    raw_action: str
    quantity: Decimal | None
    amount_ccy: Decimal
    external_id: str | None = None
    currency: str = ""
    property_item: PropertyItem | None = None  # to show it; `raw_action` already tells it apart
    outside_cash: bool = False  # the same rent, now straight to the owner: another flow, so shown

    @classmethod
    def of(cls, row: ParsedTransaction) -> RowIdentity:
        return cls(
            value_date=row.value_date,
            security_key=row.security.key if row.security else CASH_KEY,
            type=row.type.value,
            raw_action=row.raw_action,
            quantity=row.quantity,
            amount_ccy=row.amount_ccy,
            external_id=row.external_id,
            currency=row.currency,
            property_item=row.property_item,
            outside_cash=row.outside_cash,
        )


def _q(value: Decimal | None, step: Decimal) -> str:
    return "" if value is None else format(value.quantize(step, ROUND_HALF_EVEN), "f")


def fingerprints(account_id: int, rows: Sequence[RowIdentity]) -> list[str]:
    seen: Counter[tuple[str, ...]] = Counter()
    out = []
    for row in rows:
        if row.external_id:
            out.append(row.external_id)
            continue
        base = (
            str(account_id),
            row.value_date.isoformat(),
            row.security_key,
            row.type,
            row.raw_action,
            _q(row.quantity, _Q8),
            _q(row.amount_ccy, _Q2),
            row.currency,
        )
        occurrence = seen[base]
        seen[base] += 1
        out.append(hashlib.sha1("|".join((*base, str(occurrence))).encode()).hexdigest())
    return out
