"""What track-file commits replaced, and putting it back (the operator's tool: `tik
shared-history`).

A commit that replaces a `pension_track_months` row, or a month of `pension_track_mix` lines,
keeps what it held (`old`) and what the file wrote (`new`) in a history row with the file's
sha256, the user and the time. `restore` swaps a month back to `old` only while the month still
holds exactly what the file wrote; a month a newer file (or an earlier restore) changed is
skipped and named, never overwritten. `undo` is the mirror (back to `new` while the month holds
`old`). A month already at the target is left alone, so repeating a restore changes nothing. Mix
months are swapped as a whole set of lines. Each restore or undo that changed something is logged
in `SharedHistoryLog`, which is never a source of values.

When a file was committed more than once, its latest commit (the newest `at`) is the one that is
restored. Maya price and fee files never replace a stored value (they are refused when they
disagree), so they have nothing to restore."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.models import (
    PensionTrackMix,
    PensionTrackMixHistory,
    PensionTrackMonth,
    PensionTrackMonthHistory,
    SharedHistoryLog,
)
from tik.marketdata.pension_tracks import VALUE_COLUMNS, MixLine

Lines = dict[tuple[int, int], MixLine]


@dataclass(frozen=True, slots=True)
class FileHistory:
    sha256: str
    action: str  # "replace" (a commit), "restore" or "undo"
    months: int
    user_id: int | None
    at: datetime


@dataclass(slots=True)
class Restored:
    changed: int = 0  # months swapped
    already: int = 0  # months already at the target values
    skipped: list[tuple[str, int, date]] = field(default_factory=list)  # kind, track, month

    @property
    def found(self) -> bool:
        return bool(self.changed or self.already or self.skipped)


def listing(session: Session) -> list[FileHistory]:
    """Every commit that replaced months or asset mixes, and every restore or undo, oldest first
    (by time, then in the order they were recorded)."""
    commits: dict[tuple[str, datetime], tuple[set[tuple[str, int, date]], int | None, int]] = {}
    for kind, model in (("month", PensionTrackMonthHistory), ("mix", PensionTrackMixHistory)):
        for row in session.execute(
            select(
                model.file_sha256, model.at, model.track_id, model.month, model.user_id, model.id
            ).order_by(model.id)
        ):
            sha, at, track, month, user, rid = row
            months, first_user, first_id = commits.get((sha, at), (set(), user, rid))
            months.add((kind, track, month))
            commits[(sha, at)] = (months, first_user, min(first_id, rid))
    entries: list[tuple[datetime, int, int, FileHistory]] = [
        (at, 0, rid, FileHistory(sha, "replace", len(months), user, at))
        for (sha, at), (months, user, rid) in commits.items()
    ]
    for log in session.scalars(select(SharedHistoryLog)):
        entries.append(
            (
                log.at,
                1,
                log.id,
                FileHistory(log.file_sha256, log.action, log.months, log.user_id, log.at),
            )
        )
    return [e[3] for e in sorted(entries, key=lambda e: e[:3])]


def _latest(
    session: Session,
    model: type[PensionTrackMonthHistory] | type[PensionTrackMixHistory],
    sha256: str,
) -> datetime | None:
    return session.scalar(select(func.max(model.at)).where(model.file_sha256 == sha256))


def restore(
    session: Session,
    settings: Settings,
    sha256: str,
    user_id: int | None = None,
    *,
    undo: bool = False,
    now: datetime | None = None,
) -> Restored:
    """Put back what `sha256`'s latest commit replaced (with `undo`: what it wrote again), month
    by month, as the module says. Takes a backup before the first write. Doesn't commit the
    session."""
    result = Restored()
    backed_up = False
    when = now or datetime.now(UTC)

    def before_write() -> None:
        nonlocal backed_up
        if not backed_up:
            backup_database(session, settings, "tracks")
            backed_up = True

    at = _latest(session, PensionTrackMonthHistory, sha256)
    if at is not None:
        for h in session.scalars(
            select(PensionTrackMonthHistory)
            .where(
                PensionTrackMonthHistory.file_sha256 == sha256, PensionTrackMonthHistory.at == at
            )
            .order_by(PensionTrackMonthHistory.id)
        ):
            old = tuple(getattr(h, f"old_{c}") for c in VALUE_COLUMNS)
            new = tuple(getattr(h, f"new_{c}") for c in VALUE_COLUMNS)
            source, target = (old, new) if undo else (new, old)
            month = session.get(PensionTrackMonth, (h.track_id, h.month))
            current = tuple(getattr(month, c) for c in VALUE_COLUMNS) if month else None
            if month is None or (current != source and current != target):
                result.skipped.append(("month", h.track_id, h.month))
            elif current == target:
                result.already += 1
            else:
                before_write()
                for c, v in zip(VALUE_COLUMNS, target, strict=True):
                    setattr(month, c, v)
                result.changed += 1
    _restore_mixes(session, sha256, undo, result, before_write)
    if result.changed:
        session.add(
            SharedHistoryLog(
                action="undo" if undo else "restore",
                file_sha256=sha256,
                months=result.changed,
                user_id=user_id,
                at=when,
            )
        )
    session.flush()
    return result


def _restore_mixes(
    session: Session,
    sha256: str,
    undo: bool,
    result: Restored,
    before_write: Callable[[], None],
) -> None:
    at = _latest(session, PensionTrackMixHistory, sha256)
    if at is None:
        return
    sides: dict[tuple[int, date], dict[str, Lines]] = {}
    for h in session.scalars(
        select(PensionTrackMixHistory)
        .where(PensionTrackMixHistory.file_sha256 == sha256, PensionTrackMixHistory.at == at)
        .order_by(PensionTrackMixHistory.id)
    ):
        sides.setdefault((h.track_id, h.month), {"old": {}, "new": {}})[h.side][
            (h.group_code, h.code)
        ] = MixLine(h.name, h.group_name, h.amount_k, h.pct)
    for key, both in sides.items():
        source, target = (both["old"], both["new"]) if undo else (both["new"], both["old"])
        current: Lines = {
            (r.group_code, r.code): MixLine(r.name, r.group_name, r.amount_k, r.pct)
            for r in session.scalars(
                select(PensionTrackMix).where(
                    PensionTrackMix.track_id == key[0], PensionTrackMix.month == key[1]
                )
            )
        }
        if current == target:
            result.already += 1
        elif current != source:
            result.skipped.append(("mix", key[0], key[1]))
        else:
            before_write()
            session.execute(
                delete(PensionTrackMix).where(
                    PensionTrackMix.track_id == key[0], PensionTrackMix.month == key[1]
                )
            )
            session.flush()
            for (group, code), line in target.items():
                session.add(
                    PensionTrackMix(
                        track_id=key[0],
                        month=key[1],
                        group_code=group,
                        code=code,
                        name=line.name,
                        group_name=line.group_name,
                        amount_k=line.amount_k,
                        pct=line.pct,
                    )
                )
            result.changed += 1
