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
from tik.db.models import Import, LoanNotice, LoanYear, Transaction
from tik.importers.added_mortgage import loan_key
from tik.importers.base import PREPARED_MORTGAGE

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
    interest: Decimal  # without its indexation
    interest_indexation: Decimal
    fees: Decimal  # other payments, early repayment fees, late interest
    owed_principal: Decimal  # at the year's end, without its indexation
    owed: Decimal  # at the year's end, all of it
    linked: bool
    repaid_early: bool = False  # it paid a fee for repaying early
    payments: Mapping[date, Decimal] = field(default_factory=dict)
    prepared: bool = False  # read by an assistant, not from the bank's own file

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
class Mortgage:
    """The loans of one property as one balance."""

    known_from: date  # the first day of the property whose opening balance is known
    opening: Decimal  # what was owed before the first step
    steps: tuple[tuple[date, Decimal], ...]  # what is owed from each day on
    # Money borrowed (+) or repaid (-) besides the payments, after the property's first day: it
    # went to the owner, or came from them.
    moves: tuple[tuple[date, Decimal], ...]
    lowered: Mapping[tuple[str, date], Decimal]  # by a loan's payment of a day, its balance
    as_of: date  # the last statement's balance day
    missing: tuple[int, ...]  # years without a statement between two that have one
    # What the first statement's loans for the purchase lent (0 without such loans), and what of
    # it the payments of the price marked as paid by the mortgage don't say (#397): lent besides
    # them when positive. 0 when they agree, or no payment says the loan paid it.
    for_purchase: Decimal = ZERO
    gap: Decimal = ZERO
    prepared: bool = False  # some of the statements it is worked out from are an assistant's

    def owed(self, day: date) -> Decimal:
        """What is owed at the end of a day; before the first statement, what it opens with."""
        n = bisect.bisect_right(self.steps, day, key=lambda s: s[0])
        return self.steps[n - 1][1] if n else self.opening

    def owed_before_payments(self, day: date) -> Decimal:
        """What is owed on a day before its payments."""
        paid = sum((part for (_, paid_on), part in self.lowered.items() if paid_on == day), ZERO)
        return self.owed(day) + paid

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


def _continued(before: Sequence[LoanOfYear], after: Sequence[LoanOfYear]) -> dict[str, LoanOfYear]:
    """Of the loans of a year (`after`), those that the year before has too: by their number, the
    loan as it was then. A number written as it was then is the same loan. Else it is the one whose
    number differs only in how it is written (`loan_key`), when each year has a single such loan
    left: two on one statement are two loans."""
    then = {loan.number: loan for loan in before}
    same = {loan.number: then[loan.number] for loan in after if loan.number in then}
    left: dict[str, tuple[list[LoanOfYear], list[LoanOfYear]]] = defaultdict(lambda: ([], []))
    for side, loans in enumerate((before, after)):
        for loan in loans:
            if loan.number not in same:
                left[loan_key(loan.number)][side].append(loan)
    for old, new in left.values():
        if len(old) == len(new) == 1:
            same[new[0].number] = old[0]
    return same


def _drawn_on(loan: LoanOfYear) -> date:
    """About when a new loan was paid out: a month before its first payment. No statement gives
    the day."""
    month = (loan.first_month or 13) - 1
    return date(loan.year, month, 15) if month else date(loan.year, 1, 1)


def _paid_off_on(last_paid: date, drawn: Sequence[date], next_year: Sequence[date]) -> date:
    """About when a loan that ended was paid off: when a new loan was paid out around its last
    payment (a month before, as both can be paid in one month, to three months after), which then
    replaced it; else on its last payment's day, with the owner's money. One replaced early in the
    next year was still paid off by this year's end, as its statement says."""

    def near(day: date) -> bool:
        months = (day.year - last_paid.year) * 12 + day.month - last_paid.month
        return -1 <= months <= 3

    if around := [day for day in drawn if near(day)]:
        return min(around, key=lambda day: (abs(day - last_paid), day))
    return year_end(last_paid.year) if any(map(near, next_year)) else last_paid


def _move(
    day: date, amount: Decimal, changes: dict[date, Decimal], moves: dict[date, Decimal]
) -> None:
    if amount:
        changes[day] += amount
        moves[day] += amount


def _paid_out_on(loan: LoanOfYear, day: date) -> bool:
    """Whether a loan on the first statement may have been paid out on `day`: its payments began in
    that day's year, not before its month, or up to three months after it."""
    first = loan.first_month or 12
    if day.year == loan.year:
        return first >= day.month
    return 0 < (loan.year - day.year) * 12 + first - day.month <= 3


def _for_purchase(loan: LoanOfYear, start: date, drawn: Sequence[date] = ()) -> bool:
    """Whether a loan on the first statement was taken to buy the property on `start`: paid out on
    the purchase day, or, where payments of the price say the mortgage paid them (`drawn`, #397),
    on one of their days instead of a guess."""
    return any(_paid_out_on(loan, day) for day in (drawn or [start]))


def _opens_exactly(loan: LoanOfYear, start: date, bought: bool, drawn: Sequence[date] = ()) -> bool:
    """Whether the first statement tells what was owed on a loan when its year began: the balance
    and the principal repaid. Not when it ended (what repaid it isn't in the payments), was repaid
    early in part, began that year for something else than the purchase (it may have replaced a
    loan of another bank), or was already running with indexation added by then."""
    if not loan.owed or loan.repaid_early:
        return False
    if bought and _for_purchase(loan, start, drawn):
        return True
    return loan.first_month == 1 and not loan.linked


def runs_before(
    loans: Sequence[LoanOfYear], start: date, bought: bool, drawn: Sequence[date] = ()
) -> bool:
    """Whether a loan on the first statement was already running before it: paid from January on
    (a running loan is paid every month), or not at all, and not taken for the purchase."""
    return any(
        loan.first_month in (None, 1) and not (bought and _for_purchase(loan, start, drawn))
        for loan in loans
    )


def mortgage_of(
    statements: Sequence[LoanOfYear], start: date, bought: bool,
    paid_out: Sequence[tuple[date, Decimal]] = (),
) -> Mortgage | None:  # fmt: skip
    """The balance over time. `start`: the property's first day; `bought`: it is its purchase, so
    that a loan first paid from that month on was taken for it. `paid_out`: the payments of the
    price the mortgage paid (#397), the days its loans for the purchase were paid out on: they lent
    what those payments say on their days, and what they lent besides (or less) went to the owner
    (or came from them) on the first of those days."""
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
    days = sorted({day for day, _ in paid_out})
    lent = ZERO  # by the loans for the purchase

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

    previous: list[LoanOfYear] = []
    for year in run:
        loans = by_year[year]
        if year == run[0]:
            known = all(_opens_exactly(loan, start, bought, days) for loan in loans)
            if not known:
                known_from = max(start, date(year + 1, 1, 1))
            elif bought and all(_for_purchase(loan, start, days) for loan in loans):
                known_from = start
            for loan in loans:
                before = loan.principal_before if known else loan.owed + loan.repaid_all
                if known and bought and _for_purchase(loan, start, days):
                    lent += before  # paid to the seller
                else:
                    opening += before
                pay(loan, before)
        else:
            # Each new loan and each payoff on its own day: what falls on one day is one move, so
            # a loan that replaces another of the same amount is none.
            event: dict[date, Decimal] = defaultdict(Decimal)
            same = _continued(previous, loans)
            fresh = [loan for loan in loans if loan.number not in same]
            drawn = sorted(_drawn_on(loan) for loan in fresh)
            # The day of what the statement gives no day for.
            undated = drawn[0] if drawn else date(year, 6, 30)
            for loan in fresh:
                event[_drawn_on(loan)] += loan.principal_before
                pay(loan, loan.principal_before)
            following = by_year.get(year + 1, [])
            running = _continued(loans, following)
            begins = [_drawn_on(loan) for loan in following if loan.number not in running]
            for loan in loans:
                if (old := same.get(loan.number)) is None:
                    continue
                besides = loan.principal_before - old.owed_principal
                if abs(besides) <= old.owed_principal * CHAIN_TOLERANCE:
                    besides = ZERO
                elif not loan.owed:  # paid off: its indexation too
                    besides = min(ZERO, loan.repaid_all - old.owed)
                elif besides < 0:  # in part, and the same part of its indexation
                    with_indexation = besides * old.owed / old.owed_principal
                    gone = loan.owed + loan.repaid_all - old.owed
                    besides = min(with_indexation, gone).quantize(CENT)
                pay(loan, old.owed + besides)
                ended = not loan.owed and loan.payments
                day = _paid_off_on(max(loan.payments), drawn, begins) if ended else undated
                event[day] += besides
            listed = {old.number for old in same.values()}
            for old in previous:
                if old.number not in listed:
                    event[undated] -= old.owed
            for day, amount in event.items():
                _move(day, amount, changes, moves)
        previous = loans

    gap = ZERO
    # Statements that begin after every such payment say nothing of its loan: nothing to pay out
    # on those days (before the returns start), and nothing to compare them with. A payment on or
    # after their start is compared, and asked about, as any.
    if paid_out and bought and (lent or any(day >= known_from for day, _ in paid_out)):
        for day, amount in paid_out:
            changes[day] += amount
        gap = lent - sum((amount for _, amount in paid_out), ZERO)
        if abs(gap) <= max(lent, ZERO) * CHAIN_TOLERANCE:
            changes[max(days)] += gap  # the bank's rounding
            gap = ZERO
        else:
            changes[days[0]] += gap
    elif lent:
        changes[start] += lent
    later = {day: amount for day, amount in moves.items() if day > start}
    if gap and days[0] > start:  # on the first day it is in what is owed then (`bought_in`)
        later[days[0]] = later.get(days[0], ZERO) + gap

    steps, owed = [], opening
    for day in sorted(changes):
        owed += changes[day]
        steps.append((day, owed))
    return Mortgage(
        known_from=known_from, opening=opening, steps=tuple(steps),
        moves=tuple(sorted(later.items())), lowered=lowered, as_of=year_end(run[-1]),
        missing=tuple(y for y in range(min(by_year), max(by_year)) if y not in by_year),
        for_purchase=lent, gap=gap,
        prepared=any(loan.prepared for year in run for loan in by_year[year]),
    )  # fmt: skip


def loan_of(row: Transaction) -> str:
    """The loan a mortgage payment's row paid, as the statement's parser wrote it."""
    return str((row.raw_json or {}).get("loan"))


def load_statements(session: Session, account_id: int) -> list[LoanOfYear]:
    """The loans of a property, from its imported statements."""
    stored = session.execute(
        select(LoanYear, Import.parser_version)
        .join(Import, Import.id == LoanYear.import_id)
        .where(LoanYear.account_id == account_id)
    ).all()
    if not stored:
        return []
    payments: dict[tuple[str, int], dict[date, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for t in session.scalars(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.property_item == PropertyItem.MORTGAGE_PAYMENT,
        )
    ):
        payments[loan_of(t), t.value_date.year][t.value_date] += t.amount_ccy
    return [
            LoanOfYear(
                number=s.number, year=s.year, repaid=s.principal,
                repaid_indexation=s.principal_indexation,
                interest=s.interest, interest_indexation=s.interest_indexation,
                fees=s.other_payments + s.early_repayment_fees + s.late_interest,
                owed_principal=s.owed_principal, owed=s.owed,
                repaid_early=bool(s.early_repayment_fees),
                linked=bool(s.principal_indexation or s.interest_indexation or s.owed_indexation),
                payments=payments[s.number, s.year],
                prepared=version == PREPARED_MORTGAGE,
            )
            for s, version in stored
        ]  # fmt: skip


def prepared_years(session: Session, account_id: int) -> set[int]:
    """The years whose statement, or some of whose notices, an assistant prepared."""
    years = session.scalars(
        select(LoanYear.year)
        .join(Import, Import.id == LoanYear.import_id)
        .where(LoanYear.account_id == account_id, Import.parser_version == PREPARED_MORTGAGE)
    )
    months = session.scalars(
        select(LoanNotice.month)
        .join(Import, Import.id == LoanNotice.import_id)
        .where(LoanNotice.account_id == account_id, Import.parser_version == PREPARED_MORTGAGE)
    )
    return {*years, *(month.year for month in months)}
