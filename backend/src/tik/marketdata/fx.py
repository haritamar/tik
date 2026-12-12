"""Exchange rates to shekels. See docs/plan/08-market-data.md, "FX rates".

The Bank of Israel representative rate is the primary source; yfinance (`<CCY>ILS=X`) fills in
when it fails. A day without a rate (weekends, holidays) takes the last known rate.
"""

from __future__ import annotations

import bisect
import csv
import io
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from tik.db.enums import FxSource

BOI_URL = (
    "https://edge.boi.gov.il/FusionEdgeServer/sdmx/v2/data/dataflow/BOI.STATISTICS/EXR/1.0/"
    "RER_{currency}_ILS?startperiod={start}&endperiod={end}&format=csv"
)
# A rate older than this is a gap in the stored data, not a weekend or a holiday.
MAX_STALE_DAYS = 10
PRIORITY = {FxSource.MANUAL: 0, FxSource.BOI: 1, FxSource.YFINANCE: 2}


class FxError(RuntimeError):
    pass


def boi_url(currency: str, start: date, end: date) -> str:
    return BOI_URL.format(currency=currency, start=start.isoformat(), end=end.isoformat())


def yahoo_symbol(currency: str) -> str:
    return "ILS=X" if currency == "USD" else f"{currency}ILS=X"


REQUIRED = {"SERIES_CODE", "BASE_CURRENCY", "COUNTER_CURRENCY", "UNIT_MULT", "TIME_PERIOD",
            "OBS_VALUE"}  # fmt: skip


def parse_boi(text: str, currency: str) -> dict[date, Decimal]:
    """The Bank of Israel CSV: one representative rate per business day."""
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None or not set(reader.fieldnames) >= REQUIRED:
        raise FxError("unexpected Bank of Israel response: missing columns")
    rates: dict[date, Decimal] = {}
    for row in reader:
        if (row["SERIES_CODE"], row["BASE_CURRENCY"], row["COUNTER_CURRENCY"]) != (
            f"RER_{currency}_ILS",
            currency,
            "ILS",
        ):
            raise FxError(f"unexpected Bank of Israel series {row['SERIES_CODE']}")
        if row["UNIT_MULT"] != "0":  # rates quoted per 10 or 100 units
            raise FxError(f"{currency} is quoted per 10^{row['UNIT_MULT']} units")
        try:
            day = date.fromisoformat(row["TIME_PERIOD"])
            rate = Decimal(row["OBS_VALUE"])
        except (ValueError, InvalidOperation) as e:
            raise FxError(f"unexpected Bank of Israel row: {type(e).__name__}") from e
        if not rate.is_finite() or rate <= 0:
            raise FxError(f"unexpected {currency} rate on {day}")
        if rates.setdefault(day, rate) != rate:
            raise FxError(f"two {currency} rates on {day}")
    return rates


@dataclass(frozen=True)
class FxQuote:
    rate: Decimal
    day: date  # the date the rate is from
    source: FxSource
    # The newest rate on or before the day, though more than MAX_STALE_DAYS older; never stored.
    last_known: bool = False

    @property
    def approximate(self) -> bool:
        return self.last_known or self.source is FxSource.YFINANCE


class FxTable:
    """Stored rates for one currency, looked up by day."""

    def __init__(self, currency: str, rows: Iterable[tuple[date, FxSource, Decimal]]) -> None:
        self.currency = currency
        best: dict[date, tuple[FxSource, Decimal]] = {}
        for day, source, rate in rows:
            if day not in best or PRIORITY[source] < PRIORITY[best[day][0]]:
                best[day] = (source, rate)
        self.days = sorted(best)
        self.best = best

    def quote(self, day: date) -> FxQuote:
        """The rate for `day`: its own, else the last one before it, however old (past
        MAX_STALE_DAYS it is flagged `last_known`: decided 07/12/2026, old#393)."""
        if self.currency == "ILS":
            return FxQuote(Decimal(1), day, FxSource.MANUAL)
        i = bisect.bisect_right(self.days, day)
        if i == 0:
            raise FxError(f"no {self.currency} rate on or before {day}")
        found = self.days[i - 1]
        source, rate = self.best[found]
        old = day - found > timedelta(days=MAX_STALE_DAYS)
        if old and rate <= 0:
            raise FxError(f"no {self.currency} rate between {found} and {day}")
        return FxQuote(rate, found, source, last_known=old)
