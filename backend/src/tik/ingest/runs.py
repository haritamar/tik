"""Approving staged files together (old#502): the run's database side. The user approves the files
they saw (each with the token of the preview they saw); `start_run` records them as an
`ImportRun`, in the order they are to be saved, and the import worker (`tik.api.import_queue`)
saves them one by one, each as a commit of its own. The run's progress (how many are saved, which
were not and why) is committed with every file, so a page reads it mid-run, and a worker that
dies leaves a run the next worker carries on with: a file saved is not in the run any more.

Nothing here parses or saves a report; the worker does, with the checks `commit_import` makes."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import ImportStatus, ReportKind
from tik.db.models import Import, ImportRun
from tik.ingest.staging import Preview

# Codes of a file not saved, besides the ones a refused commit has (`import_blocked`,
# `needs_answer`, `would_replace_rows`, `confirm_removals`, `preview_changed`,
# `replaced_since_staged`).
NOT_FOUND = "import_not_found"  # not a file of this portfolio
NOT_STAGED = "import_not_staged"  # discarded or already saved, or not read yet
COMMIT_FAILED = "commit_failed"  # something unexpected: it is in the error log
NOT_ALLOWED = "not_allowed"  # the user who approved no longer manages the portfolio


def to_confirm(imp: Import) -> bool:
    """Whether its dates are tik's suggestion, for the user to confirm (not a blocker)."""
    summary = imp.summary_json or {}
    if imp.report_kind is ReportKind.HOLDINGS:
        return summary.get("as_of_source") == "file"
    return summary.get("period_source") == "suggested"


def not_ready(imp: Import, preview: Preview) -> tuple[str, str] | None:
    """Why a file can't be approved together with others (an error code and its message), or
    None: it has nothing left to ask and removes or rewrites nothing already saved."""
    if preview.blockers:
        return "import_blocked", "; ".join(preview.blockers)
    if to_confirm(imp):
        return "needs_answer", "the dates are to be confirmed first"
    if preview.check is not None and preview.check.differences:
        return "needs_answer", "a total that its document states doesn't agree with its rows"
    if preview.sales is not None and preview.sales.asks:
        return "needs_answer", "some of its sales were asked about, so it is saved by itself"
    if preview.replaces_rows:
        return "would_replace_rows", "saving it would remove or rewrite something already saved"
    return None


def saving_order(imports: Iterable[Import]) -> list[Import]:
    """The order files approved together are saved in: transactions before holdings; transactions
    by the start then the end of their period, holdings by their date; then the older upload."""

    def key(imp: Import) -> tuple[int, str, str, int]:
        if imp.report_kind is ReportKind.HOLDINGS:
            return (1, imp.as_of.isoformat() if imp.as_of else "", "", imp.id)
        return (
            0,
            imp.period_from.isoformat() if imp.period_from else "",
            imp.period_to.isoformat() if imp.period_to else "",
            imp.id,
        )

    return sorted(imports, key=key)


def active_run(session: Session, portfolio_id: int | None = None) -> ImportRun | None:
    """The oldest run not finished (of this portfolio, or of any: the worker's)."""
    query = select(ImportRun).where(ImportRun.finished_at.is_(None))
    if portfolio_id is not None:
        query = query.where(ImportRun.portfolio_id == portfolio_id)
    return session.scalars(query.order_by(ImportRun.id).limit(1)).first()


def latest_run(session: Session, portfolio_id: int) -> ImportRun | None:
    return session.scalars(
        select(ImportRun)
        .where(ImportRun.portfolio_id == portfolio_id)
        .order_by(ImportRun.id.desc())
        .limit(1)
    ).first()


def start_run(
    session: Session,
    portfolio_id: int,
    user_id: int | None,
    approved: Sequence[tuple[int, str]],
    now: datetime | None = None,
) -> ImportRun:
    """Record a run of the files approved (`(import id, the preview token seen)`; a repeated id
    counts once). A file that is not one of the portfolio's, or not staged, is listed as not
    saved; the rest are put in the order they are saved. A run left with nothing to save is
    finished at once. The caller holds the portfolio and commits."""
    now = now or datetime.now(UTC)
    wanted: dict[int, str] = {}
    for import_id, seen in approved:
        wanted.setdefault(import_id, seen)
    found = {
        imp.id: imp
        for imp in session.scalars(
            select(Import).where(Import.id.in_(wanted), Import.portfolio_id == portfolio_id)
        )
    }
    not_saved: list[dict[str, Any]] = []
    ready: list[Import] = []
    for import_id in wanted:
        imp = found.get(import_id)
        if imp is None:
            not_saved.append({"id": import_id, "file_name": "", "code": NOT_FOUND})
        elif imp.status is not ImportStatus.STAGED or imp.commit_run_id is not None:
            not_saved.append({"id": import_id, "file_name": imp.file_name, "code": NOT_STAGED})
        else:
            ready.append(imp)
    run = ImportRun(
        portfolio_id=portfolio_id,
        user_id=user_id,
        created_at=now,
        count=len(wanted),
        saved=0,
        not_saved=not_saved,
        finished_at=None if ready else now,
    )
    session.add(run)
    session.flush()
    for place, imp in enumerate(saving_order(ready)):
        imp.commit_run_id, imp.commit_seen, imp.commit_order = run.id, wanted[imp.id], place
    return run


def next_file(session: Session, run: ImportRun) -> Import | None:
    """The next file of the run still to be handled, in saving order."""
    return session.scalars(
        select(Import)
        .where(Import.commit_run_id == run.id)
        .order_by(Import.commit_order, Import.id)
        .limit(1)
    ).first()


COMMIT_ATTEMPTS = "commit_attempts"  # in summary_json: how often this run has tried to save it


def _clear(imp: Import) -> None:
    """Out of the run, with its count of attempts: a later run starts again from none (its first
    save takes the backup, and earlier refusals never count as a worker dying)."""
    imp.commit_run_id = imp.commit_seen = imp.commit_order = None
    if imp.summary_json and COMMIT_ATTEMPTS in imp.summary_json:
        imp.summary_json = {k: v for k, v in imp.summary_json.items() if k != COMMIT_ATTEMPTS}


def saved_file(run: ImportRun, imp: Import) -> None:
    """The file was saved: counted, and no longer in the run. The caller commits it with the
    save itself, so a worker that dies has either saved it and counted it, or neither."""
    run.saved += 1
    _clear(imp)


def left_file(run: ImportRun, imp: Import, code: str) -> None:
    """The file was not saved (`code` says why); it stays as it is, out of the run."""
    run.not_saved = [*run.not_saved, {"id": imp.id, "file_name": imp.file_name, "code": code}]
    _clear(imp)


def stop(session: Session, run: ImportRun, code: str) -> None:
    """End the run with the files it hasn't handled left as they are, each listed with `code`."""
    for imp in session.scalars(
        select(Import).where(Import.commit_run_id == run.id).order_by(Import.commit_order)
    ):
        left_file(run, imp, code)
    finish(session, run)


def finish(session: Session, run: ImportRun, now: datetime | None = None) -> None:
    """The run is done. Whatever still says it is in it is let go (nothing should), with its
    count of attempts, so a later run of it starts again from none."""
    for imp in session.scalars(select(Import).where(Import.commit_run_id == run.id)):
        _clear(imp)
    run.finished_at = now or datetime.now(UTC)
