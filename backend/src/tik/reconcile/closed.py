"""Closed accounts: an account whose data ends with nothing in it, and the user's answer.

An account that was emptied and left (a pension moved to another company) would expect a report
on its cadence for good. When an account's data ends empty and its next report is overdue, tik
asks "NAME ended at zero on DATE. Is it closed?" (docs/plan/12-user-interface.md, "Staying up to
date").

- **Empty** is established, never guessed: on the day the data ends (`data_as_of`) the account's
  rolled-forward position (the opening and every movement up to that day, the same roll-forward
  as the completeness check) holds no securities and no cash in any currency, from data that is
  complete: an opening exists from a holdings report (or, for a pension, a report states the
  balance where the transactions begin), no coverage gaps, no failing checks. A pension is empty
  when its latest report closes at zero (`track_link.closes_empty`, the rule its track questions
  use), and an estimate after that report doesn't change it. An account with the cash outside
  counts securities only. Kraken's ledger is per asset and wallet, so it is never asked about.
- **The answer** is a date on the account: `closed_through` (yes) or `kept_open_through` (no),
  the data date the question was shown for. It holds for data through that day only: later data
  moves the date, so the account is open again with no write, and asks again if it ends empty
  once more. A closed account is not stale and has no due date (`freshness.account_freshness`);
  its history counts everywhere as before.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from sqlalchemy.orm import Session

from tik.db.enums import CashModel, Institution
from tik.db.models import Account
from tik.reconcile.freshness import data_as_of, freshness
from tik.reconcile.health import ROUNDING, AccountHealth, portfolio_health
from tik.reconcile.rollback import Movement, net_cash, roll_forward
from tik.reconcile.track_link import closes_empty
from tik.reconcile.unreported import _live_reports, is_estimate

# Notes that say the opening isn't known: it was assumed to be zero, so "empty" is unknown.
UNKNOWN_OPENING = frozenset(
    {"no_holdings_positions", "no_holdings_cash", "no_cash_reported", "no_statement_at_start"}
)

Answer = Literal["closed", "kept_open"]


class ClosedError(ValueError):
    """An answer that can't be recorded; `code` says why (`not_empty`, `data_moved`,
    `not_answered`)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ClosedQuestion:
    account_id: int
    data_as_of: date  # the day the data ends (capped at today): what an answer is for
    answer: Answer | None  # what the user said for this data, if anything
    open: bool  # to ask: overdue, empty and not answered for this data


def empty_on(session: Session, health: AccountHealth) -> date | None:
    """The day the account's data ends, when it ends with nothing in it (see the module doc);
    None when it isn't empty or that can't be established."""
    account, cov, end = health.account, health.coverage, data_as_of(health)
    if (
        end is None
        or health.status == "fail"
        or cov.missing
        or cov.segment is None
        or health.opening is None
        or account.institution is Institution.KRAKEN
        or any(m.code in UNKNOWN_OPENING for m in health.messages)
    ):
        return None
    # A row dated after the data (a manual correction adds rows but no coverage) means the
    # account isn't known to be empty. The months tik itself estimates after a pension's latest
    # report are not such rows.
    if any(t.value_date > end and not is_estimate(t) for t in health.transactions):
        return None
    if account.institution.is_pension:
        # A balance is the cash and there are no units: the latest report closes at zero.
        return (
            end if _live_reports(session, account.id) and closes_empty(session, account) else None
        )
    opening = health.opening
    moves = [
        Movement(t.value_date, t.security_id, t.quantity, t.currency, t.amount_ccy)
        for t in health.transactions
        if opening.start <= t.value_date <= end
    ]
    if roll_forward(opening, moves, end):
        return None
    if account.cash_model is CashModel.INSIDE:
        cash = net_cash(moves)
        for currency in {*opening.cash, *cash}:
            held = opening.cash.get(currency, Decimal(0)) + cash.get(currency, Decimal(0))
            if abs(held) > ROUNDING:  # a cent is the reports' own rounding
                return None
    return end


def question_for(health: AccountHealth, today: date) -> ClosedQuestion | None:
    """The question about an account, or None when it isn't empty at the end of its data."""
    account = health.account
    end = data_as_of(health)
    if health.empty_on is None or end is None or health.empty_on != end:
        return None
    as_of = min(end, today)
    # Overdue as if open: the closed state itself clears `stale`.
    overdue = freshness(health.cadence, as_of, today).stale
    answer: Answer | None = None
    if account.closed_through == as_of:
        answer = "closed"
    elif account.kept_open_through == as_of:
        answer = "kept_open"
    return ClosedQuestion(account.id, as_of, answer, open=overdue and answer is None)


def closed_questions(session: Session, portfolio_id: int, today: date) -> list[ClosedQuestion]:
    """Each account of the portfolio that ends empty and is overdue or answered, with its answer
    (an answered one is listed to change it; an open one is a question)."""
    out = []
    for health in portfolio_health(session, portfolio_id):
        q = question_for(health, today)
        if q is not None and (q.open or q.answer is not None):
            out.append(q)
    return out


def answer_closed(
    session: Session,
    account: Account,
    health: AccountHealth,
    today: date,
    closed: bool,
    as_of: date,
) -> None:
    """Record the answer for the data shown (`as_of`): only while the account still ends empty
    on that day. An answer clears the other one."""
    q = question_for(health, today)
    if q is None:
        raise ClosedError("not_empty", f"{account.display_name} doesn't end empty")
    if q.data_as_of != as_of:
        raise ClosedError("data_moved", f"{account.display_name}'s data now reaches {q.data_as_of}")
    account.closed_through = as_of if closed else None
    account.kept_open_through = None if closed else as_of
    session.flush()


def undo_closed(session: Session, account: Account) -> None:
    """Take the answer back: the question returns when it still applies."""
    if account.closed_through is None and account.kept_open_through is None:
        raise ClosedError("not_answered", f"{account.display_name} has no answer to take back")
    account.closed_through = None
    account.kept_open_through = None
    session.flush()
