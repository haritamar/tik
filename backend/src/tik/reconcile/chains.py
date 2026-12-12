"""Running-balance chains (Spark's `יתרה שקלית`, Kraken's per-asset `balance`).

Each row's balance must equal the previous balance plus its amount (minus its fee for Kraken).
Rows on the same day may be listed in an inconsistent order, so within a day the check searches
for an order that satisfies the chain. The chain also yields the balance before the first row,
which anchors opening cash (and, for Kraken, opening quantities).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import groupby


@dataclass(frozen=True)
class Step:
    day: date
    delta: Decimal  # the row's effect on the balance (amount, less any fee)
    balance: Decimal  # the balance after the row, as reported


@dataclass(frozen=True)
class ChainResult:
    ok: bool
    opening: Decimal | None  # balance before the first row
    closing: Decimal | None  # balance after the last row
    broken_on: date | None = None


_MAX_PERMUTATION_SEARCH = 8  # rows per day; beyond this, keep the given order only


def _order_day(start: Decimal, rows: list[Step]) -> list[Step] | None:
    """An order of the day's rows whose balances follow from `start`, or None."""
    if not rows:
        return []
    if len(rows) > _MAX_PERMUTATION_SEARCH:
        balance = start
        for r in rows:
            balance += r.delta
            if balance != r.balance:
                return None
        return rows
    for i, r in enumerate(rows):
        if start + r.delta == r.balance:
            rest = _order_day(r.balance, rows[:i] + rows[i + 1 :])
            if rest is not None:
                return [r, *rest]
    return None


def check_chain(steps: Sequence[Step]) -> ChainResult:
    """Steps in date order (any order within a day)."""
    if not steps:
        return ChainResult(True, None, None)
    days = [(d, list(rows)) for d, rows in groupby(steps, key=lambda s: s.day)]
    first_day_rows = days[0][1]
    for candidate in dict.fromkeys(r.balance - r.delta for r in first_day_rows):
        balance = candidate
        for _day, rows in days:
            ordered = _order_day(balance, rows)
            if ordered is None:
                break
            balance = ordered[-1].balance
        else:
            return ChainResult(True, candidate, balance)
    # Report where the most plausible start (the listed first row) breaks.
    balance = first_day_rows[0].balance - first_day_rows[0].delta
    for day, rows in days:
        ordered = _order_day(balance, rows)
        if ordered is None:
            return ChainResult(False, None, None, broken_on=day)
        balance = ordered[-1].balance
    return ChainResult(False, None, None, broken_on=days[0][0])  # pragma: no cover
