"""Quiet periods: days the user confirms had no transactions in an account.

A broker may refuse to export a period with no activity (Excellence does), so the last
transactions file can end before the holdings report. The days in between are a gap: it could
hide a deposit or a trade, so the account fails until it is closed. When that gap is short and
runs up to the holdings report, tik suggests it as quiet and asks; a confirmed quiet period
counts as covered. The holdings report's per-security last-trade dates, when it has them
(Excellence's end-of-day report), are shown as a hint; they can't rule out a cash movement, so
they never confirm on their own. A confirmed quiet period can be undone; the gap then fails
the account again and is suggested again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.models import Account, HoldingsSnapshot, Import, QuietPeriod
from tik.importers.base import ReportFile, dmy_date
from tik.importers.detect import parse_file
from tik.ingest.raw_store import raw_store
from tik.reconcile.coverage import Window

MAX_DAYS = 31  # a gap of at most this many days; longer ones are missing exports
LAST_TRADE = "תאריך פעולה אחרונה"  # Excellence end-of-day report, per security


@dataclass(frozen=True)
class QuietSuggestion:
    account_id: int
    start: date
    end: date
    last_trade: date | None  # the holdings report's latest last-trade date, if it lists them


def windows(session: Session, account_id: int) -> list[Window]:
    return [
        Window(q.start, q.end)
        for q in session.scalars(select(QuietPeriod).where(QuietPeriod.account_id == account_id))
    ]


def _last_trade(session: Session, settings: Settings, account_id: int, as_of: date) -> date | None:
    import_id = session.scalar(
        select(HoldingsSnapshot.import_id).where(
            HoldingsSnapshot.account_id == account_id, HoldingsSnapshot.as_of == as_of
        )
    )
    imp = session.get(Import, import_id) if import_id is not None else None
    if imp is None or not imp.raw_path:
        return None
    try:  # only a hint: a file that can't be read again gives none
        data = raw_store(settings).get(imp.raw_path)
        holdings = parse_file(ReportFile(imp.file_name, data), []).holdings
        dates = [dmy_date(h.raw.get(LAST_TRADE)) for h in holdings]
    except (OSError, ValueError):  # ParseError is a ValueError
        return None
    if not dates or any(d is None for d in dates):
        return None
    return max(d for d in dates if d is not None)


def suggest_quiet(session: Session, settings: Settings, portfolio_id: int) -> list[QuietSuggestion]:
    from tik.reconcile.health import account_health  # health imports this module

    out: list[QuietSuggestion] = []
    accounts = session.scalars(
        select(Account).where(Account.portfolio_id == portfolio_id).order_by(Account.id)
    )
    for account in accounts:
        h = account_health(session, account)
        # Coverage can list one gap twice (after a segment and before the next).
        for gap in dict.fromkeys(h.coverage.missing):
            if gap.end == h.anchor and (gap.end - gap.start).days < MAX_DAYS:
                hint = _last_trade(session, settings, account.id, gap.end)
                out.append(QuietSuggestion(account.id, gap.start, gap.end, hint))
    return out


def confirm_quiet(
    session: Session, settings: Settings, portfolio_id: int, account_id: int, start: date, end: date
) -> None:
    """Record a suggested gap as quiet. Only a current suggestion can be confirmed."""
    if not any(
        (s.account_id, s.start, s.end) == (account_id, start, end)
        for s in suggest_quiet(session, settings, portfolio_id)
    ):
        raise ValueError("not a gap tik can confirm as quiet (see `tik health`)")
    session.add(
        QuietPeriod(account_id=account_id, start=start, end=end, confirmed_at=datetime.now(UTC))
    )
    session.flush()


def confirmed_quiet(session: Session, portfolio_id: int) -> list[QuietPeriod]:
    """The portfolio's confirmed quiet periods, by account and date (to change an answer)."""
    return list(
        session.scalars(
            select(QuietPeriod)
            .join(Account, Account.id == QuietPeriod.account_id)
            .where(Account.portfolio_id == portfolio_id)
            .order_by(QuietPeriod.account_id, QuietPeriod.start)
        )
    )


def undo_quiet(session: Session, portfolio_id: int, quiet_id: int) -> QuietPeriod:
    """Remove a confirmed quiet period: its days are a gap again (and suggested again)."""
    found = next((q for q in confirmed_quiet(session, portfolio_id) if q.id == quiet_id), None)
    if found is None:
        raise ValueError(f"no confirmed quiet period {quiet_id}")
    session.delete(found)
    session.flush()
    return found
