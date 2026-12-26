"""Money-weighted returns (XIRR), nominal and real. See docs/plan/10-analytics.md, "Analytics".

Rates are floats: they are ratios, not money, and pyxirr works in floats.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

import pyxirr

from tik.analytics.flows import Flow
from tik.analytics.market import Market

DAYS_PER_YEAR = 365


@dataclass(frozen=True)
class Return:
    """`rate` is annualized for a year or more; under a year it is the cumulative return for
    the period (`annualized` False), since annualizing a few weeks exaggerates."""

    rate: float | None  # None: no solution (e.g. no money in, or no change)
    annualized: bool
    days: int
    # The whole period's return, never annualized: TWR's chained growth - 1, XIRR's rate
    # compounded over its days.
    cumulative: float | None = None


def when_paid(flows: Iterable[Flow], start: date) -> list[Flow]:
    """The flows as the money moved, for the money-weighted return since the start: a cost of
    buying from before the purchase, which counts on the purchase day everywhere else, on the day
    it was paid and at its rate (#462). One from before the period's `start` stays as it counts."""
    return [
        f if f.paid is None or f.paid[0] < start else replace(f, day=f.paid[0], amount=f.paid[1])
        for f in flows
    ]


def _by_day(flows: Iterable[Flow]) -> dict[date, Decimal]:
    out: dict[date, Decimal] = defaultdict(Decimal)
    for f in flows:
        out[f.day] += f.amount
    return dict(sorted(out.items()))


def xirr(
    flows: Iterable[Flow], cumulative: bool = False, counted: Iterable[Flow] | None = None
) -> Return:
    """`cumulative`: the period's own return whatever its length (a calendar year's). `counted`:
    with `when_paid` flows, the same ones as they count. The period is theirs: a small payment long
    before a purchase says nothing of how long the rest was invested."""
    by_day = {d: a for d, a in _by_day(flows).items() if a}
    if not by_day:
        return Return(None, False, 0)
    span = by_day if counted is None else [f.day for f in counted if f.amount]
    days = (max(span) - min(span)).days
    try:
        rate = pyxirr.xirr(list(by_day), [float(a) for a in by_day.values()])
    except pyxirr.InvalidPaymentsError:
        rate = None  # all money in or all money out
    annualized = days >= DAYS_PER_YEAR and not cumulative
    if rate is None or rate != rate:  # pyxirr returns None or NaN without a solution
        return Return(None, annualized, days)
    total = (1 + rate) ** (days / DAYS_PER_YEAR) - 1
    if annualized:
        return Return(rate, True, days, total)
    return Return(total, False, days, total)


def deflate(flows: Iterable[Flow], market: Market, end: date) -> list[Flow]:
    """Each flow in shekels of `end`: amount * CPI(end) / CPI(its day). Nothing is nothing on any
    day, also one before the index starts (an account that opened empty then)."""
    return [
        Flow(f.day, f.amount * market.inflation(f.day, end), f.kind, f.account_id)
        if f.amount
        else f
        for f in flows
    ]


def real_xirr(
    flows: Iterable[Flow], market: Market, end: date, counted: Iterable[Flow] | None = None
) -> Return:
    return xirr(deflate(flows, market, end), counted=counted)
