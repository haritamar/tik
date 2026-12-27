"""App settings, read-only for now: where the data lives and how values are computed."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from tik import __version__
from tik.api.deps import SettingsDep, UserDep, database
from tik.api.schemas import SettingsOut
from tik.db.backup import takes_backups
from tik.db.session import Database
from tik.marketdata.cpi import Convention

router = APIRouter(tags=["settings"])


@router.get("/settings", operation_id="getSettings")
def get_settings(
    settings: SettingsDep, db: Annotated[Database, Depends(database)], _user: UserDep
) -> SettingsOut:
    """For signed-in callers only. Hosted, the server's directory isn't theirs to know."""
    data_dir = "" if settings.auth.sign_in else str(settings.data_dir)
    return SettingsOut(version=__version__, data_dir=data_dir, read_only=db.read_only,
                       cpi_convention=Convention.KNOWN.value,
                       rebuild_backup=takes_backups(settings))  # fmt: skip
