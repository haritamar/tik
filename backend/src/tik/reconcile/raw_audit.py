"""Committed imports whose raw file is missing from the raw store.

A rebuild re-imports from the raw files, so a missing one is lost history. A derived row set (an
arrival, an unreported period, a track's months) has no raw file by design; staged and discarded
imports aren't history.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.enums import ImportStatus
from tik.db.models import Import
from tik.ingest.raw_store import raw_store
from tik.reconcile.track_estimate import DERIVED_PARSERS


@dataclass(frozen=True)
class MissingRaw:
    import_id: int
    institution: str
    file_name: str
    imported_on: date
    account_id: int | None = None
    portfolio_id: int | None = None


def raw_audit(
    session: Session, settings: Settings, portfolio_id: int | None = None
) -> list[MissingRaw]:
    store = raw_store(settings)
    # One portfolio (Data Health, hosted: a page view): ask the store about its own files only,
    # a metadata request each, not a listing of everyone's, and none for a file already found
    # (`has_kept`, old#556). The whole store (a rebuild's check): one listing.
    present = set(store.list()) if portfolio_id is None else None
    checked: dict[str, bool] = {}
    missing = []
    query = select(Import).where(Import.status == ImportStatus.COMMITTED).order_by(Import.id)
    if portfolio_id is not None:
        query = query.where(Import.portfolio_id == portfolio_id)
    for imp in session.scalars(query):
        if not imp.raw_path and imp.parser_version in DERIVED_PARSERS:
            continue
        if present is None:
            if imp.raw_path not in checked:
                checked[imp.raw_path] = bool(imp.raw_path) and store.has_kept(imp.raw_path)
            found = checked[imp.raw_path]
        else:
            found = imp.raw_path in present
        if not found:
            missing.append(
                MissingRaw(
                    imp.id,
                    imp.institution.value if imp.institution else "-",
                    imp.file_name,
                    imp.imported_at.date(),
                    imp.account_id,
                    imp.portfolio_id,
                )
            )
    return missing
