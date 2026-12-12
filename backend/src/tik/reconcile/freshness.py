"""Whether an account's data is up to date. See docs/plan/12-user-interface.md, "Staying up to
date".

Each account expects a report on a cadence (`reconcile/cadence.py`: detected from its
source, or set by the user). A report is due by a grace day after its period ends:

- monthly: data through the end of a month is due by the 10th of the next month;
- quarterly: data through a quarter's end is due by the 15th of the next month;
- yearly: data through a year's end is due by 15/04 (the companies have until the end of March
  to send the yearly report);
- on fetch (the API sources): data is due 7 days after the day it reaches.

The account is stale once the first period its data doesn't reach was due before today: data
through 30/09 on 11/11 misses October's, due by 10/11. There is no global day threshold.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from tik.db.enums import ReportCadence
from tik.importers.kraken import LOCAL_TZ
from tik.reconcile.health import AccountHealth

MONTHLY_GRACE = 10  # the day of the next month a month's data is due by
QUARTERLY_GRACE = 15  # the day of the month after a quarter its data is due by
YEARLY_GRACE = (4, 15)  # the month and day of the next year a year's data is due by
FETCH_GRACE = timedelta(days=7)

PERIOD_MONTHS = {ReportCadence.MONTHLY: 1, ReportCadence.QUARTERLY: 3, ReportCadence.YEARLY: 12}


@dataclass(frozen=True)
class Freshness:
    cadence: ReportCadence
    data_as_of: date | None  # the last day the account's transactions cover
    due_through: date | None  # the end of the first period the data doesn't reach
    due_by: date | None  # when that period's data is (or was) due
    stale: bool
    # The account ended empty and the user said it is closed (reconcile/closed.py): nothing is
    # due, so it is never stale and has no due date.
    closed: bool = False


def local_today() -> date:
    """Today where the portfolio is (Israel), as for holdings dates."""
    return datetime.now(LOCAL_TZ).date()


def data_as_of(health: AccountHealth) -> date | None:
    """The end of the account's transaction coverage (files and quiet periods); a gap before it
    shows as missing transactions, not here. None with no transactions at all."""
    segments = health.coverage.segments
    return segments[-1].end if segments else None


def _month_end(year: int, month: int) -> date:
    """The last day of a month; `month` may run past 12 into the next years."""
    year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    return date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)


def next_period(cadence: ReportCadence, as_of: date) -> tuple[date, date]:
    """The first period whose data `as_of` doesn't reach: (its last day, its due day). On fetch
    the period is the next day, due a week after the data's last day."""
    if cadence is ReportCadence.ON_FETCH:
        return as_of + timedelta(days=1), as_of + FETCH_GRACE
    months = PERIOD_MONTHS[cadence]
    last = (as_of.month - 1) // months * months + months  # the period's last month
    end = _month_end(as_of.year, last)
    if as_of == end:  # this period is complete: the next one
        end = _month_end(as_of.year, last + months)
    first_of_next = end + timedelta(days=1)
    if cadence is ReportCadence.YEARLY:
        month, day = YEARLY_GRACE
        return end, first_of_next.replace(month=month, day=day)
    grace = MONTHLY_GRACE if cadence is ReportCadence.MONTHLY else QUARTERLY_GRACE
    return end, first_of_next.replace(day=grace)


def freshness(cadence: ReportCadence, as_of: date | None, today: date) -> Freshness:
    """Whether data through `as_of` is up to date on `today`. With no data, the account is
    stale and nothing is due by a date: everything is."""
    if as_of is None:
        return Freshness(cadence, None, None, None, stale=True)
    end, due_by = next_period(cadence, as_of)
    return Freshness(cadence, as_of, end, due_by, stale=today > due_by)


def account_freshness(health: AccountHealth, today: date) -> Freshness:
    """A file whose period runs past today covers only up to today: its data can't be newer. A
    closed account (answered for exactly this data, and still empty at its end) expects nothing."""
    end = data_as_of(health)
    as_of = None if end is None else min(end, today)
    found = freshness(health.cadence, as_of, today)
    if as_of is not None and health.empty_on == end and health.account.closed_through == as_of:
        return replace(found, due_through=None, due_by=None, stale=False, closed=True)
    return found
