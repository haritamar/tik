"""Consumer price index: the CBS series, base chaining and indexation. See
docs/plan/08-market-data.md, "Consumer price index".

CBS publishes each month in the base in force at the time ("2022 ממוצע" = the 2022 average is
100, used for 2023-2024). To compare months across bases, values are chained to the latest
base: the link from base B to the next base N is N's yearly average in base B, rounded to one
decimal (half to even: the 2002 average, exactly 106.85, links as 1.068), over 100. This
reproduces the official calculator to the agora.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import Any

from tik.text import normalize_text

CPI_CODE = 120010  # general CPI
SERIES_URL = (
    "https://api.cbs.gov.il/index/data/price?id={code}&format=json&download=false"
    "&startPeriod={start}&endPeriod={end}&PageSize=1000&Page={page}"
)
FIRST_PERIOD = "1985-01"  # a property in Israel can start in 1986 (`tik.properties.EARLIEST`)
PUBLISHED_AFTER_DAY = 15  # a month's index is known from the 16th of the next month


class CpiError(RuntimeError):
    pass


class Convention(StrEnum):
    KNOWN = "known"  # the latest index published by the day (default)
    PERIOD = "period"  # the index of the day's own month


@dataclass(frozen=True)
class CpiPoint:
    period: str  # YYYY-MM
    value: Decimal
    base: str  # the base year, e.g. "2022" for "2022 ממוצע"


def period_of(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def shift(period: str, months: int) -> str:
    year, month = map(int, period.split("-"))
    index = year * 12 + month - 1 + months
    return period_of(index // 12, index % 12 + 1)


def series_url(start: str, end: str, page: int = 1) -> str:
    """The CBS URL for periods start..end (YYYY-MM); CBS takes MM-YYYY."""

    def mm_yyyy(period: str) -> str:
        year, month = period.split("-")
        return f"{month}-{year}"

    return SERIES_URL.format(code=CPI_CODE, start=mm_yyyy(start), end=mm_yyyy(end), page=page)


BASE_RE = re.compile(r"^(\d{4}) ממוצע$")


def parse_page(text: str) -> tuple[list[CpiPoint], int]:
    """One page of the CBS series: its points and the last page number. A range with nothing
    published yet comes back as `"month": null`: no points."""
    try:
        data = json.loads(text, parse_float=Decimal)
        if data["month"] is None and int(data["paging"]["total_items"]) == 0:
            return [], 0
        (series,) = data["month"]
        if series["code"] != CPI_CODE:
            raise CpiError(f"expected CPI code {CPI_CODE}, got {series['code']}")
        last_page = int(data["paging"]["last_page"])
        points = []
        for row in series["date"]:
            base = BASE_RE.match(normalize_text(row["currBase"]["baseDesc"]))
            value = row["currBase"]["value"]
            if base is None or not isinstance(value, Decimal) or value <= 0:
                raise CpiError(f"unexpected CPI row for {row.get('year')}-{row.get('month')}")
            month = int(row["month"])
            if not 1 <= month <= 12:
                raise CpiError(f"unexpected CPI month {month}")
            points.append(CpiPoint(period_of(int(row["year"]), month), value, base.group(1)))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as e:
        raise CpiError(f"unexpected CBS response: {type(e).__name__}") from e
    return points, last_page


def known_period(day: date) -> str:
    """The latest month whose index is published by `day`, as the official calculator has it:
    the previous month's from the 16th, else the one before."""
    back = 1 if day.day > PUBLISHED_AFTER_DAY else 2
    return shift(period_of(day.year, day.month), -back)


def period_for(day: date, convention: Convention = Convention.KNOWN) -> str:
    if convention is Convention.KNOWN:
        return known_period(day)
    return period_of(day.year, day.month)


def _day(period: str, day: int) -> date:
    return date.fromisoformat(f"{period}-{day:02d}")


ONE_DECIMAL = Decimal("0.1")


class CpiSeries:
    """Stored CPI values, chained to the latest base."""

    def __init__(self, points: Iterable[CpiPoint]) -> None:
        self.points: dict[str, CpiPoint] = {}
        for p in points:
            if p.period in self.points and self.points[p.period] != p:
                raise CpiError(f"two different values for {p.period}")
            self.points[p.period] = p
        self.bases = sorted({p.base for p in self.points.values()})
        # links[n] converts base n's predecessor to base n
        self.links: dict[str, Decimal | None] = {}
        for previous, base in zip(self.bases, self.bases[1:], strict=False):
            months = [self.points.get(period_of(int(base), m)) for m in range(1, 13)]
            if all(p is not None and p.base == previous for p in months):
                average = sum((p.value for p in months if p is not None), Decimal(0)) / 12
                self.links[base] = average.quantize(ONE_DECIMAL, ROUND_HALF_EVEN) / 100
            else:
                self.links[base] = None  # the base year isn't stored in the old base

    @classmethod
    def from_rows(cls, rows: Iterable[Mapping[str, Any]]) -> CpiSeries:
        return cls(CpiPoint(r["period"], r["value"], r["base_period"]) for r in rows)

    def value(self, period: str) -> Decimal:
        """The month's index in the latest base."""
        point = self.points.get(period)
        if point is None:
            raise CpiError(f"no CPI stored for {period}")
        value = point.value
        for base in self.bases[self.bases.index(point.base) + 1 :]:
            link = self.links[base]
            if link is None:
                raise CpiError(f"can't chain {period} to later bases: {base} isn't stored")
            value /= link
        return value

    def ratio(self, start: date, end: date, convention: Convention = Convention.KNOWN) -> Decimal:
        """How much prices rose from `start` to `end`: multiply a `start` amount by this."""
        return self.value(period_for(end, convention)) / self.value(period_for(start, convention))

    def latest(self) -> str | None:
        return max(self.points, default=None)

    def covered(self, convention: Convention = Convention.KNOWN) -> tuple[date, date] | None:
        """The first and last days whose index is stored; None when nothing is."""
        if not self.points:
            return None
        first, last = min(self.points), max(self.points)
        if convention is Convention.KNOWN:  # from the 16th of the next month, for a month
            day = PUBLISHED_AFTER_DAY + 1
            begins, after = _day(shift(first, 1), day), _day(shift(last, 2), day)
        else:
            begins, after = _day(first, 1), _day(shift(last, 1), 1)
        return begins, after - timedelta(days=1)
