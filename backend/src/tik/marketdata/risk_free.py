"""What money earns without risk, a rate per month: the Bank of Israel's policy rate for shekels
and the 3-month US treasury bill for dollars. See docs/plan/08-market-data.md, "Risk-free rates".

A month's rate is the one in force on its first day: what money put aside for that month would
have earned. It never changes afterwards, and it is known before the month ends.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.db.enums import FetchStatus
from tik.db.models import RiskFreeRate
from tik.marketdata.cpi import period_of, shift
from tik.marketdata.failure import reason_of
from tik.notes import Note

if TYPE_CHECKING:
    from tik.marketdata.refresh import Get, History, RefreshReport

BOI_SERIES = "MNT_RIB_BOI_D"  # the Bank of Israel interest rate, for every day
BOI_URL = (
    "https://edge.boi.gov.il/FusionEdgeServer/sdmx/v2/data/dataflow/BOI.STATISTICS/BR/1.0/"
    "{series}?startperiod={start}&endperiod={end}&format=csv"
)
IRX = "^IRX"  # Yahoo: the 3-month treasury bill's rate, for every trading day
# Each currency that has a series, with who gives it (the fetch log's source, and the UI's name).
SERIES = {"ILS": ("boi", BOI_SERIES), "USD": ("yahoo", IRX)}
FIRST_MONTH = "1994-02"  # the Bank of Israel's series starts on 27/01/1994
# A rate older than this on a month's first day is a gap in the series, not a weekend or holiday.
MAX_STALE_DAYS = 10
# Percent a year. Outside it the answer isn't such a rate. The bill's was a little below 0 in 2020.
LOWEST, HIGHEST = Decimal(-5), Decimal(50)

type Rates = dict[date, Decimal]


class RiskFreeError(ValueError):
    """The answer isn't the series tik reads."""


def boi_url(start: date, end: date) -> str:
    return BOI_URL.format(series=BOI_SERIES, start=start.isoformat(), end=end.isoformat())


REQUIRED = {"SERIES_CODE", "UNIT_MEASURE", "UNIT_MULT", "TIME_PERIOD", "OBS_VALUE"}


def parse_boi(text: str) -> Rates:
    """The Bank of Israel's CSV: a rate, in percent a year, for every day."""
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None or not set(reader.fieldnames) >= REQUIRED:
        raise RiskFreeError("unexpected Bank of Israel response: missing columns")
    rates: Rates = {}
    for row in reader:
        if (row["SERIES_CODE"], row["UNIT_MEASURE"], row["UNIT_MULT"]) != (BOI_SERIES, "PT", "0"):
            raise RiskFreeError(f"unexpected Bank of Israel series {row['SERIES_CODE']}")
        try:
            day, rate = date.fromisoformat(row["TIME_PERIOD"]), Decimal(row["OBS_VALUE"])
        except (ValueError, InvalidOperation) as e:
            raise RiskFreeError(f"unexpected Bank of Israel row: {type(e).__name__}") from e
        if rates.setdefault(day, rate) != rate:
            raise RiskFreeError(f"two rates on {day}")
    return rates


def first_day(month: str) -> date:
    return date.fromisoformat(f"{month}-01")


def monthly(daily: Rates, start: str, today: date) -> dict[str, Decimal]:
    """The rate of each month from `start` whose first day is over and that `daily` reaches: the
    last one on or before that day. Today's isn't final, so it isn't used. A gap fails, so what is
    stored never has a hole."""
    days = sorted(d for d in daily if d < today)
    if any(not daily[d].is_finite() or not LOWEST < daily[d] < HIGHEST for d in days):
        raise RiskFreeError("a rate that can't be one")
    out: dict[str, Decimal] = {}
    reached = days[-1] if days else date.min
    if reached < first_day(start) < today - timedelta(days=MAX_STALE_DAYS):
        raise RiskFreeError(f"no rate for {start}")
    month, n = start, 0
    while first_day(month) <= reached:
        opens = first_day(month)
        while n < len(days) and days[n] <= opens:
            n += 1
        if n == 0 or opens - days[n - 1] > timedelta(days=MAX_STALE_DAYS):
            raise RiskFreeError(f"no rate for {month}")
        out[month] = daily[days[n - 1]]
        month = shift(month, 1)
    return out


def refresh_risk_free(
    session: Session, get: Get, history: History, today: date, report: RefreshReport
) -> None:
    """Fetch the months each series is missing, from its last stored one on. A failure stores
    nothing of that series and is one warning: only the return per unit of risk needs it."""
    from tik.marketdata.refresh import WARNING, _commit, _describe, _log

    fetch: dict[str, Callable[[date], Rates]] = {
        "ILS": lambda start: parse_boi(get(boi_url(start, today))),
        "USD": lambda start: history(IRX, start, today).closes,
    }
    for currency, (provider, key) in SERIES.items():
        last = session.scalar(
            select(func.max(RiskFreeRate.month)).where(RiskFreeRate.currency == currency)
        )
        start = FIRST_MONTH if last is None else shift(last, 1)
        if first_day(start) >= today:  # this month's is stored, or only starts today
            continue
        span = (first_day(start) - timedelta(days=MAX_STALE_DAYS), today)
        source = "yfinance" if provider == "yahoo" else provider
        try:
            found = monthly(fetch[currency](span[0]), start, today)
        except Exception as e:  # any failure is logged and stores nothing
            _log(session, source, key, span, 0, FetchStatus.ERROR, _describe(e))
            report.say(
                Note(
                    "risk_free_failed",
                    f"{currency} risk-free rate: failed ({_describe(e)})",
                    currency=currency,
                    provider=provider,
                    reason=reason_of(e),
                ),
                WARNING,
            )
            _commit(session, report)
            continue
        for month, rate in found.items():
            session.add(RiskFreeRate(currency=currency, month=month, rate=rate))
        status = FetchStatus.OK if found else FetchStatus.EMPTY
        _log(session, source, key, span, len(found), status)
        _commit(session, report)


def month_of(day: date) -> str:
    return period_of(day.year, day.month)
