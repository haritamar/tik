"""A cheap token that changes whenever the database is written, by any process, so the UI can
refetch what it shows after a CLI import or refresh."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from tik.api.deps import SessionDep, SettingsDep, UserDep
from tik.db.session import sqlite_path

router = APIRouter(tags=["data"])


class DataVersionOut(BaseModel):
    version: str = Field(description="opaque: it differs from the last one when data changed")


def version_of(db_url: str, session: Session | None = None) -> str:
    """SQLite: the database header's file change counter (bytes 24-27, which a rollback-journal
    commit always increments, even an update that keeps the size and lands in the same mtime
    tick), and the modification time and size of the database file and its write-ahead log
    (every write, from any process, touches one of them). The counter relies on
    journal_mode=DELETE (`db/session.py`): in WAL mode it doesn't count each commit, so turning
    WAL on would weaken the Transactions totals cache.

    Postgres (given a `session`): `pg:N`, the one-row counter `data_version`, which deferred
    triggers bump once per committed transaction that wrote a table the figures read, from any
    process (`db/migration_util.py`, old#528). It moves exactly when the data does. A missing row or
    table (a database not yet migrated), or no session: "static", which is never cached."""
    if make_url(db_url).get_backend_name() == "postgresql":
        return _postgres_version(session)
    path = sqlite_path(db_url)
    if path is None:
        return "static"
    parts = []
    try:
        with path.open("rb") as f:
            f.seek(24)
            parts.append(f.read(4).hex() or "-")
    except OSError:
        parts.append("-")
    for file in (path, path.with_name(path.name + "-wal")):
        try:
            stat = file.stat()
            parts.append(f"{stat.st_mtime_ns}.{stat.st_size}")
        except OSError:
            parts.append("-")
    return ":".join(parts)


def _postgres_version(session: Session | None) -> str:
    if session is None:
        return "static"
    try:
        value = session.execute(text("SELECT value FROM data_version WHERE id = 1")).scalar()
    except Exception:  # the table isn't there yet: end the failed transaction, say "unknown"
        session.rollback()
        return "static"
    return "static" if value is None else f"pg:{value}"


@router.get("/data-version", operation_id="getDataVersion")
def get_data_version(settings: SettingsDep, session: SessionDep, _user: UserDep) -> DataVersionOut:
    return DataVersionOut(version=version_of(settings.db_url, session))
