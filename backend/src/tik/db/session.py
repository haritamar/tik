"""Engine and session setup.

SQLite runs with journal_mode=DELETE (WAL's -wal/-shm files sync badly with cloud folders) and
foreign keys enforced. When another machine holds the data dir lock, the DB opens read-only.
With TIK_DB_READ_ONLY (`Settings.db_read_only`) it always opens read-only, and on Postgres every
transaction is read-only in the server itself, so no command can write (old#581).
"""

from __future__ import annotations

import logging
import sqlite3
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from tik.config import Settings
from tik.db import lock

log = logging.getLogger(__name__)


def sqlite_path(db_url: str) -> Path | None:
    """The file path of a SQLite URL, or None for other backends and in-memory DBs."""
    url = make_url(db_url)
    if url.get_backend_name() != "sqlite" or url.database in (None, "", ":memory:"):
        return None
    return Path(url.database)


def make_engine(db_url: str, *, read_only: bool = False, hide_parameters: bool = False) -> Engine:
    if make_url(db_url).get_backend_name() != "sqlite":
        # Neon closes idle connections (and suspends the database after a few minutes), so a
        # pooled connection may be dead: check each one before use, and retire them early.
        engine = create_engine(
            db_url, pool_pre_ping=True, pool_recycle=240, hide_parameters=hide_parameters
        )
        if read_only:
            _read_only_transactions(engine)
        return engine

    path = sqlite_path(db_url)
    if path is None:  # in-memory
        engine = create_engine(db_url)
    elif read_only:
        # Quote the path into a file: URI so ?, # and % in folder names can't change its meaning.
        uri = f"file:{urllib.parse.quote(str(path.resolve()))}?mode=ro"
        engine = create_engine(
            "sqlite://", creator=lambda: sqlite3.connect(uri, uri=True, check_same_thread=False)
        )
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(db_url)

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        if not read_only:
            cursor.execute("PRAGMA journal_mode=DELETE")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


def _read_only_transactions(engine: Engine) -> None:
    """Make every transaction on a Postgres engine read-only in the server: a write then fails
    there (`ReadOnlySqlTransaction`), whatever code issues it. Per transaction, not per session
    (`SET SESSION CHARACTERISTICS`): Neon's pooled endpoint is PgBouncer in transaction mode, where
    a session setting may not hold for the next transaction, and would stay on a server
    connection that other clients (the app) then use. `SET TRANSACTION` ends with its own
    transaction, which the pooler keeps on one server connection. The query after it takes the
    transaction's snapshot, after which Postgres refuses `SET TRANSACTION READ WRITE`."""

    @event.listens_for(engine, "begin")
    def _begin_read_only(connection: Any) -> None:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        connection.exec_driver_sql("SELECT 1")


@dataclass
class Database:
    engine: Engine
    sessions: sessionmaker[Session]
    read_only: bool
    lock_path: Path | None

    def close(self) -> None:
        self.engine.dispose()
        if self.lock_path is not None:
            lock.release(self.lock_path)


def open_database(settings: Settings) -> Database:
    """Open the configured DB, taking the data dir lock for local SQLite files. Read-only
    (`settings.db_read_only`) takes no lock: it can't write."""
    read_only = settings.db_read_only
    lock_path: Path | None = None
    if not read_only and sqlite_path(settings.db_url) is not None:
        result = lock.acquire(settings.lock_path)
        read_only = result.read_only
        if result.holder is not None:
            log.warning(
                "data directory is in use on %s (pid %d); opening read-only. If that machine is "
                "no longer using it, delete %s and restart.",
                result.holder.hostname,
                result.holder.pid,
                settings.lock_path,
            )
        if result.acquired:
            lock_path = settings.lock_path
    engine = make_engine(settings.db_url, read_only=read_only)
    return Database(
        engine=engine,
        sessions=sessionmaker(engine, expire_on_commit=False),
        read_only=read_only,
        lock_path=lock_path,
    )
