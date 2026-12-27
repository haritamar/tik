"""`tik import FILE` for the Tax Authority's deals export (see `tik.importers.tax_sales`): an
estimate of a property from the sales in it. The file doesn't say which property it is for, so one
in the file's city is suggested, or it asks; every check is asked about before anything is saved."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from sqlalchemy.orm import Session

from tik.access import find_portfolio, local_user
from tik.analytics.comparable_sales import Check, Comparison, Sale, SaleCheck
from tik.config import Settings
from tik.db import lock
from tik.db.migrate import migrate
from tik.db.models import Property
from tik.db.session import open_database
from tik.importers.tax_sales import SalesFileError, looks_like_sales
from tik.ingest.queue import mark_previews_due
from tik.ingest.sales_file import Match, SalesRead, matches, nearest_first, read_sales
from tik.land_parcel import same_building
from tik.properties import PropertyError, compare_sales, save_sales
from tik.reconcile.freshness import local_today

Ask = Callable[[str], str]
Out = Callable[[str], None]

QUESTIONS = {
    SaleCheck.FUTURE: "is dated after today",
    SaleCheck.OWN_HOME: "has the property's own block, parcel and sub-parcel: it may be "
    "your own purchase",
    SaleCheck.PER_SQM: "has a price that looks like a price per m2",
    SaleCheck.SAME_SALE: "looks the same as sale {other}",
    SaleCheck.SAME_HOME: "looks like another part of the home in sale {other}",
    SaleCheck.FAR_ABOVE: "has a price per m2 far above the others'",
    SaleCheck.FAR_BELOW: "has a price per m2 far below the others'",
    SaleCheck.UNEVEN: "was sold in parts at very different prices: the whole home is {low:,.0f} by "
    "one and {high:,.0f} by another",
    SaleCheck.AREA: "is of a home whose size is far from this property's",
    SaleCheck.PART: "is of a part of the home: its price was brought to the whole",
    SaleCheck.VALUE: "was put at {value:,.0f} by the Tax Authority; the declared price counts",
}


class _Skip(Exception):
    """The file needs an answer it didn't get."""


def is_sales_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return looks_like_sales(f.read(65536))
    except OSError:
        return False


def _yes(answer: str) -> bool:
    return answer.strip().lower() in ("y", "yes")


def _property(found: list[Match], suggested: int | None, chosen: int | None, ask: Ask,
              assume_yes: bool) -> Match:  # fmt: skip
    """The property the sales are for: the one named, the one in the file's city if that is right,
    or the person's choice."""
    if not found:
        raise _Skip("the portfolio has no property in Israel: add it first (tik property add)")
    by_id = {m.account_id: m for m in found}
    if chosen is not None:
        if chosen not in by_id:
            raise _Skip(f"account {chosen} isn't a property in Israel of this portfolio")
        return by_id[chosen]
    if suggested is not None:
        one = by_id[suggested]
        if assume_yes or _yes(ask(f"The only property in the file's city is {one.name}. "
                                  "Are the sales for it? [y/N] ")):  # fmt: skip
            return one
    elif assume_yes:
        raise _Skip("which property the sales are for isn't clear: name it with --account")
    listed = ", ".join(f"{m.account_id} {m.name}" for m in found)
    answer = ask(f"Which property are the sales for ({listed})? ").strip()
    if not answer.isdecimal() or int(answer) not in by_id:
        raise _Skip("no property was chosen")
    return by_id[int(answer)]


def _said(check: Check, sale: Sale) -> str:
    what = QUESTIONS[check.code].format(
        other=None if check.other is None else check.other + 1,
        low=check.low, high=check.high, value=sale.sale_value,
    )  # fmt: skip
    return f"sale {check.sale + 1} ({sale.day:%d/%m/%Y}, {sale.area_sqm:f} m2) {what}"


def _about(read: SalesRead, out: Out) -> None:
    out(f"{len(read.sales)} sale(s) from {len(read.file.deals)} row(s), in "
        f"{', '.join(read.cities)}; {read.joined} joined from several rows")  # fmt: skip
    if read.left_out:
        out(f"{read.left_out} left out: no price or no size, or too old to compare")
    if not read.file.counted:
        out("the file doesn't say how many results it has, so tik can't tell whether all are there")
    if read.file.property_type:
        out(f"the search was for: {read.file.property_type}")
    if read.kinds:
        kinds = ", ".join(f"{kind} ({n})" for kind, n in read.kinds)
        out(f"the sales are of: {kinds}; check that they are like the property")


def _about_building(sales: Sequence[Sale], land_parcel: str | None, out: Out) -> None:
    if land_parcel is None:
        out("give the property its block and parcel (tik property parcel) to see which sales are "
            "in the same building")  # fmt: skip
        return
    there = sum(same_building(s.land_parcel, land_parcel) for s in sales)
    out(f"{there} in the same building" + (", listed first" if there else ""))
    if unread := sum(s.land_parcel is None for s in sales):
        out(f"the block and parcel of {unread} can't be read, so tik can't tell whether they are")


def _asked(read: SalesRead, sales: Sequence[Sale], of: Match, found: Comparison, ask: Ask,
           out: Out, assume_yes: bool) -> list[str]:  # fmt: skip
    """Every check, said or asked; returns the keys of the sales' ones. A no stops the file: the
    form in the app is where a sale is corrected or left out."""

    def agree(text: str) -> None:
        if assume_yes:
            raise _Skip(f"{text}: that needs an answer")
        if not _yes(ask(f"{text}. Use it anyway? [y/N] ")):
            raise _Skip("not approved; correct the sales in the property's form in the app")

    if of.same_city is False:
        agree(f"the sales are in {', '.join(read.cities)}, and {of.name} is in {of.city}")
    if of.same_city is None:
        out(f"{of.name} has no city, so tik can't check that the sales are near it")
    if of.other_street:
        out(f"the search was of the street {read.file.street}; {of.name} is at {of.street}")
    if read.apart:
        rows = "; ".join(f"{a.parcel} on {a.day:%d/%m/%Y}" for a in read.apart)
        agree(f"rows of one parcel and day don't make one home, so each is a sale ({rows})")
    for check in found.checks:
        text = _said(check, sales[check.sale])
        if check.asks:
            agree(text)
        else:
            out(text)
    return [c.key for c in found.checks if c.asks]


def _one(session: Session, portfolio_id: int, data: bytes, chosen: int | None, ask: Ask, out: Out,
         assume_yes: bool) -> bool:  # fmt: skip
    read = read_sales(data)
    _about(read, out)
    of = _property(*matches(session, portfolio_id, read), chosen, ask, assume_yes)
    details, today = session.get_one(Property, of.account_id), local_today()
    sales = nearest_first(read.sales, details.land_parcel)
    _about_building(sales, details.land_parcel, out)
    found = compare_sales(session, details, sales, today, today)
    agreed = _asked(read, sales, of, found, ask, out, assume_yes)
    if found.amount is None:
        raise _Skip("an estimate needs at least three sales")
    out(f"{of.name} by these sales: {found.amount:,.0f} ILS, between {found.low:,.0f} and "
        f"{found.high:,.0f}")  # fmt: skip
    if not (assume_yes or _yes(ask("Save it as today's value? [y/N] "))):
        raise _Skip("not approved")
    save_sales(session, details, sales, today, amount=found.amount, agreed=agreed)
    mark_previews_due(session, portfolio_id, accounts=[of.account_id])
    session.commit()
    out("saved")
    return True


def run(paths: Sequence[Path], portfolio_name: str, settings: Settings, ask: Ask, out: Out,
        assume_yes: bool, account_id: int | None = None) -> int:  # fmt: skip
    """Make an estimate of each file; return how many were saved."""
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
    done = 0
    try:
        with db.sessions() as session:
            portfolio = find_portfolio(session, local_user(session), portfolio_name)
            if portfolio is None:
                raise SystemExit(f"no portfolio named {portfolio_name!r}")
            for path in paths:
                out(f"\n== {path.name}")
                try:
                    done += _one(session, portfolio.id, path.read_bytes(), account_id, ask, out,
                                 assume_yes)  # fmt: skip
                except (_Skip, SalesFileError, PropertyError, OSError) as e:
                    session.rollback()
                    out(f"skipped: {e}")
    finally:
        db.close()
    out(f"\n{done} of {len(paths)} file(s) of sales used")
    return done
