"""`tik import FILE` for a Pensia-net or Gemel-net track file (the CSVs from data.gov.il or the
asset-mix XML from the Pensia-net site, downloaded by hand: see `tik.marketdata.pension_tracks`).
Track data is public and shared, so no portfolio is needed. Like a report, it shows what it
would do and asks before writing."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from tik.access import local_user
from tik.config import Settings
from tik.db import lock
from tik.db.migrate import migrate
from tik.db.session import open_database
from tik.marketdata import pension_tracks as pt
from tik.reconcile.track_estimate import derive_all_track_estimates

Ask = Callable[[str], str]
Out = Callable[[str], None]


def describe(found: pt.TrackPreview) -> str:
    what = (
        f"asset mix of pension tracks ({found.dataset.value})"
        if found.file_type == "mix"
        else f"{found.dataset.value} tracks"
    )
    changed = "fund" if found.file_type == "mix" else "name or description"
    updated = (
        f"\n{found.updated_tracks} stored track(s) with a new {changed}"
        if found.updated_tracks
        else ""
    )
    return (
        f"{what}: {found.tracks} track(s) ({found.new_tracks} new), "
        f"{found.months} month(s) {found.first_month:%m/%Y} - {found.last_month:%m/%Y}\n"
        f"{found.rows} track-month(s): {found.new} new, {found.equal} already stored and equal, "
        f"{found.differing} already stored with other values (replaced when saved)"
        f"{updated}"
    )


def run(paths: Sequence[Path], settings: Settings, ask: Ask, out: Out, assume_yes: bool) -> int:
    """Import each track file; return how many were handled (stored, or nothing new in them)."""
    held = lock.held_elsewhere(settings.lock_path)
    if held is not None:
        raise SystemExit(
            f"the data directory is in use on {held.hostname}; can't import "
            f"(if it isn't, delete {settings.lock_path})"
        )
    migrate(settings)
    db = open_database(settings)
    if db.read_only:  # pragma: no cover - another machine took the lock in between
        db.close()
        raise SystemExit("the data directory is locked by another machine; can't import")
    handled = 0
    try:
        with db.sessions() as session:
            for path in paths:
                out(f"\n== {path.name}")
                try:
                    data = path.read_bytes()
                    found = pt.preview(session, data)
                    out(describe(found))
                    if found.changes == 0:
                        out("no changes")
                        handled += 1
                        continue
                    if found.first_differing is not None:
                        track, month = found.first_differing
                        out(f"first difference: track {track}, {month:%m/%Y}")
                    if not (assume_yes or ask("Commit? [y/N] ").strip().lower() in ("y", "yes")):
                        out("skipped: not approved")
                        continue
                    pt.commit(session, settings, data, user_id=local_user(session).id)
                    derive_all_track_estimates(session)
                    session.commit()
                    out("committed")
                    handled += 1
                except (pt.TrackError, OSError) as e:
                    session.rollback()
                    out(f"skipped: {e}")
    finally:
        db.close()
    out(f"\n{handled} of {len(paths)} track file(s) imported")
    return handled
