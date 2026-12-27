"""What similar homes sold for, turned into an estimate of a property (docs/plan/10-analytics.md,
"Comparable sales"; #31).

Each sale's price is that of the share sold, so it is first brought to the whole home (price /
share), then to the estimate's day with the property's own index. The estimate is the median price
per m2 times the property's m2, and its range the 25th to the 75th percentile, at least as wide as
any entered value's: a few sales that happen to agree are no surer than an appraisal.

A check never drops or corrects a sale: it asks, and the person answers.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

from tik.analytics.property_value import BAND, Home, ValueBasis
from tik.land_parcel import same_home

CENT = Decimal("0.01")
# Shares are written rounded (a third is 0.333): those of one home add up to 1 within this.
ROUNDING = Decimal("0.01")
ENOUGH = 3  # with fewer sales there is no estimate

# A price per m2 this many times the middle one's, or its inverse, is asked about. So is a size
# this many times the property's, and a part this many times as dear as another of its home.
FAR = Decimal("1.5")
# A whole home for less than this, by currency, looks like a price per m2 typed as the price.
LEAST_PRICE = {"ILS": Decimal(200_000), "USD": Decimal(20_000)}


class SaleCheck(StrEnum):
    FUTURE = "future"
    OWN_HOME = "own_home"  # the property itself, sold earlier: maybe the person's own purchase
    PER_SQM = "per_sqm"  # the price looks like a price per m2
    SAME_SALE = "same_sale"
    SAME_HOME = "same_home"  # two parts of what looks like one home, counted as two sales
    FAR_ABOVE = "far_above"  # the others' price per m2
    FAR_BELOW = "far_below"  # also what a part of a home entered as a whole looks like
    UNEVEN = "uneven"  # its parts were sold at very different prices: one may not be a market's
    AREA = "area"  # its size is far from the property's
    PART = "part"  # only a share was sold: said, not asked
    VALUE = "value"  # the Tax Authority put it at another amount: said, not asked


SAID = {SaleCheck.PART, SaleCheck.VALUE}


@dataclass(frozen=True)
class Part:
    """One part of a home sold in parts, as a list of deals shows it."""

    price: Decimal
    share: Decimal


@dataclass(frozen=True)
class Sale:
    day: date
    area_sqm: Decimal
    price: Decimal  # of the share sold
    share: Decimal = Decimal(1)  # of the ownership, above 0 and up to 1
    rooms: Decimal | None = None
    floor: int | None = None
    note: str | None = None
    # Of a sale read from a file: the rows it was joined from, when they are more than one, and what
    # the Tax Authority put the share sold at. Neither counts in the estimate.
    parts: tuple[Part, ...] = ()
    sale_value: Decimal | None = None
    # Where it is in the land registry (`tik.land_parcel`), of a sale read from a file.
    land_parcel: str | None = None


@dataclass(frozen=True)
class Check:
    code: SaleCheck
    sale: int  # its place in the list, from 0
    other: int | None = None  # the earlier sale it looks the same as, or a part of
    # Uneven: the whole home's price by its cheapest part, and by its dearest.
    low: Decimal | None = None
    high: Decimal | None = None

    @property
    def asks(self) -> bool:
        return self.code not in SAID

    @property
    def key(self) -> str:
        return f"{self.code}:{self.sale}"


@dataclass(frozen=True)
class Brought:
    """A sale as it counts: the whole home, on the estimate's day."""

    whole: Decimal  # the whole home's price, on the day of the sale
    price: Decimal
    per_sqm: Decimal


@dataclass(frozen=True)
class Comparison:
    day: date
    basis: ValueBasis  # the index that brought the prices to the day, or why none did
    index_day: date | None
    sales: tuple[Brought, ...]
    checks: tuple[Check, ...]
    amount: Decimal | None  # None: too few sales
    low: Decimal | None
    high: Decimal | None


def percentile(values: Sequence[Decimal], share: Decimal) -> Decimal:
    """Between the two nearest values, in proportion; the median is the one of a half."""
    ordered = sorted(values)
    at = share * (len(ordered) - 1)
    n = int(at)
    above = ordered[min(n + 1, len(ordered) - 1)]
    return ordered[n] + (above - ordered[n]) * (at - n)


def _differ(a: object, b: object) -> bool:
    return a is not None and b is not None and a != b


def _same(a: Sale, b: Sale) -> bool:
    """The same day, area, price and share, and nothing said that tells them apart."""
    return (a.day, a.area_sqm, a.price, a.share) == (b.day, b.area_sqm, b.price, b.share) and not (
        _differ(a.rooms, b.rooms) or _differ(a.floor, b.floor)
    )


def _parts(a: Sale, b: Sale) -> bool:
    """Parts of one home, sold on one day, which a list of deals shows apart. Together they can't be
    more than all of it, but for rounding."""
    return (
        (a.day, a.area_sqm) == (b.day, b.area_sqm)
        and a.share < 1 and b.share < 1 and a.share + b.share <= 1 + ROUNDING
        and not (_differ(a.rooms, b.rooms) or _differ(a.floor, b.floor))
    )  # fmt: skip


def _uneven(sale: Sale) -> tuple[Decimal, Decimal] | None:
    """The lowest and the highest price of the whole home by its parts, where they are far apart."""
    by_part = [p.price / p.share for p in sale.parts]
    if not by_part or max(by_part) <= min(by_part) * FAR:
        return None
    return min(by_part).quantize(CENT), max(by_part).quantize(CENT)


def _checks(sales: Sequence[Sale], brought: Sequence[Brought], currency: str,
            area_sqm: Decimal, today: date, land_parcel: str | None) -> list[Check]:  # fmt: skip
    found: list[Check] = []
    least = LEAST_PRICE[currency]
    counted = [b.per_sqm for b in brought if b.whole >= least]
    middle = percentile(counted, Decimal("0.5")) if len(counted) >= ENOUGH else None
    for n, (sale, b) in enumerate(zip(sales, brought, strict=True)):
        if sale.day > today:
            found.append(Check(SaleCheck.FUTURE, n))
        if same_home(sale.land_parcel, land_parcel):
            found.append(Check(SaleCheck.OWN_HOME, n))
        part = next((m for m in range(n) if _parts(sales[m], sale)), None)
        twin = next((m for m in range(n) if _same(sales[m], sale)), None)
        if part is not None:
            found.append(Check(SaleCheck.SAME_HOME, n, part))
        elif twin is not None:
            found.append(Check(SaleCheck.SAME_SALE, n, twin))
        if b.whole < least:
            found.append(Check(SaleCheck.PER_SQM, n))
        elif middle is not None and b.per_sqm > middle * FAR:
            found.append(Check(SaleCheck.FAR_ABOVE, n))
        elif middle is not None and b.per_sqm * FAR < middle:
            found.append(Check(SaleCheck.FAR_BELOW, n))
        if uneven := _uneven(sale):
            found.append(Check(SaleCheck.UNEVEN, n, low=uneven[0], high=uneven[1]))
        if max(sale.area_sqm, area_sqm) > min(sale.area_sqm, area_sqm) * FAR:
            found.append(Check(SaleCheck.AREA, n))
        if sale.share < 1:
            found.append(Check(SaleCheck.PART, n))
        if sale.sale_value is not None and sale.sale_value != sale.price:
            found.append(Check(SaleCheck.VALUE, n))
    return found


def compare(home: Home, area_sqm: Decimal, sales: Sequence[Sale], day: date,
            today: date, land_parcel: str | None = None) -> Comparison:  # fmt: skip
    """What the sales say the property is worth on `day`. `land_parcel`, the property's own, changes
    no figure: a sale of the same home is asked about."""
    brought = []
    for sale in sales:
        whole = sale.price / sale.share
        price = whole * home.index_ratio(sale.day, day)
        brought.append(Brought(whole, price, price / sale.area_sqm))
    amount = low = high = None
    if len(sales) >= ENOUGH:
        low, amount, high = (
            (percentile([b.per_sqm for b in brought], Decimal(at)) * area_sqm).quantize(CENT)
            for at in ("0.25", "0.5", "0.75")
        )
        low = min(low, (amount * (1 - BAND)).quantize(CENT))
        high = max(high, (amount * (1 + BAND)).quantize(CENT))
    basis, index_day = home.carried_by(day)
    checks = _checks(sales, brought, home.currency, area_sqm, today, land_parcel)
    return Comparison(day, basis, index_day, tuple(brought), tuple(checks), amount, low, high)
