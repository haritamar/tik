"""Holdings reports dated before an account's transactions begin (docs/plan/05-parsers/
19-history-before-the-transactions.md).

An account with no cash of its own (Otsar) can have monthly statements from years before its
transactions. They make its estimated history (analytics/early.py), and nothing else: what is
computed from the transactions on must not change by them, so their prices are kept out of every
price lookup that has another price, and out of what the market data refresh fetches and checks."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date

from sqlalchemy import ColumnElement, and_, func, or_, select, true
from sqlalchemy.orm import Session

from tik.db.enums import CashModel
from tik.db.models import Account, HoldingsSnapshot


@dataclass(frozen=True)
class Cut:
    """An account's reports dated before `start` (its transactions' first day) are early ones,
    except `anchor`, the report its positions are worked out from."""

    start: date
    anchor: date

    def covers(self, as_of: date) -> bool:
        return as_of < self.start and as_of != self.anchor


def early_cuts(
    session: Session,
    portfolio_id: int | None = None,
    account_ids: Collection[int] | None = None,
) -> dict[int, Cut]:
    """Per account that has early reports, where they end. All portfolios' without an id, and only
    `account_ids` when given."""
    from tik.reconcile.coverage import coverage
    from tik.reconcile.health import AccountRows  # health imports marketdata.prices

    accounts = select(Account).where(Account.cash_model == CashModel.OUTSIDE)
    if portfolio_id is not None:
        accounts = accounts.where(Account.portfolio_id == portfolio_id)
    if account_ids is not None:
        accounts = accounts.where(Account.id.in_(account_ids))
    out: dict[int, Cut] = {}
    for account in session.scalars(accounts.order_by(Account.id)):
        first, anchor = session.execute(
            select(func.min(HoldingsSnapshot.as_of), func.max(HoldingsSnapshot.as_of)).where(
                HoldingsSnapshot.account_id == account.id
            )
        ).one()
        if first is None or first == anchor:
            continue
        segment = coverage(AccountRows(session, account).windows, anchor).segment
        if segment is not None and first < segment.start:
            out[account.id] = Cut(segment.start, anchor)
    return out


def is_early(cuts: Mapping[int, Cut]) -> ColumnElement[bool]:
    """The condition on `HoldingsSnapshot` for the early reports."""
    return or_(
        ~true(),
        *(
            and_(
                HoldingsSnapshot.account_id == account_id,
                HoldingsSnapshot.as_of < cut.start,
                HoldingsSnapshot.as_of != cut.anchor,
            )
            for account_id, cut in cuts.items()
        ),
    )


def not_early(cuts: Mapping[int, Cut]) -> ColumnElement[bool]:
    return ~is_early(cuts)
