"""A consistent copy of the SQLite database before a write that is hard to undo."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.session import sqlite_path

BACKUPS_KEPT = 30  # per kind, so frequent small answers don't push out the rarer big backups
KINDS = ("import", "answer", "maya", "rebuild", "tracks", "delete")  # why a backup was taken


def _database_file(settings: Settings) -> Path | None:
    path = sqlite_path(settings.db_url)
    return path if path is not None and path.exists() else None


def takes_backups(settings: Settings) -> bool:
    """Whether `backup_database` copies this database: only a SQLite file, never Postgres."""
    return _database_file(settings) is not None


def backup_database(session: Session, settings: Settings, kind: str = "import") -> Path | None:
    """Copy the SQLite DB to backups/ (consistent online copy, named `tik-<kind>-<time>.db`);
    keep the newest 30 of each kind. None when the database isn't a SQLite file. Errors
    propagate: the caller doesn't write after a failure."""
    if kind not in KINDS:
        raise ValueError(f"unknown backup kind {kind!r}")
    path = _database_file(settings)
    if path is None:
        return None
    session.flush()
    backups = settings.backups_dir
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target = backups / f"tik-{kind}-{stamp}.db"
    src = sqlite3.connect(path)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    # Backups from before kinds existed (`tik-<time>.db`) were all import backups.
    same = [
        *backups.glob(f"tik-{kind}-*.db"),
        *(backups.glob("tik-[0-9]*.db") if kind == "import" else []),
    ]
    for old in sorted(same, key=lambda p: p.stem.rsplit("-", 1)[-1])[:-BACKUPS_KEPT]:
        old.unlink()
    return target
