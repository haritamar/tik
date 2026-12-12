"""What the demo's generators share: the demo's time, its price book and what they produce."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_EVEN
from decimal import Decimal as D
from typing import Protocol

from tik.db.enums import AccountKind
from tik.demo import standins
from tik.demo.catalog import Holding

CENT = D("0.01")
YEARS = 5
EMPLOYER = "חברה לדוגמה"


class Book(Protocol):
    """Prices (as traded on the day), rates and splits: the stored ones, or stand-ins."""

    def price(self, holding: Holding, day: date) -> D: ...

    def rate(self, currency: str, day: date) -> D: ...

    def split(self, holding: Holding, since: date, until: date) -> D:
        """What one unit held at the end of `since` has become on `until`."""
        ...


class Standins:
    """Invented prices and rates only: the same files on any computer."""

    def price(self, holding: Holding, day: date) -> D:
        return holding.standin(day)

    def rate(self, currency: str, day: date) -> D:
        return standins.rate(currency, day)

    def split(self, holding: Holding, since: date, until: date) -> D:
        return D(1)


class Units:
    """How many units of each holding an account has, and what they cost, through splits. Changes
    are made in date order."""

    def __init__(self, book: Book) -> None:
        self._book = book
        self._held: dict[Holding, tuple[date, D]] = {}
        self.cost: dict[Holding, D] = {}

    def on(self, holding: Holding, day: date) -> D:
        if holding not in self._held:
            return D(0)
        since, quantity = self._held[holding]
        return quantity * self._book.split(holding, since, day)

    def add(self, holding: Holding, day: date, quantity: D, cost: D) -> None:
        self._held[holding] = (day, self.on(holding, day) + quantity)
        self.cost[holding] = self.cost.get(holding, D(0)) + cost

    def remove(self, holding: Holding, day: date, quantity: D) -> None:
        held = self.on(holding, day)
        self._held[holding] = (day, held - quantity)
        self.cost[holding] -= self.cost[holding] * quantity / held

    def held(self, day: date) -> Iterator[tuple[Holding, D, D]]:
        """(holding, units, average cost per unit) of what is held on the day."""
        for holding in self._held:
            if quantity := self.on(holding, day):
                yield holding, quantity, self.cost[holding] / quantity


@dataclass(frozen=True)
class DemoAccount:
    key: str
    name: str
    kind: AccountKind | None = None  # None: what the institution's accounts are


@dataclass(frozen=True)
class DemoFile:
    name: str
    data: bytes
    account: str  # a DemoAccount's key
    period: tuple[date, date] | None = None  # when the file doesn't say
    as_of: date | None = None  # the same, for a holdings report


@dataclass(frozen=True)
class Arrival:
    """A security transfer between two of the accounts, which only the sender's reports show."""

    sender: str
    receiver: str
    holding: Holding
    quantity: D
    day: date


@dataclass
class Demo:
    accounts: list[DemoAccount] = field(default_factory=list)
    files: list[DemoFile] = field(default_factory=list)  # in the order they are imported
    fund_prices: bytes = b""  # the invented fund's Maya file, imported last
    # What is answered, as a user would. Left open: a transfer out of the bank that no account
    # received, and Spark's missing statements.
    arrivals: list[Arrival] = field(default_factory=list)
    quiet: list[str] = field(default_factory=list)  # accounts whose last empty days are confirmed
    closed: list[str] = field(default_factory=list)  # accounts that ended empty


def cents(value: D) -> D:
    return value.quantize(CENT, ROUND_HALF_EVEN)


def units(money: D, price: D) -> D:
    """Whole units `money` buys at `price`."""
    return (money / price).to_integral_value(ROUND_DOWN)


def add_months(day: date, months: int) -> date:
    """The first of the month `months` after `day`'s."""
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def trading_day(day: date) -> date:
    """The day, or the Monday after it: Monday to Thursday trades in Tel Aviv and abroad."""
    return day if day.weekday() < 4 else day + timedelta(days=7 - day.weekday())


def first_month(today: date) -> date:
    """The first day of the demo's history."""
    return add_months(today, 1 - 12 * YEARS)


@dataclass
class Clock:
    """The demo's time: its first day, its last, and the months between."""

    today: date

    @property
    def start(self) -> date:
        return first_month(self.today)

    def months(self, since: int = 0, until: date | None = None) -> Iterator[tuple[int, date]]:
        """(number, first day) of each month from the `since`-th to the last one's."""
        last = until or self.today
        n = since
        while (day := add_months(self.start, n)) <= last:
            yield n, day
            n += 1

    def in_month(self, month: date, day: int, until: date | None = None) -> date | None:
        """A trading day in the month, or None when it hasn't come yet."""
        found = trading_day(month.replace(day=day))
        return found if found <= (until or self.today) else None


def windows(start: date, end: date, months: int) -> Iterator[tuple[date, date]]:
    """`start` to `end` in periods of `months` months, the last one shorter."""
    while start <= end:
        last = min(add_months(start, months) - timedelta(days=1), end)
        yield start, last
        start = last + timedelta(days=1)


def calendar_years(start: date, end: date) -> Iterator[tuple[date, date]]:
    """`start` to `end` by calendar year, the first and last ones cut short."""
    for year in range(start.year, end.year + 1):
        yield max(start, date(year, 1, 1)), min(end, date(year, 12, 31))
