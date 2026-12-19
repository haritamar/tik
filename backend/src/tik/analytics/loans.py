"""What is owed on a property's mortgage on a day, from the bank's yearly statements. See
docs/plan/10-analytics.md, "A property's mortgage" (#30).

A statement gives, per loan, the balance at the year's end, the year's payments, and what they were
made of. So at the end of a year the balance is the bank's. Within a year it falls with each
payment, by that payment's share of the year's whole change: worked out between two known balances,
never from an interest rate. After the last statement it stays as it was.

The loan's opening balance is the previous statement's. The first statement's is what was owed at
its end plus the principal repaid in it, which is exact for a loan without linkage. A linked loan's
indexation at that point isn't in the statement, so its balance is known from that year's end only.

All amounts are in the property's currency, what is owed as a positive number.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import PropertyItem
from tik.db.models import LoanYear, Transaction

ZERO = Decimal(0)
CENT = Decimal("0.01")
DAY = timedelta(days=1)
# A statement's principal can miss the previous one's by some shekels. Beyond this share of it,
# something was borrowed or repaid besides the payments listed.
CHAIN_TOLERANCE = Decimal("0.0005")


@dataclass(frozen=True)
class LoanOfYear:
    """One loan on one year's statement."""

    number: str
    year: int
    repaid: Decimal  # principal in the year's payments, without its indexation
    repaid_indexation: Decimal
    interest: Decimal  # with its indexation
    fees: Decimal  # other payments, early repayment fees, late interest
    owed_principal: Decimal  # at the year's end, without its indexation
    owed: Decimal  # at the year's end, all of it
    linked: bool
    repaid_early: bool = False  # it paid a fee for repaying early
    payments: Mapping[date, Decimal] = field(default_factory=dict)

    @property
    def first_month(self) -> int | None:
        return min((day.month for day in self.payments), default=None)

    def paid_share(self, start: date) -> Decimal:
        """The part of the year's payments from a day on: what came before the property's first
        day counts in nothing."""
        paid = sum(self.payments.values(), ZERO)
        if not paid:
            return Decimal(1)
        return sum((a for day, a in self.payments.items() if day >= start), ZERO) / paid

    @property
    def repaid_all(self) -> Decimal:
        return self.repaid + self.repaid_indexation

    @property
    def principal_before(self) -> Decimal:
        """The principal owed before the year's payments (or borrowed during it)."""
        return self.owed_principal + self.repaid


@dataclass(frozen=True)
class LoanCost:
    """What a year's payments cost besides the principal. Dated at the year's end: the statement
    doesn't say which month paid what."""

    day: date
    interest: Decimal
    fees: Decimal


@dataclass(frozen=True)
class Mortgage:
    """The loans of one property as one balance."""

    known_from: date  # the first day of the property whose opening balance is known
    opening: Decimal  # what was owed before the first step
    steps: tuple[tuple[date, Decimal], ...]  # what is owed from each day on
    # Money borrowed (+) or repaid (-) besides the payments, after the property's first day: it
    # went to the owner, or came from them.
    moves: tuple[tuple[date, Decimal], ...]
    lowered: Mapping[tuple[str, date], Decimal]  # by a loan's payment of a day, its balance
    costs: tuple[LoanCost, ...]
    as_of: date  # the last statement's balance day
    missing: tuple[int, ...]  # years without a statement between two that have one

    def owed(self, day: date) -> Decimal:
        """What is owed at the end of a day; before the first statement, what it opens with."""
        n = bisect.bisect_right(self.steps, day, key=lambda s: s[0])
        return self.steps[n - 1][1] if n else self.opening

    @property
    def days(self) -> list[date]:
        return [day for day, _ in self.steps]


def year_end(year: int) -> date:
    return date(year, 12, 31)


def _last_run(years: Iterable[int]) -> list[int]:
    """The years with a statement up to the last one, back to the first gap."""
    out: list[int] = []
    for year in sorted(set(years), reverse=True):
        if out and year != out[0] - 1:
            break
        out.insert(0, year)
    return out


def _drawn_on(loan: LoanOfYear) -> date:
    """About when a new loan was paid out: a month before its first payment. No statement gives
    the day."""
    month = (loan.first_month or 13) - 1
    return date(loan.year, month, 15) if month else date(loan.year, 1, 1)


def _move(
    day: date, amount: Decimal, changes: dict[date, Decimal], moves: dict[date, Decimal]
) -> None:
    if amount:
        changes[day] += amount
        moves[day] += amount


def _for_purchase(loan: LoanOfYear, start: date) -> bool:
    """Whether a loan on the first statement was taken to buy the property on `start`: its payments
    began in the purchase's year, not before its month, or up to three months after it."""
    first = loan.first_month or 12
    if start.year == loan.year:
        return first >= start.month
    return 0 < (loan.year - start.year) * 12 + first - start.month <= 3


def _opens_exactly(loan: LoanOfYear, start: date, bought: bool) -> bool:
    """Whether the first statement tells what was owed on a loan when its year began: the balance
    and the principal repaid. Not when it ended (what repaid it isn't in the payments), was repaid
    early in part, began that year for something else than the purchase (it may have replaced a
    loan of another bank), or was already running with indexation added by then."""
    if not loan.owed or loan.repaid_early:
        return False
    if bought and _for_purchase(loan, start):
        return True
    return loan.first_month == 1 and not loan.linked


def mortgage_of(statements: Sequence[LoanOfYear], start: date, bought: bool) -> Mortgage | None:
    """The balance over time. `start`: the property's first day; `bought`: it is its purchase, so
    that a loan first paid from that month on was taken for it."""
    if not statements:
        return None
    by_year: dict[int, list[LoanOfYear]] = defaultdict(list)
    for loan in statements:
        by_year[loan.year].append(loan)
    run = _last_run(by_year)
    changes: dict[date, Decimal] = defaultdict(Decimal)
    moves: dict[date, Decimal] = defaultdict(Decimal)
    lowered: dict[tuple[str, date], Decimal] = {}
    opening = ZERO
    known_from = max(start, date(run[0], 1, 1))

    def pay(loan: LoanOfYear, before: Decimal) -> None:
        """The year's change from `before` to its closing balance, over its payments."""
        paid = sum(loan.payments.values(), ZERO)
        left = before - loan.owed
        if not paid:
            changes[year_end(loan.year)] -= left
            return
        days = sorted(loan.payments)
        share = left / paid
        for day in days:
            part = left if day == days[-1] else (loan.payments[day] * share).quantize(CENT)
            changes[day] -= part
            lowered[loan.number, day] = part
            left -= part

    previous: dict[str, LoanOfYear] = {}
    for year in run:
        loans = by_year[year]
        if year == run[0]:
            known = all(_opens_exactly(loan, start, bought) for loan in loans)
            if not known:
                known_from = max(start, date(year + 1, 1, 1))
            elif bought and all(_for_purchase(loan, start) for loan in loans):
                known_from = start
            for loan in loans:
                before = loan.principal_before if known else loan.owed + loan.repaid_all
                if known and bought and _for_purchase(loan, start):
                    changes[start] += before  # paid to the seller
                else:
                    opening += before
                pay(loan, before)
        else:
            # New loans: the day each was paid out, and what of it repaid no other loan.
            fresh = sorted(
                (_drawn_on(loan), loan.number, loan.principal_before)
                for loan in loans if loan.number not in previous
            )  # fmt: skip
            left = [amount for _, _, amount in fresh]
            ended: list[tuple[date, Decimal]] = []  # last paid, and owed but not repaid by payments
            added = ZERO
            for loan in loans:
                if (old := previous.pop(loan.number, None)) is None:
                    pay(loan, loan.principal_before)
                    continue
                besides = loan.principal_before - old.owed_principal
                if abs(besides) <= old.owed_principal * CHAIN_TOLERANCE:
                    besides = ZERO
                elif not loan.owed:  # paid off: its indexation too
                    besides = min(ZERO, loan.repaid_all - old.owed)
                pay(loan, old.owed + besides)
                if besides < 0:
                    ended.append((max(loan.payments, default=date.min), -besides))
                added += max(besides, ZERO)
            ended += [(date.min, old.owed) for old in previous.values()]  # no longer listed
            # A loan still being paid wasn't replaced yet, so new loans paid out after its last
            # payment repay it first, the earliest first; then the others, the latest first.
            unpaid = ZERO
            for last_paid, amount in sorted(ended):
                after = [n for n, f in enumerate(fresh) if f[0] >= last_paid]
                for n in [*after, *reversed(range(len(fresh) - len(after)))]:
                    used = min(amount, left[n])
                    left[n] -= used
                    amount -= used
                unpaid += amount
            for (drawn, _, _), amount in zip(fresh, left, strict=True):
                _move(drawn, amount, changes, moves)
            day = fresh[0][0] if fresh else date(year, 6, 30)
            _move(day, added - unpaid, changes, moves)  # what no new loan repaid, the owner did
        previous = {loan.number: loan for loan in loans}

    steps, owed = [], opening
    for day in sorted(changes):
        owed += changes[day]
        steps.append((day, owed))
    costs = []
    for year, loans in sorted(by_year.items()):
        shares = [(x, x.paid_share(start)) for x in loans]
        costs.append(LoanCost(
            year_end(year), sum((x.interest * share for x, share in shares), ZERO).quantize(CENT),
            sum((x.fees * share for x, share in shares), ZERO).quantize(CENT),
        ))  # fmt: skip
    return Mortgage(
        known_from=known_from, opening=opening, steps=tuple(steps),
        moves=tuple((day, amount) for day, amount in sorted(moves.items()) if day > start),
        lowered=lowered, costs=tuple(costs), as_of=year_end(run[-1]),
        missing=tuple(y for y in range(min(by_year), max(by_year)) if y not in by_year),
    )  # fmt: skip


def loan_of(row: Transaction) -> str:
    """The loan a mortgage payment's row paid, as the statement's parser wrote it."""
    return str((row.raw_json or {}).get("loan"))


def load_mortgage(session: Session, account_id: int, start: date, bought: bool) -> Mortgage | None:
    """The mortgage of a property, from its imported statements; None without one."""
    stored = session.scalars(select(LoanYear).where(LoanYear.account_id == account_id)).all()
    if not stored:
        return None
    payments: dict[tuple[str, int], dict[date, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for t in session.scalars(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.property_item == PropertyItem.MORTGAGE_PAYMENT,
        )
    ):
        payments[loan_of(t), t.value_date.year][t.value_date] += t.amount_ccy
    return mortgage_of(
        [
            LoanOfYear(
                number=s.number, year=s.year, repaid=s.principal,
                repaid_indexation=s.principal_indexation,
                interest=s.interest + s.interest_indexation,
                fees=s.other_payments + s.early_repayment_fees + s.late_interest,
                owed_principal=s.owed_principal, owed=s.owed,
                repaid_early=bool(s.early_repayment_fees),
                linked=bool(s.principal_indexation or s.interest_indexation or s.owed_indexation),
                payments=payments[s.number, s.year],
            )
            for s in stored
        ],
        start, bought,
    )  # fmt: skip
