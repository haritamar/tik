"""House-price indices, which carry a property's value between the days it is known. See
docs/plan/08-market-data.md, "House-price indices" (#27).

A series is named `cbs:CODE` (Israel: the dwelling price index, national or of a district) or
`fhfa:CODE` (the United States: the FHFA index of a metropolitan area, by its number). Only the
series a property uses are stored (`properties.index_series`), each one whole: both publishers
revise their latest figures, and FHFA all of them, so a fetch replaces the stored series instead of
adding to it. A point is dated by the last day of the month or quarter it is published under.
"""

from __future__ import annotations

import csv
import io
import json
from calendar import monthrange
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik.db.enums import FetchStatus
from tik.db.models import HouseIndexPoint, MarketdataFetch, Property
from tik.marketdata.cpi import SERIES_URL
from tik.marketdata.failure import reason_of
from tik.notes import Note

if TYPE_CHECKING:
    from tik.marketdata.refresh import RefreshReport

Points = dict[date, Decimal]

CBS, FHFA = "cbs", "fhfa"
NATIONAL = "cbs:40010"  # all of Israel, monthly from January 1994
# The districts' series start in October 2017, at the national index's value of that month.
DISTRICTS = {
    1: "cbs:60000",  # Jerusalem
    2: "cbs:60100",  # North
    3: "cbs:60200",  # Haifa
    4: "cbs:60300",  # Center
    5: "cbs:60400",  # Tel Aviv
    6: "cbs:60500",  # South
}
ISRAELI = frozenset({NATIONAL, *DISTRICTS.values()})
FIRST_MONTH = "01-1994"
# Every metropolitan area in one file (about 4 MB): name, number, year, quarter, index, error.
METRO_URL = "https://www.fhfa.gov/hpi/download/quarterly_datasets/hpi_at_metro.csv"
METRO_COLUMNS = 6

CBS_LAG_MONTHS, CBS_DAY = 4, 15  # August's figure comes on 15 November, September's on 15 December
FHFA_LAG_DAYS = 50  # a quarter's figures come about eight weeks after its end
ASK_AGAIN_DAYS = 3  # after an answer with nothing newer: a late release, or a series that ended
MAX_DROPPED = 4  # stored figures a revision may leave out (an area with too few sales)


class HouseIndexError(ValueError):
    """An answer that isn't what tik reads."""


def month_end(year: int, month: int) -> date:
    return date(year, month, monthrange(year, month)[1])


def is_series(series: str) -> bool:
    provider, _, code = series.partition(":")
    return series in ISRAELI or (provider == FHFA and code.isascii() and code.isdigit())


def provider_of(series: str) -> str:
    if not is_series(series):
        raise HouseIndexError(f"unknown house-price series {series}")
    return series.partition(":")[0]


def cbs_url(series: str, today: date) -> str:
    """The whole series: a few hundred months, so one page."""
    code = series.partition(":")[2]
    return SERIES_URL.format(code=code, start=FIRST_MONTH, end=f"{today:%m-%Y}", page=1)


def _add(points: Points, day: date, value: Decimal) -> None:
    if not value.is_finite() or value <= 0:
        raise HouseIndexError(f"unexpected house-price index for {day}")
    if points.setdefault(day, value) != value:
        raise HouseIndexError(f"two different house-price figures for {day}")


def parse_cbs(text: str, series: str) -> Points:
    """The CBS answer for one series, in one base (a change of base would restate it all)."""
    points: Points = {}
    try:
        data = json.loads(text, parse_float=Decimal, parse_int=Decimal)
        if data["paging"]["last_page"] != 1:
            raise HouseIndexError("the CBS series no longer fits one page")
        (found,) = data["month"]
        if f"{CBS}:{found['code']}" != series:
            raise HouseIndexError(f"expected {series}, got code {found['code']}")
        bases = {row["currBase"]["baseDesc"] for row in found["date"]}
        if len(bases) != 1:
            raise HouseIndexError("the CBS series is in several bases")
        for row in found["date"]:
            _add(points, month_end(int(row["year"]), int(row["month"])),
                 Decimal(row["currBase"]["value"]))  # fmt: skip
    except HouseIndexError:
        raise
    except (KeyError, TypeError, ValueError, InvalidOperation) as e:
        raise HouseIndexError(f"unexpected CBS response: {type(e).__name__}") from e
    return points


def parse_fhfa(text: str, wanted: set[str]) -> dict[str, Points]:
    """The wanted areas' series from FHFA's file of them all. A quarter with too few sales has a
    dash and no point."""
    out: dict[str, Points] = {series: {} for series in wanted}
    try:
        for row in csv.reader(io.StringIO(text)):
            if not row:
                continue
            if len(row) != METRO_COLUMNS:
                raise HouseIndexError("unexpected columns in the FHFA file")
            series = f"{FHFA}:{row[1].strip()}"
            value = row[4].strip()
            if series not in wanted or value == "-":
                continue
            quarter = int(row[3])
            if not 1 <= quarter <= 4:
                raise HouseIndexError(f"unexpected FHFA quarter {quarter}")
            _add(out[series], month_end(int(row[2]), quarter * 3), Decimal(value))
    except HouseIndexError:
        raise
    except (csv.Error, ValueError, InvalidOperation) as e:
        raise HouseIndexError(f"unexpected FHFA file: {type(e).__name__}") from e
    return out


def next_release(provider: str, newest: date) -> date:
    """The day the figure after the one dated `newest` is expected."""
    if provider == CBS:
        months = newest.year * 12 + newest.month - 1 + CBS_LAG_MONTHS
        return date(months // 12, months % 12 + 1, CBS_DAY)
    months = newest.year * 12 + newest.month - 1 + 3
    return month_end(months // 12, months % 12 + 1) + timedelta(days=FHFA_LAG_DAYS)


def series_in_use(session: Session) -> set[str]:
    """The series of the properties, and with an Israeli one the national series, which the
    districts' continue (they begin only in October 2017)."""
    used = {
        s
        for s in session.scalars(select(Property.index_series).distinct())
        if s is not None and is_series(s)
    }
    return used | {NATIONAL} if used & ISRAELI else used


def _asked_lately(session: Session, series: str, today: date) -> bool:
    """Whether the source answered in the last few days with nothing to add to the series."""
    provider, code = series.split(":")
    found = session.scalar(
        select(func.max(MarketdataFetch.range_to)).where(
            MarketdataFetch.source == provider,
            MarketdataFetch.key == code,
            MarketdataFetch.status == FetchStatus.EMPTY,
        )
    )
    return found is not None and found > today - timedelta(days=ASK_AGAIN_DAYS)


def due_series(session: Session, today: date) -> list[str]:
    """The series in use with nothing stored, or whose next figure should be out by now."""
    found = session.execute(
        select(HouseIndexPoint.series, func.max(HouseIndexPoint.date)).group_by(
            HouseIndexPoint.series
        )
    )
    newest: dict[str, date] = {row[0]: row[1] for row in found}
    return sorted(
        s
        for s in series_in_use(session)
        if (s not in newest or next_release(provider_of(s), newest[s]) <= today)
        and not _asked_lately(session, s, today)
    )


def store(session: Session, series: str, points: Points) -> int:
    """Replace the stored series by the one just read; how many of its points are newer. One that
    ends earlier than what is stored, or leaves out more than a few of its figures, is refused: a
    cut answer never loses history."""
    stored = set(
        session.scalars(select(HouseIndexPoint.date).where(HouseIndexPoint.series == series))
    )
    last = max(stored, default=None)
    if not points:
        raise HouseIndexError("the series has no figures")
    if last is not None and (max(points) < last or len(stored - points.keys()) > MAX_DROPPED):
        raise HouseIndexError("the series covers less than what is stored")
    session.execute(delete(HouseIndexPoint).where(HouseIndexPoint.series == series))
    session.add_all(
        HouseIndexPoint(series=series, date=day, value=value)
        for day, value in sorted(points.items())
    )
    return sum(1 for day in points if last is None or day > last)


def refresh_house_index(
    session: Session, get: Callable[[str], str], today: date, report: RefreshReport
) -> None:
    """Fetch the series that are due, each committed on its own. A failure keeps what is stored
    and is one warning, whichever series it was: every portfolio reads these lines, and where
    someone's property is isn't theirs to know. The fetch log has the detail."""
    from tik.marketdata.refresh import WARNING, _commit, _describe, _log

    due = due_series(session, today)
    failures: list[Exception] = []

    def keep(series: str, points: Points) -> None:
        provider, code = series.split(":")
        try:
            with session.begin_nested():
                new = store(session, series, points)
                session.flush()
        except IntegrityError:  # another refresh stored the series since: its figures stay
            _log(session, provider, code, (min(points), today), 0, FetchStatus.EMPTY)
            _commit(session, report)
            return
        except HouseIndexError as e:  # it answered, so it isn't asked again at once
            failed(series, e, FetchStatus.EMPTY)
            return
        except Exception as e:  # the rest of the refresh goes on
            failed(series, e)
            return
        status = FetchStatus.OK if new else FetchStatus.EMPTY
        _log(session, provider, code, (min(points), today), len(points), status)
        _commit(session, report)

    def failed(series: str, e: Exception, status: FetchStatus = FetchStatus.ERROR) -> None:
        provider, code = series.split(":")
        _log(session, provider, code, (None, today), 0, status, _describe(e))
        failures.append(e)
        _commit(session, report)

    for series in (s for s in due if provider_of(s) == CBS):
        try:
            points = parse_cbs(get(cbs_url(series, today)), series)
        except Exception as e:
            failed(series, e)
            continue
        keep(series, points)
    if metros := {s for s in due if provider_of(s) == FHFA}:
        try:
            found = parse_fhfa(get(METRO_URL), metros)
        except Exception as e:
            for series in sorted(metros):
                failed(series, e)
        else:
            for series in sorted(metros):
                keep(series, found[series])
    if failures:
        note = Note(
            "house_index_failed",
            "House prices: an index couldn't be updated",
            reason=reason_of(failures[0]),
        )
        report.say(note, WARNING)
