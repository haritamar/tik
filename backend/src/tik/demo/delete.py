"""Deleting a portfolio of invented data: its rows in every table and its raw files.

Only the demo, or a hidden portfolio (one being built, or the one a new demo replaced), can be
deleted this way: `delete_portfolio` refuses any other, whatever its name.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, Table, delete, false, or_, select, update
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.base import Base
from tik.db.enums import FeedbackStatus
from tik.db.models import ErrorLog, Import, Portfolio, PriceFile
from tik.ingest.raw_store import RawStore, raw_store
from tik.marketdata.price_files import raw_key

# What people sent or tik logged outlives the portfolio it was about: only the link goes.
KEPT = frozenset({"feedback", "error_log"})
SHA_LENGTH = 64  # a raw file's key is `<sha256><suffix>`


class NotADemoError(RuntimeError):
    pass


def _rows_of(table: Table, portfolio_id: int) -> ColumnElement[bool] | None:
    """Which rows of the table are the portfolio's: those that point at it, or at a row of its
    (an account, an import, a tag). None for a table that nothing ties to a portfolio."""
    if table.name == Portfolio.__tablename__:
        return table.c.id == portfolio_id
    found = []
    for key in table.foreign_keys:
        parent = key.column.table
        if parent is table or parent.name in KEPT:
            continue
        theirs = _rows_of(parent, portfolio_id)
        if theirs is not None:
            found.append(key.parent.in_(select(key.column).where(theirs)))
    return or_(false(), *found) if found else None


def _wanted(session: Session, portfolio_id: int, key: str) -> bool:
    """Whether anything outside the portfolio needs the raw file: another portfolio's import or
    price file of the same bytes, or an open error that kept it."""
    sha = key[:SHA_LENGTH]
    others = (
        select(Import.id).where(Import.raw_path == key, Import.portfolio_id != portfolio_id),
        select(PriceFile.id).where(
            PriceFile.sha256 == sha,
            PriceFile.portfolio_id.is_distinct_from(portfolio_id),
        ),
        select(ErrorLog.id).where(
            ErrorLog.file_sha256 == sha, ErrorLog.status == FeedbackStatus.OPEN
        ),
    )
    return any(session.scalar(query.limit(1)) is not None for query in others)


def _delete_raw(session: Session, store: RawStore, portfolio_id: int, key: str) -> None:
    if _wanted(session, portfolio_id, key):
        return
    try:
        data = store.get(key)
    except OSError:  # already gone
        return
    session.rollback()  # no transaction stays open over the store's calls
    store.delete(key)
    if _wanted(session, portfolio_id, key):  # imported elsewhere meanwhile: put it back
        store.put(data, key[SHA_LENGTH:])


def delete_portfolio(session: Session, settings: Settings, portfolio_id: int) -> None:
    """Delete a demo or hidden portfolio and commit. The raw files go first: if this stops half
    way the portfolio is still there, hidden, for the next build to delete."""
    portfolio = session.get(Portfolio, portfolio_id, populate_existing=True)
    if portfolio is None:
        return
    if not portfolio.is_demo and portfolio.hidden_since is None:
        raise NotADemoError(f"portfolio {portfolio_id} isn't the demo")
    keys = {
        key
        for key in session.scalars(
            select(Import.raw_path).where(Import.portfolio_id == portfolio_id).distinct()
        )
        if key
    }
    keys |= {
        raw_key(sha)
        for sha in session.scalars(
            select(PriceFile.sha256).where(PriceFile.portfolio_id == portfolio_id)
        )
    }
    store = raw_store(settings)
    for key in sorted(keys):
        _delete_raw(session, store, portfolio_id, key)
    for table in reversed(Base.metadata.sorted_tables):
        theirs = _rows_of(table, portfolio_id)
        if theirs is None:
            continue
        if table.name in KEPT:
            session.execute(update(table).where(theirs).values(portfolio_id=None))
        else:
            session.execute(delete(table).where(theirs))
    session.commit()
    session.expire_all()
