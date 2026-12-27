"""Replace an estimated date with the real one when another account shows the same movement.

A pension's report gives a transfer to or from another fund only by its year, so the parser
estimates its date (`raw["date_basis"]`: "first deposit" or "mid-period", the estimate also kept
in `raw["estimated_date"]`; see importers/phoenix.py). When another of the portfolio's accounts
holds the other side (money leaving the pension arriving in a provident fund, say), that side's
date is the transfer's. After every commit, every estimated row is dated afresh: it takes the date
of the movement in another account that goes the other way, in the same currency, for the same
amount (within 1%), inside the row's period or up to a week after it, and that is dated by its own
report (not an estimate), when that movement is its only candidate and fits no other estimated
row. A row estimated "mid-period" may also take the date of a movement estimated "first deposit"
(its own estimate, not a date it was matched to): that estimate is anchored on a real deposit of
the receiving fund, so it is the better of the two (a transfer between two pension funds, both
reports giving only their year). The "first deposit" row itself never moves to a "mid-period"
one. Otherwise it keeps its estimate: never guess between candidates. Done from scratch each
time, the result doesn't depend on the order of imports, and a match whose other side is gone,
changed or no longer alone goes back to the estimate. The row stays inside its report's period
and says where its date came from ("matched", with the other side's id).
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import TransactionType
from tik.db.models import Account, Import, Transaction
from tik.importers.phoenix import PAYABLE, RESTATED, folded_day, lowest_balance
from tik.reconcile.unreported import is_estimate

FIRST_DEPOSIT = "first deposit"
ESTIMATES = (FIRST_DEPOSIT, "mid-period")
MATCHED = "matched"
TOLERANCE = Decimal("0.01")  # the other side's amount, relative
ARRIVAL = timedelta(days=7)  # the other side may land just after the report's period
OTHER_SIDE = {
    TransactionType.CASH_WITHDRAWAL: TransactionType.CASH_DEPOSIT,
    TransactionType.CASH_DEPOSIT: TransactionType.CASH_WITHDRAWAL,
}


def _raw(t: Transaction) -> dict[str, Any]:
    return t.raw_json or {}


def _period(t: Transaction) -> tuple[date, date] | None:
    """The period of a row whose date was estimated (still, or since matched)."""
    return _period_of(_raw(t))


def _period_of(raw: dict[str, Any]) -> tuple[date, date] | None:
    if raw.get("date_basis") not in (*ESTIMATES, MATCHED) or not raw.get("date_within"):
        return None
    start, end = str(raw["date_within"]).split("/")
    return date.fromisoformat(start), date.fromisoformat(end)


def _official(t: Transaction) -> bool:
    """Dated by its own report (or by the user): fit to be another row's other side. A
    restated opening isn't a movement between accounts."""
    return (
        _raw(t).get("date_basis") in (None, "owner")
        and t.raw_action != RESTATED
        and not is_estimate(t)
    )


def _anchor(row: Transaction, other: Transaction, taken: set[int] | None = None) -> date | None:
    """The day `other` gives `row` when it is the row's other side: its own report's date, or,
    for a row estimated by its period's middle, the estimate of one dated by the receiving
    fund's first deposit (never a date `other` was itself matched to, so the answer doesn't
    depend on the order of imports). A first-deposit row already settled against an official
    row (`taken`, from a first pass) is that row's other side only: it is no anchor for another
    row, so one movement never explains two. None when `other` can't be an anchor."""
    if _official(other):
        return other.value_date
    if _period(other) is None or _estimate(row)[1] == FIRST_DEPOSIT:
        return None
    day, basis = _estimate(other)
    if basis != FIRST_DEPOSIT:
        return None
    return None if taken and other.id in taken else day


class Balances:
    """What an account holds during a report's period, from its rows and its opening balance, to
    tell whether an outflow dated on a day could be paid (see `covers`)."""

    def __init__(self, session: Session, rows: list[Transaction]) -> None:
        self.by_import: dict[int, list[Transaction]] = {}
        for t in rows:
            self.by_import.setdefault(t.import_id, []).append(t)
        self.openings: dict[int, Decimal] = {}
        self.closes_empty: set[int] = set()
        for imp in session.scalars(select(Import).where(Import.id.in_(list(self.by_import)))):
            stated = (imp.summary_json or {}).get("statement")
            if stated:
                self.openings[imp.id] = Decimal(stated["opening"])
                if abs(Decimal(stated["closing"])) <= 1:
                    self.closes_empty.add(imp.id)

    def covers(self, row: Transaction, day: date) -> bool:
        """Whether the account could pay `row` (an outflow) on `day`: with its opening and the
        period's other rows, the balance never goes below zero (a shekel of rounding aside). The
        report's gains count as available throughout (it dates them at its end); other
        estimated rows count at their own estimates, whatever they were matched to, so the
        answer doesn't depend on the order of imports."""
        # Only the rows of the report that holds `row` count: a correction typed by hand can't
        # fall inside a pension report's period (it is refused, and a report replaces them), so
        # there are no other imports' rows to count in it.
        opening = self.openings.get(row.import_id)
        if opening is None:
            return True
        gains = Decimal(0)
        events = [(day, row.amount_ccy)]
        rows = self.by_import[row.import_id]
        # A period that closes at zero ends at its last transfer out: the rows tik dated itself
        # fall on or before it (importers/phoenix.py, `folded_day`).
        anchor = max([day, *(_estimate(t)[0] for t in rows if _is_out(t) and t.id != row.id)])
        for t in rows:
            if t.id == row.id:
                continue
            if t.type is TransactionType.FUND_RETURN and t.amount_ccy > 0:
                gains += t.amount_ccy
                continue
            if _raw(t).get("self"):
                when = (
                    folded_day(_raw(t), anchor)
                    if row.import_id in self.closes_empty
                    else date.fromisoformat(str(_raw(t).get("parsed_date", t.value_date)))
                )
            else:
                when = _estimate(t)[0] if _period(t) is not None else t.value_date
            events.append((when, t.amount_ccy))
        return lowest_balance(opening, events, gains) >= PAYABLE


def _is_out(t: Transaction) -> bool:
    return t.type is TransactionType.CASH_WITHDRAWAL and _period(t) is not None


def _fits(
    row: Transaction,
    other: Transaction,
    period: tuple[date, date],
    balances: Balances | None = None,
    taken: set[int] | None = None,
) -> bool:
    size = abs(row.amount_ccy)
    day = _anchor(row, other, taken)
    if (
        day is not None
        and balances is not None
        and not _official(other)
        and row.type is TransactionType.CASH_WITHDRAWAL
        and not balances.covers(row, day)
    ):
        return False  # the fund couldn't have paid it yet: keep the row's own estimate
    return (
        day is not None
        and other.account_id != row.account_id
        and other.type is OTHER_SIDE.get(row.type)
        and other.currency == row.currency
        and period[0] <= day <= period[1] + ARRIVAL
        and abs(abs(other.amount_ccy) - size) <= size * TOLERANCE
    )


def dated_rows(session: Session, portfolio_id: int) -> dict[int, tuple[date, str]]:
    """The portfolio's rows whose date is estimated or matched: id -> (date, basis). Reads three
    columns, not whole rows: every import asks twice, about all of the portfolio's rows."""
    return {
        row_id: (value_date, str(raw["date_basis"]))
        for row_id, value_date, raw in session.execute(
            select(Transaction.id, Transaction.value_date, Transaction.raw_json)
            .join(Account, Account.id == Transaction.account_id)
            .where(Account.portfolio_id == portfolio_id)
        )
        if _period_of(raw or {}) is not None
    }


def _estimate(row: Transaction) -> tuple[date, str]:
    """The row's own estimate: its date and basis before any match."""
    raw = _raw(row)
    if raw.get("date_basis") != MATCHED:
        return row.value_date, str(raw["date_basis"])
    day = raw.get("estimated_date")
    return (date.fromisoformat(day) if day else row.value_date), str(
        raw.get("estimated_basis") or "mid-period"
    )


def _fold_own_rows(balances: Balances) -> int:
    """Date the rows tik dated itself in a period that closes at zero by its last transfer out,
    wherever matching put it, and back at the parser's dates when there is none to follow.
    Returns how many rows moved."""
    moved = 0
    for import_id, rows in balances.by_import.items():
        own = [t for t in rows if _raw(t).get("self") and _raw(t).get("parsed_date")]
        if not own:
            continue
        outs = [t.value_date for t in rows if _is_out(t)]
        for t in own:
            if import_id in balances.closes_empty and outs:
                day = folded_day(_raw(t), max(outs))
            else:
                day = date.fromisoformat(str(_raw(t)["parsed_date"]))
            if t.value_date != day:
                t.value_date = day
                moved += 1
    return moved


def match_estimated_dates(session: Session, portfolio_id: int) -> int:
    """Date every estimated row afresh: the other side's date where the row has exactly one
    candidate and that candidate fits no other estimated row, else its own estimate. Done from
    scratch on every run, so the result doesn't depend on the order of imports and a match whose
    other side is gone, changed or no longer alone goes back to the estimate. Returns how many
    rows moved."""
    rows = list(
        session.scalars(
            select(Transaction)
            .join(Account, Account.id == Transaction.account_id)
            .where(Account.portfolio_id == portfolio_id)
            .order_by(Transaction.value_date, Transaction.id)
        )
    )
    estimated = [(row, period) for row in rows if (period := _period(row)) is not None]
    balances = Balances(session, rows)

    def plan(taken: set[int] | None) -> dict[int, tuple[date, dict[str, Any]]]:
        fits = {
            row.id: [t for t in rows if _fits(row, t, period, balances, taken)]
            for row, period in estimated
        }
        claims: dict[int, int] = {}  # other side -> how many estimated rows it fits
        for candidates in fits.values():
            for t in candidates:
                claims[t.id] = claims.get(t.id, 0) + 1
        out: dict[int, tuple[date, dict[str, Any]]] = {}
        for row, period in estimated:
            candidates = fits[row.id]
            raw = dict(_raw(row))
            estimate, basis = _estimate(row)
            if len(candidates) == 1 and claims[candidates[0].id] == 1:
                (other,) = candidates
                day = min(_anchor(row, other, taken) or other.value_date, period[1])
                raw.update(
                    date_basis=MATCHED,
                    estimated_date=estimate.isoformat(),
                    estimated_basis=basis,
                    date_matched_row=str(other.id),
                )
            else:
                day = estimate
                raw["date_basis"] = basis
                raw.pop("date_matched_row", None)
            out[row.id] = (day, raw)
        return out

    # A first-deposit row matches official rows only, so a first pass settles it. One settled
    # against an official row is that row's other side: the second pass leaves it out of every
    # other row's candidates (the mid-period row keeps its own estimate).
    first = plan(None)
    settled = {
        row.id
        for row, _ in estimated
        if _estimate(row)[1] == FIRST_DEPOSIT and first[row.id][1]["date_basis"] == MATCHED
    }
    final = plan(settled) if settled else first
    moved = 0
    for row, _ in estimated:
        day, raw = final[row.id]
        if (row.value_date, row.raw_json) != (day, raw):
            moved += row.value_date != day
            row.value_date, row.raw_json = day, raw
    moved += _fold_own_rows(balances)
    session.flush()
    return moved
