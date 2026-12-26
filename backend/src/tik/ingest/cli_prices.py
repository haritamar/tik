"""`tik import FILE` for a price file downloaded by hand: a fund's from Maya, or a bond's from
TASE's site (see `tik.marketdata.price_files`). The prices are market data, but, as in the API,
the file must be for a security the portfolio holds: one that only another portfolio holds is
answered as unknown. A bond's file doesn't say its number, so when tik can't tell which bond it is,
it asks. Like a report, it shows what it would do and asks before writing."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from sqlalchemy.orm import Session

from tik.access import find_portfolio, local_user
from tik.config import Settings
from tik.db import lock
from tik.db.enums import PriceSource
from tik.db.migrate import migrate
from tik.db.session import open_database
from tik.marketdata import price_files
from tik.marketdata.maya import PricePreview, RefusedFile
from tik.marketdata.tase_history import WhichBond

Ask = Callable[[str], str]
Out = Callable[[str], None]


def is_price_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return price_files.looks_like_price_file(f.read(2000))
    except OSError:
        return False


def _preview(
    session: Session, data: bytes, portfolio_id: int, ask: Ask, out: Out, assume_yes: bool
) -> tuple[PricePreview, int | None]:
    """What the file would do, and the security the person named when tik couldn't tell."""
    try:
        return price_files.preview(session, data, portfolio_id), None
    except WhichBond as e:
        if assume_yes:
            raise
        out(f"the file is titled {e.file.name!r} and doesn't say its security's number")
        for n, c in enumerate(e.candidates, start=1):
            out(f"  {n}. {c.name} ({c.tase_number})")
        said = ask("Which one is it? [number, Enter to skip] ").strip()
        if not (said.isdecimal() and 1 <= int(said) <= len(e.candidates)):
            raise
        chosen = e.candidates[int(said) - 1].security_id
        return price_files.preview(session, data, portfolio_id, chosen), chosen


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
                    found, chosen = _preview(session, data, portfolio.id, ask, out, assume_yes)
                    site = "TASE" if found.source is PriceSource.TASE_FILE else "Maya"
                    out(f"price history of {found.name} ({found.tase_number}), {site} file")
                    if found.title:
                        out(f"the file's title: {found.title}")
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
                    price_files.commit(session, settings, data, portfolio.id, chosen)
                    session.commit()
                    out("committed")
                    handled += 1
                except (RefusedFile, OSError) as e:
                    session.rollback()
                    out(f"skipped: {e}")
    finally:
        db.close()
    out(f"\n{handled} of {len(paths)} price file(s) imported")
    return handled
