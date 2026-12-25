"""What a property's mortgage cost, by month where the bank's notices say so. See
docs/plan/10-analytics.md, "A mortgage's interest by month" (#30).

The yearly statement has the year's interest; a monthly notice has its month's, for the whole
mortgage. The statement always wins, and no month is ever filled with an estimate: with one month's
notice missing its interest is what is left of the year's, and with several what is left is one
amount for those months together, counted at the year's end. So are the year's indexation and fees,
which no notice gives. A year with no statement has the interest of the notices there are.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

from tik.analytics.loans import CENT, LoanOfYear, runs_before, year_end
from tik.importers.base import bank_account_key

ZERO = Decimal(0)
# What a year of notices may miss the statement by, each figure being rounded.
ROUNDING = Decimal("0.5")
PAID_ON = 15  # the day of a month its payment is dated (`importers/otsar_mortgage.py`)


class InterestBasis(StrEnum):
    NOTICE = "notice"
    WORKED_OUT = "worked_out"  # the statement's interest less the other months'
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class NoticeOfMonth:
    """A month's notices, of every bank account the mortgage is paid from."""

    interest: Decimal
    fees: Decimal
    # False: an account that has notices before and after has none of it (a year's statement that
    # they all add up to says that nothing is missing).
    whole: bool = True


def notices_by_month(
    stored: Iterable[tuple[str, date, Decimal, Decimal]],
) -> dict[date, NoticeOfMonth]:
    """The notices (bank account, month, interest, fees) added up by month. Of one account's two for
    a month, its number written in two ways, the later in `stored` counts."""
    by_account: dict[str, dict[date, tuple[Decimal, Decimal]]] = defaultdict(dict)
    for bank_account, month, interest, fees in stored:
        by_account[bank_account_key(bank_account)][month] = (interest, fees)
    out = {}
    for month in sorted({m for of in by_account.values() for m in of}):
        found = [of[month] for of in by_account.values() if month in of]
        out[month] = NoticeOfMonth(
            sum((i for i, _ in found), ZERO), sum((f for _, f in found), ZERO),
            # One that ends or starts here may be the mortgage moving to another account.
            all(month in of or not min(of) < month < max(of) for of in by_account.values()),
        )  # fmt: skip
    return out


@dataclass(frozen=True)
class LoanMonth:
    month: date  # its first day
    paid: Decimal | None  # None: no statement of its year
    interest: Decimal | None  # with the basis UNKNOWN: at least this much
    basis: InterestBasis


@dataclass(frozen=True)
class LoanYearCost:
    """A year of the mortgage, all loans together."""

    year: int
    statement: bool
    months: tuple[LoanMonth, ...]
    paid: Decimal | None  # by the statement; None without one, like the next three
    principal: Decimal | None  # with its indexation
    interest: Decimal  # the statement's, else the notices', without its indexation
    indexation: Decimal | None  # the interest's
    fees: Decimal  # the statement's, else the notices'
    rest: Decimal  # the part of `interest` no month has
    # What all the year's notices add up to beyond the statement, when that is more than rounding.
    difference: Decimal = ZERO

    @property
    def missing(self) -> list[date]:
        return [m.month for m in self.months if m.basis is not InterestBasis.NOTICE]


@dataclass(frozen=True)
class LoanCost:
    day: date
    interest: Decimal  # with its indexation
    fees: Decimal


def _index(month: date) -> int:
    return month.year * 12 + month.month - 1


def _month(index: int) -> date:
    return date(index // 12, index % 12 + 1, 1)


def last_due(today: date) -> date:
    """The last month whose notice is out: the bank sends it in the month after."""
    return _month(_index(today) - 2)


@dataclass(frozen=True)
class LoanInterest:
    statements: Mapping[int, Sequence[LoanOfYear]]
    notices: Mapping[date, NoticeOfMonth]
    running: tuple[date, date | None]  # the months the mortgage runs in; None: it still does
    # It ran, or may have, from this month of the property on, before the first statement or notice.
    ran_from: date | None = None
    start: date = date.min  # the property's first day: what was paid before it counts in nothing

    def _expected(self, year: int, through: date) -> list[date]:
        """The months of a year that have something to pay, up to `through`."""
        if year in self.statements:
            paid = {day.replace(day=1) for x in self.statements[year] for day in x.payments}
            return sorted(paid)
        first, last = self.running
        return [m for n in range(1, 13) if first <= (m := date(year, n, 1)) <= through
                and (last is None or m <= last)]  # fmt: skip

    def year(self, year: int, through: date) -> LoanYearCost:
        got = {m: n for m, n in self.notices.items() if m.year == year}
        expected = self._expected(year, through)
        loans = self.statements.get(year)
        if loans is not None:  # a month with a part of its notices is a missing one: what is left
            expected = sorted({*expected, *(m for m, n in got.items() if not n.whole)})
            said = sum((n.interest for n in got.values()), ZERO)
            left = sum((x.interest for x in loans), ZERO) - said
            # Unless every month has some and they come to the year's: nothing is missing then (the
            # mortgage moved to another bank account and back).
            if abs(left) > ROUNDING or any(m not in got for m in expected):
                got = {m: n for m, n in got.items() if n.whole}
        in_months = sum((n.interest for n in got.values()), ZERO)
        missing = [m for m in expected if m not in got]
        if loans is None:
            return LoanYearCost(
                year, False,
                tuple(LoanMonth(m, None, n.interest if (n := got.get(m)) else None,
                                InterestBasis.NOTICE if n and n.whole else InterestBasis.UNKNOWN)
                      for m in sorted({*expected, *got})),
                None, None, in_months, None, sum((n.fees for n in got.values()), ZERO), ZERO,
            )  # fmt: skip
        paid: dict[date, Decimal] = defaultdict(Decimal)
        for loan in loans:
            for day, amount in loan.payments.items():
                paid[day.replace(day=1)] += amount
        interest = sum((x.interest for x in loans), ZERO)
        rest = interest - in_months
        over = -rest if rest < -ROUNDING or (not missing and abs(rest) > ROUNDING) else ZERO
        derived = {missing[0]: rest} if len(missing) == 1 and rest >= 0 else {}

        def month(m: date) -> LoanMonth:
            if m in got:
                return LoanMonth(m, paid.get(m, ZERO), got[m].interest, InterestBasis.NOTICE)
            if m in derived:
                return LoanMonth(m, paid[m], derived[m], InterestBasis.WORKED_OUT)
            return LoanMonth(m, paid[m], None, InterestBasis.UNKNOWN)

        return LoanYearCost(
            year, True, tuple(month(m) for m in sorted({*expected, *got})),
            paid=sum(paid.values(), ZERO),
            principal=sum((x.repaid + x.repaid_indexation for x in loans), ZERO),
            interest=interest, indexation=sum((x.interest_indexation for x in loans), ZERO),
            fees=sum((x.fees for x in loans), ZERO), rest=ZERO if derived else rest,
            difference=over,
        )  # fmt: skip

    def years(self, through: date) -> list[LoanYearCost]:
        """Every year with a statement or a notice, or that a notice is missing of."""
        found = {*self.statements, *(m.year for m in self.notices)}
        first, last = self.running
        end = through if last is None else min(through, last)
        found |= {y for y in range(first.year, end.year + 1) if self._expected(y, through)}
        return [self.year(y, through) for y in sorted(found)]

    def missing(self, today: date) -> list[date]:
        """The months whose notice would add something: the property counts by then, it is out by
        today, and the month isn't worked out."""
        due = last_due(today)
        return [m.month for y in self.years(due) for m in y.months
                if m.basis is InterestBasis.UNKNOWN
                and self.start.replace(day=1) <= m.month <= due]  # fmt: skip

    def costs(self, year: int) -> list[LoanCost]:
        """What a year cost, by day: a month's interest with its payment, the rest at the end."""
        y = self.year(year, year_end(year))
        out = [LoanCost(m.month.replace(day=PAID_ON), m.interest, ZERO)
               for m in y.months if m.interest is not None]  # fmt: skip
        if y.statement:
            loans = [(x, x.paid_share(self.start)) for x in self.statements[year]]
            unknown = [m for m in y.months if m.interest is None]
            paid = sum((m.paid or ZERO for m in unknown), ZERO)
            counted = sum((m.paid or ZERO for m in unknown
                           if m.month.replace(day=PAID_ON) >= self.start), ZERO)  # fmt: skip
            rest = y.rest * counted / paid if paid else y.rest
            indexation = sum((x.interest_indexation * share for x, share in loans), ZERO)
            fees = sum((x.fees * share for x, share in loans), ZERO)
            end = LoanCost(year_end(year), (rest + indexation).quantize(CENT), fees.quantize(CENT))
            return [*out, end] if end.interest or end.fees else out
        by_month = [LoanCost(m.replace(day=PAID_ON), ZERO, n.fees)
                for m, n in sorted(self.notices.items()) if m.year == year and n.fees]  # fmt: skip
        return out + by_month

    def partial(self, first: date, last: date) -> bool:
        """Whether some of what the mortgage cost over these days isn't known, or is only known
        for a year that ends after them."""
        if self.ran_from is not None and first < self.running[0] and self.ran_from <= last:
            return True
        for year in range(first.year, last.year + 1):
            y = self.year(year, last)
            inside = [m for m in y.months if first <= m.month.replace(day=PAID_ON) <= last]
            if not y.statement:
                if any(m.basis is InterestBasis.UNKNOWN for m in inside):
                    return True
            elif inside and last < year_end(year):
                late = self.costs(year)[-1:]
                if any(c.day == year_end(year) and abs(c.interest) + c.fees > ROUNDING
                       for c in late):  # fmt: skip
                    return True
        return False


def interest_of(
    statements: Sequence[LoanOfYear], notices: Mapping[date, NoticeOfMonth], start: date,
    bought: bool, drawn: Sequence[date] = (),
) -> LoanInterest | None:  # fmt: skip
    """The mortgage's cost from the property's first day; None when nothing says any of it."""
    by_year: dict[int, list[LoanOfYear]] = defaultdict(list)
    for loan in statements:
        by_year[loan.year].append(loan)
    first_day = start.replace(day=1)
    if not by_year:
        if not notices:
            return None
        # With no statement nothing says when it began. A purchase's loan is first paid the month
        # after; a first notice later than that leaves months that may have cost something.
        known = max(first_day, min(notices))
        ran_before = _index(known) - _index(first_day) > int(bought)
        return LoanInterest({}, notices, (known, None), first_day if ran_before else None, start)
    earliest, latest = min(by_year), max(by_year)
    since = date(earliest, 1, 1)
    ran = first_day < since and runs_before(by_year[earliest], start, bought, drawn)
    owes = sum((x.owed for x in by_year[latest]), ZERO) > 0
    running = (max(since, first_day), None if owes else year_end(latest))
    return LoanInterest(by_year, notices, running, first_day if ran else None, start)
