"""Stock splits: stored from Yahoo, undone at lookup, inferred from bonus rows, and the check of
Yahoo's prices against the portfolio's own. See docs/plan/08-market-data.md, "Prices" (splits).

Yahoo's closes are split-adjusted (a 1:100 split divides every earlier close by 100), while a
report's quantities and prices are as traded. A close is turned back to its as-traded price at
lookup, by the ratios of the splits after its day, so splits learned later fix old prices.
This module imports nothing from `prices` (which uses it).
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from tik.db.enums import PriceUnit, TransactionType

Split = tuple[date, Decimal]  # first day at the new terms, new units per old unit

MATCH_DAYS = 5  # a report books a bonus a few days from Yahoo's split date
MEDIAN_TOLERANCE = Decimal("0.10")  # closes vs the portfolio's prices, median over the common days
DAY_FACTOR = Decimal(2)  # a single day this far off, either way, fails


class SplitError(RuntimeError):
    pass


def split_factor(day: date, splits: Iterable[Split]) -> Decimal:
    """The product of the ratios of every split after `day`: a close adjusted for them times
    this is the as-traded price on `day`."""
    factor = Decimal(1)
    for when, ratio in splits:
        if when > day:
            factor *= ratio
    return factor


def parse_splits(series: object) -> dict[date, Decimal]:
    """Yahoo's split events (`Ticker.splits`: a series dated by the first day at the new terms,
    valued by the ratio, 100.0 for 1:100, 0.1 for a 10:1 reverse split) as exact ratios."""
    out: dict[date, Decimal] = {}
    for stamp, value in series.items():  # type: ignore[attr-defined]
        ratio = float(value)
        if ratio != ratio or ratio <= 0:  # NaN, or nonsense
            continue
        if ratio != 1:
            out[stamp.date()] = Decimal(f"{ratio:.7g}")
    return out


@dataclass(frozen=True)
class Bonus:
    """A zero-cost purchase that multiplied an account's holding: evidence of a split."""

    day: date
    ratio: Decimal


def bonus_events(
    rows: Iterable[tuple[date, TransactionType, Decimal | None, Decimal]],
    held: Decimal = Decimal(0),
) -> list[Bonus]:
    """From one account's rows of one security (day, type, signed quantity, amount): a BUY of
    nothing in cash that brings the holding to a whole multiple of at least 2 of what it was.
    `held`: the units held before the first row (an opening position)."""
    found: list[Bonus] = []
    for day, kind, quantity, amount in sorted(rows, key=lambda r: r[0]):
        if not quantity:
            continue
        if kind is TransactionType.BUY and amount == 0 and quantity > 0 and held > 0:
            ratio = (held + quantity) / held
            if ratio >= 2 and ratio == ratio.to_integral_value():
                found.append(Bonus(day, Decimal(int(ratio))))
        held += quantity
    return found


def unexplained(bonuses: Iterable[Bonus], known: Iterable[Split]) -> list[Bonus]:
    """The bonuses with no recorded split of the same ratio within a few days."""
    known = list(known)
    return [
        b for b in bonuses
        if not any(abs((when - b.day).days) <= MATCH_DAYS and ratio == b.ratio
                   for when, ratio in known)
    ]  # fmt: skip


def _major(price: Decimal, unit: PriceUnit) -> Decimal:
    return price / 100 if unit is PriceUnit.AGOROT else price


def check_against_own_prices(
    closes: Mapping[date, Decimal],
    close_unit: PriceUnit,
    splits: Sequence[Split],
    own: Iterable[tuple[date, Decimal, PriceUnit]],
) -> list[str]:
    """Raise when Yahoo's closes, as traded, disagree with the portfolio's own prices (trades and
    holdings reports: day, price, unit) on the days both exist: the median ratio more than 10%
    off. A missing split fails exactly this way. A single day 2x off either way with a fine
    median is a warning (an odd fill), returned for the caller to report."""
    ratios: list[tuple[date, Decimal]] = []
    for day, price, unit in own:
        close = closes.get(day)
        if close is None or price <= 0:
            continue
        traded = _major(close, close_unit) * split_factor(day, splits)
        ratios.append((day, traded / _major(price, unit)))
    if not ratios:
        return []
    median = statistics.median(r for _, r in ratios)
    if abs(median - 1) > MEDIAN_TOLERANCE:
        raise SplitError(
            f"its closes are off your own prices by a median {(median - 1) * 100:+.0f}% "
            "(a missing stock split?)"
        )
    return [
        f"its close on {day:%d/%m/%Y} is {ratio:.2f}x your own price that day"
        for day, ratio in sorted(ratios)
        if ratio >= DAY_FACTOR or ratio <= 1 / DAY_FACTOR
    ]
