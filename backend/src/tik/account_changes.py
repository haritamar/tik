"""An account's settings that an assistant may change at once (docs/plan/21-connector-for-ai-
assistants.md, "Settings changed directly"): its name and its expected report, and nothing else.
Each change is kept with what was there before, and can be taken back while the account still has
what the change set."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.db.enums import AccountSetting, ReportCadence
from tik.db.models import Account, ConnectorChange
from tik.ingest.queue import mark_previews_due

MOST_A_DAY = 50  # in a portfolio: more is an assistant that goes round in circles
LISTED = 100  # the newest, in Settings


class ChangedSinceError(Exception):
    """The account no longer has what the change set, or it was undone already."""


def value_of(account: Account, setting: AccountSetting) -> str | None:
    """As a change keeps it. An expected report of None is the one its source gives."""
    if setting is AccountSetting.NAME:
        return account.display_name
    return None if account.report_cadence is None else account.report_cadence.value


def put(session: Session, account: Account, setting: AccountSetting, value: str | None) -> None:
    if setting is AccountSetting.NAME:
        if value is None:
            raise ValueError("an account has a name")
        account.display_name = value
        # The name is in the account question of the staged files with no account.
        mark_previews_due(session, account.portfolio_id, accountless=True)
    else:
        account.report_cadence = None if value is None else ReportCadence(value)


def held(session: Session, portfolio_id: int, account_id: int) -> Account | None:
    """The portfolio's account as it is now, its row held until the transaction ends (SQLite holds
    the whole database since `lock_portfolio`), so that a person's own change waits."""
    return session.scalar(
        select(Account)
        .where(Account.id == account_id, Account.portfolio_id == portfolio_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


def made_since(session: Session, portfolio_id: int, when: datetime) -> int:
    return (
        session.scalar(
            select(func.count())
            .select_from(ConnectorChange)
            .where(ConnectorChange.portfolio_id == portfolio_id, ConnectorChange.created_at > when)
        )
        or 0
    )


def room(session: Session, portfolio_id: int, now: datetime) -> int:
    """How many more changes assistants may make in the portfolio today."""
    return MOST_A_DAY - made_since(session, portfolio_id, now - timedelta(days=1))


def newest(session: Session, portfolio_id: int) -> list[ConnectorChange]:
    return list(
        session.scalars(
            select(ConnectorChange)
            .where(ConnectorChange.portfolio_id == portfolio_id)
            .order_by(ConnectorChange.id.desc())
            .limit(LISTED)
        )
    )


def last_of(session: Session, account_id: int, user_id: int) -> list[ConnectorChange]:
    """What the person's assistants last changed in the account and wasn't undone: all that one call
    changed (it has one time)."""
    standing = (
        select(ConnectorChange)
        .where(
            ConnectorChange.account_id == account_id,
            ConnectorChange.user_id == user_id,
            ConnectorChange.undone_at.is_(None),
        )
        .order_by(ConnectorChange.id.desc())
    )
    last = session.scalars(standing.limit(1)).first()
    if last is None:
        return []
    return list(session.scalars(standing.where(ConnectorChange.created_at == last.created_at)))


def standing(session: Session, changes: list[ConnectorChange]) -> set[int]:
    """The ids of those that can be undone: the account has what the change set, and no later one
    of the same setting stands (the same value may have been set again after another)."""
    found = set()
    for change in changes:
        account = session.get_one(Account, change.account_id)
        if change.undone_at is None and value_of(account, change.setting) == change.new_value:
            later = select(ConnectorChange.id).where(
                ConnectorChange.account_id == change.account_id,
                ConnectorChange.setting == change.setting,
                ConnectorChange.undone_at.is_(None),
                ConnectorChange.id > change.id,
            )
            if session.scalar(later.limit(1)) is None:
                found.add(change.id)
    return found


def undo(session: Session, change: ConnectorChange, account: Account, now: datetime) -> None:
    """Put back what was there. `account` is held (`held`), and the portfolio locked."""
    if change.id not in standing(session, [change]):
        raise ChangedSinceError
    put(session, account, change.setting, change.old_value)
    change.undone_at = now
