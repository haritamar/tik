"""Stand-in market data for the demo portfolio: prices, exchange rates and an inflation index that
are invented, and used only where nothing is stored.

Each is a function of its name and the day alone, so any two builds agree on every day they share
and nothing needs storing: a stand-in is never written to the shared market data tables, where a
real portfolio would read it. `tik.demo.generate` prices a trade from them when no price is stored;
`tik.analytics.market` values the demo, and only the demo, with the rates and the index. Where
some market data is stored, the stand-in before it is scaled to meet its first value.

The shapes are made with floats (a trend, two slow waves and a little daily noise) and rounded to a
Decimal at once: they are invented numbers, never the result of a calculation on money.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

EPOCH = date(2025, 1, 1)
YEAR = 365.25


@dataclass(frozen=True)
class Shape:
    level: float  # on EPOCH
    growth: float  # a year, as a fraction
    swing: float  # how far the slow waves take it from its trend, as a fraction
    noise: float  # the same for one day


# Shekels per unit of a currency; one not listed moves around DEFAULT_RATE.
RATES = {"USD": Shape(3.65, 0.0, 0.05, 0.003), "EUR": Shape(3.95, 0.0, 0.05, 0.003)}
DEFAULT_RATE = Shape(4.0, 0.0, 0.05, 0.003)
CPI = Shape(100.0, 0.028, 0.002, 0.0)
RISK_FREE = {"ILS": Shape(3.5, 0.0, 0.3, 0.0), "USD": Shape(4.0, 0.0, 0.3, 0.0)}  # % a year


def _unit(*parts: object) -> float:
    """A number in [0, 1) that depends only on `parts`."""
    digest = hashlib.sha256("|".join(map(str, parts)).encode()).digest()
    return int.from_bytes(digest[:6], "big") / 2**48


def level(name: str, shape: Shape, day: date) -> float:
    """What `name` is worth on `day`."""
    years = (day - EPOCH).days / YEAR
    slow = math.sin(2 * math.pi * (years / 3.1 + _unit(name, "slow")))
    fast = math.sin(2 * math.pi * (years / 0.7 + _unit(name, "fast")))
    waves = shape.swing * (0.7 * slow + 0.3 * fast)
    noise = shape.noise * (2 * _unit(name, day.isoformat()) - 1)
    return float(shape.level * (1 + shape.growth) ** years * (1 + waves + noise))


def rounded(value: float, places: str) -> Decimal:
    return Decimal(str(value)).quantize(Decimal(places))


def rate(currency: str, day: date, first: tuple[date, Decimal] | None = None) -> Decimal:
    """Shekels per unit of `currency` on `day`; `first` is the first stored rate, if any."""
    shape = RATES.get(currency, DEFAULT_RATE)
    value = level(currency, shape, day)
    if first is not None:
        value *= float(first[1]) / level(currency, shape, first[0])
    return rounded(value, "0.0001")


def index(period: str) -> Decimal:
    """The consumer price index of a month (YYYY-MM)."""
    year, month = map(int, period.split("-"))
    return rounded(level("CPI", CPI, date(year, month, 15)), "0.1")


def index_before(stored: Mapping[str, Decimal], months: list[str]) -> dict[str, Decimal]:
    """The index for those of `months` that come before the first stored one (all of them when
    none is stored), scaled to meet it."""
    first = min(stored, default=None)
    scale = Decimal(1) if first is None else stored[first] / index(first)
    return {
        m: (index(m) * scale).quantize(Decimal("0.1")) for m in months if first is None or m < first
    }


def risk_free(currency: str, month: str) -> Decimal:
    """What money in the currency earned without risk in a month (YYYY-MM), in percent a year."""
    day = date.fromisoformat(f"{month}-01")
    return rounded(level(f"risk-free {currency}", RISK_FREE[currency], day), "0.01")
