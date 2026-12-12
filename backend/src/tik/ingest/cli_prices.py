"""`tik import FILE` for a Maya price file: a fund's price history, downloaded by hand (see
`tik.marketdata.maya`). The prices are market data, but, as in the API, the file must be for a
fund the portfolio holds: a security that only another portfolio holds is answered as unknown. Like
a report, it shows what it would do and asks before writing."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from tik.access import find_portfolio, local_user
from tik.config import Settings
from tik.db import lock
from tik.db.migrate import migrate
from tik.db.session import open_database
from tik.marketdata import maya

Ask = Callable[[str], str]
Out = Callable[[str], None]


def is_price_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return maya.looks_like_maya(f.read(2000))
    except OSError:
        return False


def run(
    paths: Sequence[Path],
    portfolio_name: str,
    settings: Settings,
    ask: Ask,
    out: Out,
    assume_yes: bool,
) -> int:
    """Import each price file; return how many were handled (stored, or nothing new in them)."""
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
            portfolio = find_portfolio(session, local_user(session), portfolio_name)
            if portfolio is None:
                raise SystemExit(f"no portfolio named {portfolio_name!r}")
            for path in paths:
                out(f"\n== {path.name}")
                try:
                    data = path.read_bytes()
                    found = maya.preview(session, data, portfolio.id)
                    out(f"price history of {found.name} ({found.tase_number}), Maya file")
                    out(
                        f"{found.rows} day(s), {found.first:%d/%m/%Y} - {found.last:%d/%m/%Y}: "
                        f"of the days this portfolio needs, {found.new_days} new, "
                        f"{found.already_stored} already stored; "
                        f"{found.agreeing_days} new day(s) agree with prices stored from another "
                        "source (any earlier days in the file are stored too)"
                    )
                    for warning in found.warnings:
                        out(f"warning: {warning}")
                    if found.errors:
                        out(f"skipped: {found.errors[0]}")
                        continue
                    if found.new_days == 0:
                        out("no changes")
                        handled += 1
                        continue
                    if not (assume_yes or ask("Commit? [y/N] ").strip().lower() in ("y", "yes")):
                        out("skipped: not approved")
                        continue
                    maya.commit(session, settings, data, portfolio.id)
                    session.commit()
                    out("committed")
                    handled += 1
                except (maya.MayaError, OSError) as e:
                    session.rollback()
                    out(f"skipped: {e}")
    finally:
        db.close()
    out(f"\n{handled} of {len(paths)} price file(s) imported")
    return handled
