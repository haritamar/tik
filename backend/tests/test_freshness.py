"""The due rule of "Staying up to date", with hand-checked dates. Invented accounts."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from tik.db.enums import AccountKind, CashModel, Institution, ReportCadence
from tik.db.models import Account
from tik.reconcile.coverage import Coverage, Window
from tik.reconcile.freshness import (
    Freshness,
    account_freshness,
    freshness,
    local_today,
    next_period,
)
from tik.reconcile.health import AccountHealth
from tik.reconcile.report import freshness_line

M, Q, F = ReportCadence.MONTHLY, ReportCadence.QUARTERLY, ReportCadence.ON_FETCH
Y = ReportCadence.YEARLY


def test_detected_from_the_source() -> None:
    assert {i: i.default_cadence for i in Institution} == {
        Institution.OTSAR: M, Institution.EXCELLENCE: M, Institution.SPARK: M,
        Institution.PHOENIX: Q, Institution.KRAKEN: F, Institution.IBKR: F, Institution.CLAL: Q,
        Institution.MANUAL: M,
    }  # fmt: skip
    health = AccountHealth(Account(institution=Institution.PHOENIX), Coverage([], None, None))
    assert health.cadence is Q
    health.account.report_cadence = M  # the portfolio's choice wins
    assert health.cadence is M


@pytest.mark.parametrize(
    ("cadence", "as_of", "period_end", "due_by"),
    [
        # Monthly: a month's data is due by the 10th of the next month.
        (M, date(2026, 9, 30), date(2026, 10, 31), date(2026, 11, 10)),
        (M, date(2026, 10, 12), date(2026, 10, 31), date(2026, 11, 10)),  # mid-month
        (M, date(2026, 10, 31), date(2026, 11, 30), date(2026, 12, 10)),
        (M, date(2025, 11, 30), date(2025, 12, 31), date(2026, 1, 10)),  # across the year
        (M, date(2025, 12, 31), date(2026, 1, 31), date(2026, 2, 10)),
        (M, date(2024, 1, 31), date(2024, 2, 29), date(2024, 3, 10)),  # a leap year
        # Quarterly: a quarter's data is due by the 15th of the month after it.
        (Q, date(2026, 6, 30), date(2026, 9, 30), date(2026, 10, 15)),
        (Q, date(2026, 8, 15), date(2026, 9, 30), date(2026, 10, 15)),
        (Q, date(2026, 7, 1), date(2026, 9, 30), date(2026, 10, 15)),
        (Q, date(2025, 9, 30), date(2025, 12, 31), date(2026, 1, 15)),
        (Q, date(2025, 11, 1), date(2025, 12, 31), date(2026, 1, 15)),
        (Q, date(2025, 12, 31), date(2026, 3, 31), date(2026, 4, 15)),
        (Q, date(2026, 3, 31), date(2026, 6, 30), date(2026, 7, 15)),
        # Yearly: a year's data is due by 15/04 of the next year.
        (Y, date(2025, 12, 31), date(2026, 12, 31), date(2027, 4, 15)),
        (Y, date(2025, 12, 30), date(2025, 12, 31), date(2026, 4, 15)),
        (Y, date(2026, 1, 1), date(2026, 12, 31), date(2027, 4, 15)),
        (Y, date(2026, 6, 30), date(2026, 12, 31), date(2027, 4, 15)),
        # On fetch: due a week after the data's last day.
        (F, date(2026, 11, 8), date(2026, 11, 9), date(2026, 11, 15)),
        (F, date(2025, 12, 28), date(2025, 12, 29), date(2026, 1, 4)),
    ],
)
def test_next_period(cadence: ReportCadence, as_of: date, period_end: date, due_by: date) -> None:
    assert next_period(cadence, as_of) == (period_end, due_by)


def test_stale_only_after_the_due_day() -> None:
    september = date(2026, 9, 30)
    on_time = freshness(M, september, date(2026, 11, 10))  # due today: not late yet
    assert on_time == Freshness(M, september, date(2026, 10, 31), date(2026, 11, 10), False)
    assert freshness(M, september, date(2026, 11, 11)).stale  # "monthly, was due by 10/11"
    assert not freshness(M, date(2026, 10, 31), date(2026, 11, 15)).stale
    assert not freshness(Q, date(2026, 9, 30), date(2026, 11, 15)).stale  # due 15/01
    assert freshness(Q, date(2026, 6, 30), date(2026, 10, 16)).stale
    assert not freshness(Y, date(2025, 12, 31), date(2027, 4, 15)).stale
    assert freshness(Y, date(2025, 12, 31), date(2027, 4, 16)).stale
    assert not freshness(F, date(2026, 11, 8), date(2026, 11, 15)).stale  # 7 days old
    assert freshness(F, date(2026, 11, 7), date(2026, 11, 15)).stale  # 8 days old
    # No data at all: stale, with nothing due by a date (all of it is).
    assert freshness(Q, None, date(2026, 11, 15)) == Freshness(Q, None, None, None, True)


def test_data_as_of_is_the_end_of_coverage() -> None:
    account = Account(institution=Institution.OTSAR, account_kind=AccountKind.BANK_SECURITIES,
                      cash_model=CashModel.OUTSIDE)  # fmt: skip
    # A gap between segments shows as missing transactions; the data still reaches 31/10.
    segments = [Window(date(2026, 1, 1), date(2026, 6, 30)),
                Window(date(2026, 8, 1), date(2026, 10, 31))]  # fmt: skip
    health = AccountHealth(account, Coverage(segments, segments[0], date(2026, 1, 1)))
    f = account_freshness(health, date(2026, 11, 15))
    assert (f.data_as_of, f.due_by, f.stale) == (date(2026, 10, 31), date(2026, 12, 10), False)
    # A period ending in the future covers only up to today.
    ahead = [Window(date(2026, 1, 1), date(2099, 12, 31))]
    future = AccountHealth(account, Coverage(ahead, ahead[0], date(2026, 1, 1)))
    f = account_freshness(future, date(2026, 11, 15))
    assert (f.data_as_of, f.due_through, f.due_by, f.stale) == (
        date(2026, 11, 15), date(2026, 11, 30), date(2026, 12, 10), False)  # fmt: skip
    assert local_today() in (date.today(), date.today() + timedelta(1), date.today() - timedelta(1))
    empty = AccountHealth(account, Coverage([], None, None))
    assert account_freshness(empty, date(2026, 11, 15)).stale


def test_the_health_command_line() -> None:
    account = Account(institution=Institution.KRAKEN, report_cadence=Q)
    health = AccountHealth(account, Coverage([], None, None))
    line = freshness_line(health, freshness(Q, None, date(2026, 11, 15)))
    assert line == "  expected report: quarterly (set); no data yet"
    line = freshness_line(health, freshness(Y, date(2025, 12, 31), date(2026, 11, 15)))
    assert line == ("  expected report: yearly (set); data as of 31/12/2025, next due by "
                    "15/04/2027")  # fmt: skip
    account.report_cadence = None
    line = freshness_line(health, freshness(F, date(2026, 11, 10), date(2026, 11, 15)))
    assert line == ("  expected report: on fetch (detected); data as of 10/11/2026, next due by "
                    "17/11/2026")  # fmt: skip
