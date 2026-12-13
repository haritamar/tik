"""Deleting a portfolio of invented data: its rows in every table and its raw files.

Only the demo, or a hidden portfolio (one being built, or the one a new demo replaced), can be
deleted this way: `delete_portfolio` refuses any other, whatever its name.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, Table, and_, delete, false, or_, select, true, update
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.base import Base
from tik.db.enums import FeedbackStatus, ImportStatus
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


def rows_of_others(table: Table, portfolio_ids: Iterable[int]) -> ColumnElement[bool]:
    """Which rows of the table are none of the portfolios': another's, or tied to no portfolio."""
    theirs = [_rows_of(table, portfolio_id) for portfolio_id in portfolio_ids]
    # IS NOT, as a row whose link is NULL matches neither a condition nor its opposite.
    return and_(true(), *(rows.is_not(true()) for rows in theirs if rows is not None))


@dataclass(frozen=True)
class _Deleting:
    """The portfolio being deleted: its id, and since when it is hidden. The id alone isn't enough:
    once another deletion has finished it, `tik copy-db` can copy a portfolio with the same id (and
    SQLite can give the id to a new one)."""

    id: int
    since: datetime

    def is_it(self) -> ColumnElement[bool]:
        return and_(Portfolio.id == self.id, Portfolio.hidden_since == self.since)


def _wanted(session: Session, ours: _Deleting | None, key: str) -> bool:
    """Whether anything outside the portfolio needs the raw file: another portfolio's import or
    price file of the same bytes, or an open error that kept it. None for a portfolio that is gone:
    then any import or price file counts, as it does once another portfolio has the id."""
    sha = key[:SHA_LENGTH]
    imports = select(Import.id).where(Import.raw_path == key)
    price_files = select(PriceFile.id).where(PriceFile.sha256 == sha)
    if ours is not None:
        # In the same statement as the rows it leaves out, so nothing changes in between.
        own = select(Portfolio.id).where(ours.is_it())
        imports = imports.where(Import.portfolio_id.not_in(own))
        price_files = price_files.where(
            or_(PriceFile.portfolio_id.is_(None), PriceFile.portfolio_id.not_in(own))
        )
    others = (
        imports,
        price_files,
        select(ErrorLog.id).where(
            ErrorLog.file_sha256 == sha, ErrorLog.status == FeedbackStatus.OPEN
        ),
    )
    return any(session.scalar(query.limit(1)) is not None for query in others)


def _delete_raw(session: Session, store: RawStore, ours: _Deleting | None, key: str) -> None:
    while not _wanted(session, ours, key):
        try:
            data = store.get(key)
        except FileNotFoundError:  # already gone
            return
        session.rollback()  # no transaction stays open over the store's calls
        store.delete(key)
        if not _wanted(session, ours, key):
            return
        session.rollback()
        # Imported elsewhere meanwhile: put it back, and look again, as what needed it may be gone.
        store.put(data, key[SHA_LENGTH:])


def _delete_unnamed(session: Session, store: RawStore, keys: Iterable[str]) -> None:
    """Delete the files of a portfolio that is gone, unless something needs them. No later build
    knows of them, so an error about one doesn't keep the others: the first is raised at the end."""
    errors = []
    for key in keys:
        try:
            _delete_raw(session, store, None, key)
        except Exception as error:
            session.rollback()
            errors.append(error)
    if errors:
        raise errors[0]


def note_raw_file(portfolio_id: int, key: str) -> Import:
    """A row that says the portfolio has this raw file and nothing else: a discarded import, which
    no check, list or rebuild reads. `delete_portfolio` deletes the files such rows name."""
    return Import(
        portfolio_id=portfolio_id,
        file_name="raw file to delete",
        file_sha256=key[:SHA_LENGTH],
        raw_path=key,
        imported_at=datetime.now(UTC),
        status=ImportStatus.DISCARDED,
    )


def _unlink_kept(session: Session, portfolio_id: int) -> None:
    for table in Base.metadata.sorted_tables:
        if table.name in KEPT:
            rows = table.c.portfolio_id == portfolio_id
            session.execute(update(table).where(rows).values(portfolio_id=None))


def delete_portfolio(
    session: Session,
    settings: Settings,
    portfolio_id: int,
    stored: Iterable[str] = (),
    *,
    only_hidden: bool = False,
) -> None:
    """Delete a demo or hidden portfolio and commit. First its rows, leaving only a note of each
    raw file; then the files; then the notes and the portfolio. Stopped before that last step, what
    is left is hidden, holds nothing a rebuild would read, and is finished by the next build.

    Then each file once more: of two deletions at work at once (one of a build that lost its lock),
    each keeps a file that the other's portfolio names. So each looks again once its own names are
    gone, and the later of the two finds none.

    `stored`: the raw files the caller may have stored for it, deleted when the portfolio is gone:
    another build can delete it, with its notes, before the file is stored. While the portfolio is
    there, its rows name every file, but the one there can be another that was copied over its id.

    `only_hidden`: the caller knows the portfolio as a hidden one, so one that isn't hidden has
    only its id (`tik copy-db` copied it after another deletion finished the hidden one): the
    caller's is gone, and this one is left alone. The same can happen while the files are deleted,
    so the last step looks again, and deletes nothing when the id is another portfolio's.

    The portfolio's row is locked while its notes are written and while it is deleted, so of two
    builds deleting one portfolio neither leaves the other a note that points at nothing. A request
    that still saw the demo can commit feedback or an error about it between the two: the last step
    takes the link off those too, under the lock, which keeps out any later one."""
    portfolio = session.get(Portfolio, portfolio_id, populate_existing=True, with_for_update=True)
    if portfolio is None or (only_hidden and portfolio.hidden_since is None):
        session.rollback()  # the other portfolio's lock isn't kept over the store's calls
        _delete_unnamed(session, raw_store(settings), stored)
        return
    if not portfolio.is_demo and portfolio.hidden_since is None:
        raise NotADemoError(f"portfolio {portfolio_id} isn't the demo")
    portfolio.is_demo = False
    portfolio.hidden_since = portfolio.hidden_since or datetime.now(UTC)
    ours = _Deleting(portfolio_id, portfolio.hidden_since)
    paths = select(Import.raw_path).where(Import.portfolio_id == portfolio_id)
    files = select(PriceFile.sha256).where(PriceFile.portfolio_id == portfolio_id)
    keys = sorted(
        {key for key in session.scalars(paths) if key}
        | {raw_key(sha) for sha in session.scalars(files)}
    )
    _unlink_kept(session, portfolio_id)
    for table in reversed(Base.metadata.sorted_tables):
        theirs = _rows_of(table, portfolio_id)
        if theirs is None or table.name in KEPT or table.name == Portfolio.__tablename__:
            continue
        session.execute(delete(table).where(theirs))
    session.expire_all()
    session.add_all([note_raw_file(portfolio_id, key) for key in keys])
    session.commit()
    store = raw_store(settings)
    for key in keys:
        _delete_raw(session, store, ours, key)
    still_ours = select(Portfolio.id).where(ours.is_it()).with_for_update()
    if session.scalar(still_ours) is not None:
        _unlink_kept(session, portfolio_id)
        session.execute(delete(Import).where(Import.portfolio_id == portfolio_id))
        session.execute(delete(Portfolio).where(Portfolio.id == portfolio_id))
    session.commit()
    session.expire_all()
    _delete_unnamed(session, store, sorted({*keys, *stored}))
