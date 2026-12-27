"""What a property is worth on a day: always an estimate, and where it came from. See
docs/plan/10-analytics.md, "A property's value" (#27).

1. A value the user entered for a day counts on that day.
2. After it, the last one is carried by the property's house-price index: value x index(day) /
   index(the value's day), where index(day) is the latest figure dated on or before the day.
3. Where there is no index, the value stays flat.
4. A renovation (a row of the kind `improvement`) raises the value by the same amount on its day.
5. A value tried without saving it (`trying`, #514) replaces any other of its day.

Rent a manager holds until it is paid out is cash of the account beside this value (`cash_moved`),
and a mortgage is owed against it (`tik.analytics.loans`).

All amounts are in the property's own currency.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from tik.analytics.loan_interest import LoanInterest, interest_of, notices_by_month
from tik.analytics.loans import Mortgage, load_statements, mortgage_of
from tik.db.enums import Occupancy, PaidBy, PropertyItem, PropertyValueKind, TransactionType
from tik.db.models import (
    Account,
    HouseIndexPoint,
    Import,
    LoanNotice,
    Property,
    PropertyValue,
    Transaction,
)
from tik.importers.base import PREPARED_MORTGAGE
from tik.marketdata.house_index import ISRAELI, NATIONAL, Points

if TYPE_CHECKING:
    from tik.analytics.flows import AccountData
    from tik.importers.base import ParsedTransaction

ZERO = Decimal(0)
CENT = Decimal("0.01")

# Which of two values entered for one day counts: the price paid, then the closest look at the
# property, down to a tax assessment, which follows its own rules.
ORDER = (
    PropertyValueKind.PURCHASE,
    PropertyValueKind.APPRAISAL,
    PropertyValueKind.COMPARABLE_SALES,
    PropertyValueKind.KNOWN_VALUE,
    PropertyValueKind.TAX_ASSESSMENT,
)

# Money put into the property itself, or paid to its lender: it never passes through the cash a
# manager holds.
INTO_PROPERTY = {
    PropertyItem.IMPROVEMENT, PropertyItem.PURCHASE_COSTS, PropertyItem.MORTGAGE_PAYMENT,
    PropertyItem.PURCHASE_PAYMENT,
}  # fmt: skip

# The range beside the value: a fixed band, as neither publisher gives one home's spread around
# its index. It widens with each whole year since the last entered value.
BAND = Decimal("0.05")
BAND_PER_YEAR = Decimal("0.01")
BAND_PER_YEAR_FLAT = Decimal("0.03")  # nothing follows the market
BAND_MOST = Decimal("0.25")


class ValueBasis(StrEnum):
    """What a day's value rests on."""

    ENTERED = "entered"  # a value the user entered for that day
    DISTRICT_INDEX = "district_index"  # carried by the index of an Israeli district
    NATIONAL_INDEX = "national_index"  # by Israel's national index, where a district has none
    AREA_INDEX = "area_index"  # by the index of an American metropolitan area
    AWAITING_INDEX = "awaiting_index"  # held as it was until the refresh fetches its index
    FLAT = "flat"  # held as it was: there is no index, or none yet on that day


@dataclass(frozen=True)
class Entered:
    day: date
    amount: Decimal
    kind: PropertyValueKind
    month_only: bool = False
    low: Decimal | None = None  # its own range, of an estimate from sales
    high: Decimal | None = None

    def bands(self) -> tuple[Decimal, Decimal]:
        """How far below and above it the range goes on its day, as shares of it."""
        if self.low is None or self.high is None or not self.low <= self.amount <= self.high:
            # Not around the amount: the release before ranges changed the amount alone.
            return BAND, BAND
        return 1 - self.low / self.amount, self.high / self.amount - 1


@dataclass(frozen=True)
class Figure:
    """One figure of the index that carries the value."""

    day: date
    value: Decimal
    basis: ValueBasis


@dataclass(frozen=True)
class Estimate:
    """A property's value on a day, in its own currency, and what it rests on."""

    day: date
    value: Decimal
    low: Decimal
    high: Decimal
    basis: ValueBasis
    index_day: date | None  # the index figure's day, where one carries the value
    checked: Entered  # the last value the user entered


def index_figures(series: str | None, stored: Mapping[str, Points]) -> list[Figure]:
    """The index of a property as one list. A district's series continues the national one, which
    carries the value before the district's first figure and where the district has none. The two
    meet there: CBS starts each district at the national figure of that month, and should it ever
    publish them in two bases, the national ones are scaled to meet it."""
    if series is None:
        return []
    own = sorted(stored.get(series, {}).items())
    if series not in ISRAELI:
        return [Figure(d, v, ValueBasis.AREA_INDEX) for d, v in own]
    national = sorted(stored.get(NATIONAL, {}).items())
    if series == NATIONAL or not own:
        return [Figure(d, v, ValueBasis.NATIONAL_INDEX) for d, v in national]
    first, at_first = own[0]
    meets = [v for d, v in national if d <= first]
    scale = at_first / meets[-1] if meets else Decimal(1)
    return [Figure(d, v * scale, ValueBasis.NATIONAL_INDEX) for d, v in national if d < first] + [
        Figure(d, v, ValueBasis.DISTRICT_INDEX) for d, v in own
    ]


@dataclass(frozen=True)
class _Step:
    """From `day` on, until the next one."""

    day: date
    value: Decimal
    figure: Figure | None  # the index figure in force
    checked: Entered


@dataclass(frozen=True)
class Payment:
    """A payment of the price (#397): until the price is paid in full, the rest is owed to the
    seller."""

    day: date
    amount: Decimal
    by_mortgage: bool  # its loan was paid out to the seller that day


@dataclass(frozen=True)
class Home:
    """A property's dated values, its index and its renovations, worked out once into the days its
    value changes."""

    currency: str
    country: str
    lived_in: bool
    entered: tuple[Entered, ...]
    figures: tuple[Figure, ...] = ()
    renovations: Mapping[date, Decimal] = field(default_factory=dict)
    has_series: bool = False  # an index was chosen, whether or not its figures are stored
    mortgage: Mortgage | None = None  # from the bank's statements
    has_mortgage: bool = False  # the user says there is one
    interest: LoanInterest | None = None  # what its mortgage cost, from the statements and notices
    # The price paid in several payments; none: all of it on the purchase day, as owned outright.
    payments: tuple[Payment, ...] = ()
    # A value that is only tried (#514): it replaces any other of its day, the price too, which
    # stays what was paid.
    tried: Entered | None = None
    steps: tuple[_Step, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "steps", tuple(self._steps()))

    @property
    def start(self) -> date:
        """The first day it is known: the purchase, or without one its first value."""
        return first_day(self.entered)

    @property
    def has_purchase(self) -> bool:
        return any(e.kind is PropertyValueKind.PURCHASE for e in self.entered)

    @property
    def price(self) -> Decimal | None:
        return next((e.amount for e in self.entered if e.kind is PropertyValueKind.PURCHASE), None)

    @property
    def days(self) -> list[date]:
        """The days its value, or what is owed on it, may change."""
        owed = [] if self.mortgage is None else self.mortgage.days
        paid = [p.day for p in self.payments]
        return sorted({s.day for s in self.steps} | {day for day in (*owed, *paid)
                                                     if day >= self.start})  # fmt: skip

    def counts(self, payment: Payment) -> bool:
        """Whether a payment of the price is the owner's money. One the mortgage paid is the loan's,
        once a statement of it is in; before that the property counts as if it had none, so the
        payment counts as the owner's, like the rest of the price."""
        return not payment.by_mortgage or self.mortgage is None

    def _figure(self, day: date) -> Figure | None:
        n = bisect.bisect_right(self.figures, day, key=lambda f: f.day)
        return self.figures[n - 1] if n else None

    def _index(self, day: date) -> Decimal:
        """The index on a day; before its first figure there is none, so the value stays flat up
        to that figure and is carried from it."""
        found = self._figure(day) or (self.figures[0] if self.figures else None)
        return found.value if found else Decimal(1)

    def index_ratio(self, start: date, end: date) -> Decimal:
        """What the index multiplies a price of `start` by to bring it to `end`; 1 without one."""
        return self._index(end) / self._index(start)

    def _basis(self, figure: Figure | None) -> ValueBasis:
        if figure is not None:
            return figure.basis
        waits = self.has_series and not self.figures
        return ValueBasis.AWAITING_INDEX if waits else ValueBasis.FLAT

    def carried_by(self, day: date) -> tuple[ValueBasis, date | None]:
        """What carries a price to a day, and the day of the index figure, if one does."""
        figure = self._figure(day)
        return self._basis(figure), figure.day if figure else None

    def _steps(self) -> Iterable[_Step]:
        start = self.start
        counted: dict[date, Entered] = {}
        for e in sorted(self.entered, key=lambda e: ORDER.index(e.kind)):
            if e.day >= start:
                counted.setdefault(e.day, e)
        if self.tried is not None:
            counted[self.tried.day] = self.tried
        added = {day: amount for day, amount in self.renovations.items() if day >= start}
        moved = {f.day for f in self.figures if f.day > start}
        base_day, base, checked = start, ZERO, counted[start]
        for day in sorted({*counted, *added, *moved}):
            value = base * self._index(day) / self._index(base_day)
            entered = counted.get(day)
            if entered is not None:
                # A value entered for a day holds what was done by then; a purchase price never
                # does, nor a value tried in its place, so a renovation of that day comes on top.
                value, checked = entered.amount, entered
                if day == start and self.has_purchase:
                    value += added.get(day, ZERO)
            elif day in added:
                value += added[day]
            if entered is not None or day in added:
                base_day, base = day, value
            yield _Step(day, value, self._figure(day), checked)

    def _step(self, day: date) -> _Step | None:
        n = bisect.bisect_right(self.steps, day, key=lambda s: s.day)
        return self.steps[n - 1] if n else None

    def value(self, day: date) -> Decimal:
        """Its value at the end of a day, to the cent; 0 before its first day."""
        step = self._step(day)
        return ZERO if step is None else step.value.quantize(CENT)

    def on_mortgage(self, day: date) -> Decimal:
        """What is owed on its mortgage at the end of a day; 0 before its first day."""
        if self.mortgage is None or day < self.start:
            return ZERO
        return self.mortgage.owed(day)

    def to_seller(self, day: date) -> Decimal:
        """What of the price is still to pay at the end of a day, when it is paid in several
        payments; 0 without them, and before its first day. Never filled in by a guess: payments
        that come to less than the price leave the rest owed."""
        price = self.price
        if not self.payments or price is None or day < self.start:
            return ZERO
        return max(ZERO, price - sum((p.amount for p in self.payments if p.day <= day), ZERO))

    def owed(self, day: date) -> Decimal:
        """What is owed against it at the end of a day: on its mortgage, and of the price."""
        return self.on_mortgage(day) + self.to_seller(day)

    @property
    def loan_gap(self) -> Decimal | None:
        """What the mortgage's statement says it lent for the purchase, less what the payments
        marked as paid by it come to, when the two disagree (beyond the bank's rounding); None when
        they agree, or with no payment or no statement to compare."""
        mortgage = self.mortgage
        if not self.payments or mortgage is None or not self.has_purchase:
            return None
        if mortgage.gap:
            return mortgage.gap
        marked = any(p.by_mortgage for p in self.payments)
        # None marked: the loans for the purchase were paid out on its day, and no payment says so.
        return mortgage.for_purchase if not marked and mortgage.for_purchase else None

    def estimate(self, day: date) -> Estimate | None:
        """Its value on a day, with its range and what it rests on; None before its first day."""
        step = self._step(day)
        if step is None:
            return None
        value, checked, figure = self.value(day), step.checked, step.figure
        if checked.day == day:
            basis, figure = ValueBasis.ENTERED, None
        else:
            basis = self._basis(figure)
        years = day.year - checked.day.year - ((day.month, day.day)
                                               < (checked.day.month, checked.day.day))  # fmt: skip
        yearly = BAND_PER_YEAR_FLAT if figure is None else BAND_PER_YEAR
        # A range that starts wider than the most the years add up to stays as it is.
        below, above = (max(b, min(b + yearly * years, BAND_MOST)) for b in checked.bands())
        return Estimate(day, value, (value * (1 - below)).quantize(CENT),
                        (value * (1 + above)).quantize(CENT), basis,
                        figure.day if figure else None, checked)  # fmt: skip


@dataclass(frozen=True)
class PropertyEstimate:
    """One property of a scope and its estimate on the day asked for."""

    account_id: int
    currency: str
    lived_in: bool
    has_purchase: bool
    estimate: Estimate
    # On its mortgage, that day; None while that isn't known: the property then counts in nothing.
    owed: Decimal | None = ZERO
    mortgage: Mortgage | None = None
    # Where its figures start, when that is after its first day: what it owed before isn't known.
    mortgage_from: date | None = None
    # It has a mortgage and no statement of it is in: its figures are as if it had none.
    before_mortgage: bool = False
    # Of `owed`: what of the price is still to pay to the seller (#397).
    to_seller: Decimal = ZERO
    # The mortgage lent for the purchase other than the payments marked as paid by it say, and
    # what its statement says it lent for it (with a gap only).
    loan_gap: Decimal | None = None
    loan_lent: Decimal | None = None

    @classmethod
    def of(cls, account_id: int, home: Home, day: date) -> PropertyEstimate | None:
        found = home.estimate(day)
        if found is None:
            return None
        known = home.start if home.mortgage is None else home.mortgage.known_from
        return cls(account_id, home.currency, home.lived_in, home.has_purchase, found,
                   None if day < known else home.owed(day), home.mortgage,
                   known if known > home.start else None,
                   home.has_mortgage and home.mortgage is None,
                   home.to_seller(day), home.loan_gap,
                   None if home.loan_gap is None or home.mortgage is None
                   else home.mortgage.for_purchase)  # fmt: skip


def property_estimates(loaded: Iterable[AccountData], day: date) -> list[PropertyEstimate]:
    """The properties among the accounts, as they count on `day`."""
    return [
        e
        for d in loaded
        if d.home is not None and (e := PropertyEstimate.of(d.account.id, d.home, day)) is not None
    ]


def cash_moved(t: Transaction | ParsedTransaction) -> Decimal:
    """What a row of a property moves in the cash a manager holds for the owner: nothing when the
    owner paid or was paid directly, or put the money into the property itself or its loan."""
    direct = t.property_item in INTO_PROPERTY and t.type is TransactionType.CASH_DEPOSIT
    return ZERO if t.outside_cash or direct else t.amount_ccy


def paid_by_mortgage(t: Transaction | ParsedTransaction) -> bool:
    """Whether a row paying the price says the mortgage paid it (typed or a file's: its original
    row says so)."""
    raw = t.raw_json if isinstance(t, Transaction) else t.raw
    return (raw or {}).get("paid_by") == PaidBy.MORTGAGE.value


# Money put in for the purchase, which can be paid before its day (#458).
FOR_PURCHASE = frozenset({PropertyItem.PURCHASE_COSTS, PropertyItem.PURCHASE_PAYMENT})


# What the owner of a property in another currency can pay, or get back, in shekels (#466): its
# running costs, the income tax on its rent and the costs of buying. Never what sets its value or
# what is owed on its price, nor its rent.
IN_SHEKELS = frozenset({
    PropertyItem.MANAGEMENT_FEE, PropertyItem.REPAIR, PropertyItem.INSURANCE,
    PropertyItem.PROPERTY_TAX, PropertyItem.ACCOUNTING, PropertyItem.OTHER_COST,
    PropertyItem.INCOME_TAX, PropertyItem.INCOME_TAX_REFUND, PropertyItem.PURCHASE_COSTS,
})  # fmt: skip


def fits_currency(t: ParsedTransaction, currency: str) -> bool:
    """Whether a property whose amounts are in `currency` can have this row: one in that currency,
    or in shekels when the owner paid or was paid directly (a manager's cash is in one currency).
    The row keeps the shekels, and each figure converts them at the rate of their day."""
    if t.currency == currency:
        return True
    direct = t.outside_cash or t.property_item is PropertyItem.PURCHASE_COSTS
    return t.currency == "ILS" and direct and t.property_item in IN_SHEKELS


# In a counted copy's `raw_json`: the day it was paid. No stored row has it.
PAID_ON = "tik:paid_on"


def counted(t: Transaction, bought: date | None) -> Transaction:
    """The row as figures count it: a cost of buying or a payment of the price from before the
    purchase counts on the purchase day, where the property's history starts (#458). The stored
    row keeps the day it was paid: the one returned then is a copy, never added to the session,
    and `paid_on` says that day."""
    if bought is None or t.property_item not in FOR_PURCHASE or t.value_date >= bought:
        return t
    fields = {c.key: getattr(t, c.key) for c in inspect(Transaction).column_attrs}
    raw = (t.raw_json or {}) | {PAID_ON: t.value_date.isoformat()}
    return Transaction(**fields | {"value_date": bought, "raw_json": raw})


def paid_on(t: Transaction) -> date:
    """The day the money moved: the row's own, or for one `counted` later, the day it was paid, on
    which the money-weighted return since the start has it (#462)."""
    day = (t.raw_json or {}).get(PAID_ON)
    return t.value_date if day is None else date.fromisoformat(day)


def first_day(entered: Iterable[Entered | PropertyValue]) -> date:
    """The purchase, or without one the first value."""
    found = [(e.kind, e.day if isinstance(e, Entered) else e.date) for e in entered]
    bought = [day for kind, day in found if kind is PropertyValueKind.PURCHASE]
    return min(bought or [day for _, day in found])


TRIED = "tried_property_value"  # in a session's `info`: an account's id and the value


@contextmanager
def trying(session: Session, account_id: int, value: Entered) -> Iterator[None]:
    """Within it, this session reads the property as if it had `value`, on or after its first day
    (#514), so every figure of a trial is computed as the real ones are. Nothing is written, and
    `tik.api.figures_cache` neither serves nor stores a figure meanwhile."""
    session.info[TRIED] = (account_id, value)
    try:
        yield
    finally:
        del session.info[TRIED]


def missing_notices(session: Session, details: Property, today: date) -> list[date]:
    """The months whose mortgage notice tik suggests adding: not those the person said to stop
    suggesting."""
    home = load_home(session, session.get_one(Account, details.account_id))
    if home is None or home.interest is None:
        return []
    return suggested_notices(home.interest, details.notices_dismissed_to, today)


def suggested_notices(interest: LoanInterest, dismissed_to: date | None, today: date) -> list[date]:
    found = interest.missing(today)
    return [m for m in found if dismissed_to is None or m > dismissed_to]


def load_home(session: Session, account: Account, rows: Iterable[Transaction] = ()) -> Home | None:
    """The property an account is, with the renovations among its `rows`; None for any other
    account, and for a property with no value yet."""
    details = session.get(Property, account.id)
    if details is None:
        return None
    entered = tuple(
        Entered(v.date, v.amount, v.kind, v.month_only, v.low, v.high)
        for v in session.scalars(
            select(PropertyValue)
            .where(PropertyValue.account_id == account.id)
            .order_by(PropertyValue.date, PropertyValue.id)
        )
    )
    if not entered:
        return None
    stored: dict[str, Points] = defaultdict(dict)
    if details.index_series is not None:
        wanted = {details.index_series}
        if details.index_series in ISRAELI:
            wanted.add(NATIONAL)
        for p in session.scalars(select(HouseIndexPoint).where(HouseIndexPoint.series.in_(wanted))):
            stored[p.series][p.date] = p.value
    start, loans = first_day(entered), load_statements(session, account.id)
    bought = any(e.kind is PropertyValueKind.PURCHASE for e in entered)
    renovations: dict[date, Decimal] = defaultdict(Decimal)
    payments: list[Payment] = []
    for row in rows:
        t = counted(row, start if bought else None)
        if t.property_item is PropertyItem.IMPROVEMENT:
            renovations[t.value_date] += abs(t.amount_ccy)  # paid from a manager's cash: negative
        elif t.property_item is PropertyItem.PURCHASE_PAYMENT:
            payments.append(Payment(t.value_date, abs(t.amount_ccy), paid_by_mortgage(t)))
    payments.sort(key=lambda p: p.day)
    if not bought:
        payments = []  # a price paid needs a price
    paid_out = [(p.day, p.amount) for p in payments if p.by_mortgage]
    tried_for, tried = session.info.get(TRIED, (None, None))
    notices = notices_by_month(
        (n.bank_account, n.month, n.interest, n.fees)
        for n in session.scalars(
            select(LoanNotice)
            .join(Import, Import.id == LoanNotice.import_id)
            .where(LoanNotice.account_id == account.id)
            # The bank's own last: it counts, also beside a prepared one saved before the two
            # were known to be of one account.
            .order_by((Import.parser_version == PREPARED_MORTGAGE).desc(), LoanNotice.id)
        )
    )
    return Home(account.base_currency, details.country, details.occupancy is Occupancy.LIVED_IN,
                entered, tuple(index_figures(details.index_series, stored)),
                dict(renovations), details.index_series is not None,
                mortgage_of(loans, start, bought, paid_out), bool(details.has_mortgage),
                interest_of(loans, notices, start, bought, [day for day, _ in paid_out]),
                tuple(payments), tried if tried_for == account.id else None)  # fmt: skip


def _derived(
    account_id: int, home: Home, day: date, action: str, amount: Decimal,
    item: PropertyItem | None = None,
) -> Transaction:  # fmt: skip
    """Money in (+) or out (-) that no row says; never added to the session."""
    return Transaction(
        account_id=account_id, value_date=day, raw_action=action, currency=home.currency,
        type=TransactionType.CASH_WITHDRAWAL if amount < 0 else TransactionType.CASH_DEPOSIT,
        amount_ccy=amount, commission=ZERO, custody_fee=ZERO, tax_il=ZERO, tax_foreign=ZERO,
        raw_json={}, property_item=item,
    )  # fmt: skip


def first_value(home: Home) -> Decimal:
    """What its figures start from: the price paid, or without a purchase its value on its first
    day, less what a renovation of that day already says."""
    if home.price is not None:
        return home.price.quantize(CENT)
    return home.value(home.start) - home.renovations.get(home.start, ZERO)


def bought_in(account_id: int, home: Home) -> list[Transaction]:
    """The property's first value as money put in on its first day, so that its return starts
    there. What was owed then isn't in it: the loan paid that part, not the owner, and of a price
    paid in several payments, what is still to pay. A payment of that day, of the loan or of the
    price, and a cost of buying (typed ones too: `tik.reconcile.typed_rows`), is a row of its own,
    so it comes after."""
    day = home.start
    owed = ZERO if home.mortgage is None else home.mortgage.owed_before_payments(day)
    paid = sum((p.amount for p in home.payments if p.day == day and home.counts(p)), ZERO)
    put_in = first_value(home) - owed - home.to_seller(day) - paid
    return [_derived(account_id, home, day, "first value", put_in)]


def loan_moves(account_id: int, home: Home) -> list[Transaction]:
    """Money borrowed against the property later, as paid to its owner, and repaid besides the
    listed payments, as paid by them. A loan that only replaced another comes to nothing."""
    moves = () if home.mortgage is None else home.mortgage.moves
    return [_derived(account_id, home, day, "loan", -amount) for day, amount in moves]
