"""The assistants a person connected to their portfolios: which are open, and ending them. What they
may do and how they sign in is `tik.connector`.

A connection is open while the person's sessions are the ones it was agreed in ("sign out on all
devices" ends it), for a year after they agreed and for 90 days after it was last used. Whether the
person may still sign in and open the portfolio is checked beside it, on every request."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, and_, delete, func, select, update
from sqlalchemy.orm import Session

from tik.db.models import Connection, ConnectorCode, ConnectorToken, User

LONGEST = timedelta(days=365)  # after the person agreed
UNUSED = timedelta(days=90)


def is_open(now: datetime) -> ColumnElement[bool]:
    """The condition on a `Connection` joined with its `User`."""
    return and_(
        Connection.session_version == User.session_version,
        Connection.agreed_at > now - LONGEST,
        func.coalesce(Connection.last_used_at, Connection.agreed_at) > now - UNUSED,
    )


def lock_user(session: Session, user_id: int) -> None:
    """Hold the person's row until the transaction ends, so that whatever makes, renews, changes or
    ends their connections runs one at a time, and the second sees what the first did. On SQLite,
    which has no row locks, a no-op UPDATE takes the database's write lock (`lock_portfolio`)."""
    if session.get_bind().dialect.name == "sqlite":
        session.execute(update(User).where(User.id == user_id).values(id=User.id))
        return
    session.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))


def end(session: Session, connection_id: int) -> None:
    """Disconnect: its tokens and codes go with it (the database cascades; said here too, for the
    session's sake)."""
    for table in (ConnectorToken, ConnectorCode):
        session.execute(delete(table).where(table.connection_id == connection_id))
    session.execute(delete(Connection).where(Connection.id == connection_id))


def end_all(session: Session, user_id: int, portfolio_id: int | None = None) -> None:
    """End the person's connections, and the codes that would make one: all (those to the demo too),
    or a portfolio's."""
    lock_user(session, user_id)
    mine = select(Connection.id).where(Connection.user_id == user_id)
    codes = delete(ConnectorCode).where(ConnectorCode.user_id == user_id)
    if portfolio_id is not None:
        mine = mine.where(Connection.portfolio_id == portfolio_id)
        codes = codes.where(ConnectorCode.portfolio_id == portfolio_id)
    session.execute(codes)
    for connection_id in session.scalars(mine).all():
        end(session, connection_id)


def details_allowed(session: Session, portfolio_id: int) -> dict[int, datetime]:
    """Who has an open connection that may read the portfolio's full details, by user id, and since
    when: for its managers."""
    now = datetime.now(UTC)
    rows = session.execute(
        select(Connection.user_id, Connection.details_since)
        .join(User, User.id == Connection.user_id)
        .where(
            Connection.portfolio_id == portfolio_id,
            Connection.details_since.is_not(None),
            is_open(now),
        )
    )
    found: dict[int, datetime] = {}
    for user_id, since in rows:
        if since is not None:
            found[user_id] = min(found.get(user_id, since), since)
    return found
