"""Writes that would race a running rebuild answer 409 `rebuild_running`: the rebuild replaces
the imported rows in one transaction, so anything changed meanwhile would be lost or refused.
One dependency, added to every such route."""

from __future__ import annotations

from fastapi import Depends
from sqlalchemy import select

from tik.api.deps import SessionDep
from tik.api.errors import ApiError
from tik.db.enums import JobKind, JobStatus
from tik.db.models import Job


def rebuild_active(session: SessionDep) -> bool:
    """A rebuild that is running (locally this process's: a row an earlier process left is dead)."""
    from tik.api.routes.marketdata import is_live  # it imports this module too

    jobs = session.scalars(
        select(Job).where(
            Job.kind == JobKind.REBUILD, Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING])
        )
    )
    return any(is_live(job) for job in jobs)


def no_rebuild(session: SessionDep) -> None:
    if rebuild_active(session):
        raise ApiError(
            409, "rebuild_running", "tik is rebuilding from your files; try again when it is done"
        )


NoRebuild = Depends(no_rebuild)
