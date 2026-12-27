"""Bring a database to the latest schema and sync seed data."""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.script.revision import RevisionError
from alembic.util.exc import CommandError
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.config import REPO_ROOT, Settings
from tik.db.enums import ImportStatus, SecurityKind
from tik.db.models import Import
from tik.db.seed import SeedResult, sync_seed_mappings
from tik.db.session import Database, open_database
from tik.importers.base import ReportFile
from tik.importers.detect import detect
from tik.importers.phoenix import TRACK_REPORTS
from tik.ingest.queue import mark_all_previews_due
from tik.ingest.raw_store import raw_store
from tik.marketdata.kinds import reclassify_all
from tik.marketdata.price_files import backfill_fund_fees, backfill_price_files
from tik.reconcile.typed_rows import derive_all_typed_rows

log = logging.getLogger(__name__)

ALEMBIC_INI = REPO_ROOT / "backend" / "alembic.ini"


@dataclass(frozen=True)
class MigrateResult:
    seed: SeedResult
    kinds: Counter[tuple[SecurityKind, SecurityKind]]  # securities reclassified, by (from, to)


class ReadOnlyError(RuntimeError):
    pass


class SchemaBehindError(RuntimeError):
    pass


class SchemaAheadError(RuntimeError):
    pass


def require_head(db: Database, settings: Settings, allow_ahead: bool = True) -> None:
    """Refuse a database whose schema is behind this code (hosted, the deploy migrates it before
    the app starts, and the app's own role can't). A database at head, or ahead of it (a revision
    this code doesn't know: a newer release migrated, and this one is being rolled back to),
    is served, though it may fail on what the migration changed: a migration need not work with
    the previous release (AGENTS.md, "Migrations"). A caller that can't tell how old its code is
    (a checkout on someone's computer) passes `allow_ahead=False` and gets SchemaAheadError."""
    script = ScriptDirectory.from_config(alembic_config(settings.db_url))
    with db.engine.connect() as connection:
        current = MigrationContext.configure(connection).get_current_revision()
    if current == script.get_current_head():
        return
    if current is not None:
        try:
            script.get_revision(current)
        except (RevisionError, CommandError):
            if not allow_ahead:
                raise SchemaAheadError(
                    "the database schema is newer than this version of tik"
                ) from None
            log.warning("the database schema is newer than this version of tik; serving it")
            return
    raise SchemaBehindError("the database schema is not at the latest revision; run `tik migrate`")


def alembic_config(db_url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["db_url"] = db_url
    return cfg


def backfill_track_names(session: Session, settings: Settings) -> int:
    """Give each committed yearly pension report import that lacks it the investment track its
    raw file names (None when it names none). A file that can't be read now is skipped, never a
    failed migrate. Idempotent; returns the imports filled in."""
    store = raw_store(settings)
    filled = 0
    for imp in session.scalars(
        select(Import).where(Import.status == ImportStatus.COMMITTED, Import.raw_path != "")
    ):
        summary = imp.summary_json or {}
        if (
            not (imp.parser_version or "").startswith(TRACK_REPORTS)
            or "track_name" in summary
            or not store.has(imp.raw_path)
        ):
            continue
        try:
            file = ReportFile(imp.file_name, store.get(imp.raw_path))
            name = detect(file).parse(file).track_name
        except Exception:
            continue
        imp.summary_json = {**summary, "track_name": name}
        filled += 1
    return filled


def migrate(settings: Settings) -> MigrateResult:
    db = open_database(settings)
    try:
        if settings.db_read_only:
            raise ReadOnlyError("the database is open read-only (TIK_DB_READ_ONLY)")
        if db.read_only:
            raise ReadOnlyError("the database is open read-only (locked by another machine)")
        command.upgrade(alembic_config(settings.db_url), "head")
        with db.sessions.begin() as session:
            seed = sync_seed_mappings(session)
            # Every run (each deploy migrates): what the stored previews were computed from may
            # read differently, and one an older release stored that this one can't read is
            # recomputed too.
            mark_all_previews_due(session)
            backfill_price_files(session, settings)
            backfill_fund_fees(session, settings)
            kinds = reclassify_all(session)
            backfill_track_names(session, settings)
            derive_all_typed_rows(session)
            return MigrateResult(seed, kinds)
    finally:
        db.close()
