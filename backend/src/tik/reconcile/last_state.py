"""What an account was last known to hold when its data doesn't pass the checks today (old#393,
docs/plan/07-anchoring-and-start-date.md, "When a check fails").

An account that ever had a value never leaves the total, so a failing check asks for an earlier
answer, in this order (decided with the maintainer, 07/12/2026 and 08/12/2026):

1. `last_checked`: the latest state of its data that passes every check. Where the failure has a
   day (a running balance breaks, a pension's report starts elsewhere, a later export after a
   gap), the data up to the day before it. Otherwise one of its holdings reports disagrees with
   the rest: the one imported last is left out (the file just added is the likely culprit, even
   when it is dated before the others), and so on while another remains.
2. `stated`: the total its newest report states, when no earlier state passes (an account with
   only a holdings report, say); an older one's when that can't be valued.

Nothing is stored: fixing the data (or importing the missing report) changes the answer by
itself."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import CashModel, CashSource, Institution
from tik.db.models import Account, CashSnapshot, HoldingsSnapshot, Import, Transaction
from tik.reconcile.health import (
    AccountHealth,
    AccountRows,
    account_health,
    ledger_days,
    reported_or_assumed_cash,
    spark_balance,
)
from tik.reconcile.rollback import Opening

DAY = timedelta(days=1)


@dataclass(frozen=True)
class Checked:
    """The latest state of an account's data that passes the checks."""

    health: AccountHealth
    known_to: date | None  # its last day; None: every row counts, only a report was left out
    ignored: frozenset[date]  # the days of the holdings reports left out


def _imported(session: Session, account_id: int) -> dict[date, tuple[datetime, int]]:
    """When each holdings report (by its day) was last imported."""
    out: dict[date, tuple[datetime, int]] = {}
    for as_of, at, import_id in session.execute(
        select(HoldingsSnapshot.as_of, Import.imported_at, Import.id)
        .join(Import, Import.id == HoldingsSnapshot.import_id)
        .where(HoldingsSnapshot.account_id == account_id)
        .distinct()
    ):
        out[as_of] = max(out.get(as_of, (at, import_id)), (at, import_id))
    return out


def _grounded(health: AccountHealth, found: AccountHealth, reports: bool) -> bool:
    """Whether a passing state still rests on what the account's reports say. With nothing left
    to check every check passes, and the account would look empty."""
    if health.account.institution.is_pension:
        return found.valued_to is not None or health.valued_to is None
    if health.account.institution is Institution.KRAKEN or not reports:
        return bool(found.transactions)
    return found.anchor is not None


def _early(health: AccountHealth, imported: dict[date, tuple[datetime, int]]) -> frozenset[date]:
    """The reports from before the account's transactions (old#285), of an account with no cash of
    its own. The transactions say nothing of them: one is neither the culprit nor a state to fall
    back to, so importing it doesn't change what the account counts at. The day before the
    transactions isn't early: positions roll forward from a report of that day."""
    segment, anchor = health.coverage.segment, health.anchor
    if health.account.cash_model is not CashModel.OUTSIDE or segment is None or anchor is None:
        return frozenset()
    first = segment.start - DAY
    return frozenset(d for d in imported if d < first) if anchor >= first else frozenset()


def last_checked(session: Session, health: AccountHealth) -> Checked | None:
    """The latest state that passes, for an account whose `health` fails; None when none does.
    Each step takes away a day or a report, so it ends after as many steps as there are; all of
    them check the rows `health` was made from, so beyond a
    fixed few they cost no queries."""
    account = health.account
    imported = _imported(session, account.id)
    early = _early(health, imported)
    until: date | None = None
    without: frozenset[date] = frozenset()
    found = health
    while found.status == "fail":
        if found.broken_on is not None:
            until = found.broken_on - DAY
        else:
            left = [d for d in imported
                    if d not in without | early and (until is None or d <= until)]  # fmt: skip
            if len(left) < 2:
                return None
            without |= {max(left, key=lambda d: imported[d])}
        found = account_health(session, account, until, without | early, health.rows)
    if not _grounded(health, found, bool(imported)):
        return None
    # A report left out that is newer than the one the state rests on contradicts it from its day.
    newer = [d - DAY for d in without if found.anchor is not None and d > found.anchor]
    known_to = min([*newer, *([until] if until is not None else [])], default=None)
    return Checked(found, known_to, without)


@dataclass(frozen=True)
class Stated:
    """What one of an account's reports says it holds at the end of its day: nothing is known of
    the time before it. `health.opening` starts the day after, so a position rolls forward from
    it as from any opening."""

    health: AccountHealth
    day: date
    # The reports' own value of a security in shekels, for one that can't be priced.
    values: dict[int, Decimal] = field(default_factory=dict)


def stated(session: Session, health: AccountHealth, end: date) -> Iterator[Stated]:
    """The statements of the account's holdings on or before `end`, the newest first."""
    account = health.account
    rows = [t for t in health.transactions if t.value_date <= end]
    data = health.rows or AccountRows(session, account)

    def blank() -> AccountHealth:
        return AccountHealth(account, health.coverage, transactions=health.transactions,
                             rows=data)  # fmt: skip

    if account.institution.is_pension:
        ended = [(to, s) for _, to, s in data.statements if to <= end]
        for day, statement in sorted(ended, key=lambda s: s[0], reverse=True):
            closing = Decimal(statement["closing"])
            out = blank()
            out.opening = Opening(day + DAY, {}, {"ILS": closing} if closing else {})
            yield Stated(out, day)
        return
    if account.institution is Institution.KRAKEN:
        for day, coins, usd in reversed(ledger_days(session, rows)):
            out = blank()
            out.opening = Opening(day + DAY, coins, usd)
            yield Stated(out, day)
        return
    for day in sorted(_report_days(session, account, end), reverse=True):
        yield _reported(session, blank(), rows, day, data)


def _reported(
    session: Session, out: AccountHealth, rows: list[Transaction], day: date, data: AccountRows
) -> Stated:
    """What the holdings report of `day` states."""
    account = out.account
    values: dict[int, Decimal] = {}
    quantities: dict[int, Decimal] = {}
    for h in data.holdings.get(day, []):
        if h.quantity:
            quantities[h.security_id] = h.quantity
        if h.value_ils is not None:
            values[h.security_id] = h.value_ils
    cash: dict[str, Decimal] = {}
    if account.cash_model is CashModel.INSIDE:
        running = None
        if account.institution is Institution.SPARK:
            running = spark_balance([t for t in rows if t.value_date <= day])
        cash = (
            {"ILS": running} if running is not None else
            dict(reported_or_assumed_cash(session, out, day))
        )  # fmt: skip
    out.anchor = day
    out.opening = Opening(day + DAY, quantities, cash)
    return Stated(out, day, values)


def reported_since(session: Session, account: Account, day: date) -> bool:
    """Whether a report of `day` or later says that the account holds something."""
    units = session.scalars(
        select(HoldingsSnapshot.quantity).where(
            HoldingsSnapshot.account_id == account.id, HoldingsSnapshot.as_of >= day
        )
    )
    if any(units):
        return True
    if account.cash_model is not CashModel.INSIDE:
        return False
    cash = session.scalars(
        select(CashSnapshot.amount).where(
            CashSnapshot.account_id == account.id,
            CashSnapshot.as_of >= day,
            CashSnapshot.source == CashSource.REPORTED,
        )
    )
    return any(abs(a) >= 1 for a in cash)  # less is a rounding leftover


def _report_days(session: Session, account: Account, end: date) -> set[date]:
    """The days of its holdings reports. One that lists only cash counts where the cash is
    inside the account: everything else it held is gone."""
    held = select(HoldingsSnapshot.as_of).where(
        HoldingsSnapshot.account_id == account.id, HoldingsSnapshot.as_of <= end
    )
    cash = select(CashSnapshot.as_of).where(
        CashSnapshot.account_id == account.id,
        CashSnapshot.as_of <= end,
        CashSnapshot.source == CashSource.REPORTED,
    )
    days = set(session.scalars(held))
    if account.cash_model is CashModel.INSIDE or not days:
        days |= set(session.scalars(cash))
    return days
