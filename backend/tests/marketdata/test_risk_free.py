"""The monthly risk-free rates: what is read, which rate a month takes, and the refresh."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import FetchStatus
from tik.db.models import MarketdataFetch, RiskFreeRate
from tik.marketdata.refresh import Quotes, RefreshReport, refresh
from tik.marketdata.risk_free import (
    FIRST_MONTH,
    IRX,
    RiskFreeError,
    boi_url,
    monthly,
    parse_boi,
    refresh_risk_free,
)

HEADER = "SERIES_CODE,FREQ,UNIT_MEASURE,UNIT_MULT,TIME_PERIOD,OBS_VALUE\n"
TODAY = date(1994, 4, 10)


def boi(*rows: tuple[str, str], code: str = "MNT_RIB_BOI_D", unit: str = "PT") -> str:
    return HEADER + "".join(f"{code},D,{unit},0,{day},{rate}\n" for day, rate in rows)


def daily(first: date, last: date, rate: str = "10.5") -> dict[date, D]:
    return {first + timedelta(days=n): D(rate) for n in range((last - first).days + 1)}


def stored(session: Session) -> dict[tuple[str, str], D]:
    return {(r.currency, r.month): r.rate for r in session.scalars(select(RiskFreeRate))}


def test_reading_the_policy_rate() -> None:
    assert parse_boi(boi(("2025-11-26", "4.5"), ("2025-11-27", "4.25"))) == {
        date(2025, 11, 26): D("4.5"), date(2025, 11, 27): D("4.25")}  # fmt: skip
    assert boi_url(date(2025, 1, 1), date(2025, 2, 1)).endswith(
        "BR/1.0/MNT_RIB_BOI_D?startperiod=2025-01-01&endperiod=2025-02-01&format=csv"
    )


@pytest.mark.parametrize(
    "text",
    [
        "<html>",
        boi(("2025-11-26", "4.5"), code="OTHER"),
        boi(("2025-11-26", "4.5"), unit="ILS"),
        boi(("2025-11-26", "")),
        boi(("26/11/2025", "4.5")),
        boi(("2025-11-26", "4.5"), ("2025-11-26", "4.25")),
    ],
)
def test_another_answer_is_refused(text: str) -> None:
    with pytest.raises(RiskFreeError):
        parse_boi(text)


def test_a_month_takes_the_rate_in_force_on_its_first_day() -> None:
    days = {
        date(2025, 1, 31): D("4.1"),  # a Friday: February starts on a Saturday
        date(2025, 2, 3): D("4.2"),
        date(2025, 2, 28): D("4.3"),
        date(2025, 3, 1): D("-0.1"),  # a bill's rate can be below zero
        date(2025, 3, 31): D("4.4"),
    }
    today = date(2025, 4, 1)
    # April started, but the figures don't reach its first day.
    assert monthly(days, "2025-02", today) == {"2025-02": D("4.1"), "2025-03": D("-0.1")}
    # Today's figure may still change, so it doesn't end the wait for the month it opens.
    days[today] = D("4.5")
    assert "2025-04" not in monthly(days, "2025-02", today)
    assert monthly(days, "2025-04", date(2025, 4, 2)) == {"2025-04": D("4.5")}
    assert monthly({}, "2025-04", date(2025, 4, 3)) == {}


def test_a_gap_or_a_rate_that_cant_be_one_is_refused() -> None:
    whole = daily(date(2025, 1, 25), date(2025, 3, 5))
    with pytest.raises(RiskFreeError, match="2025-01"):  # it starts too late
        monthly(whole, "2025-01", date(2025, 3, 6))
    holed = {d: r for d, r in whole.items() if not date(2025, 2, 10) < d < date(2025, 3, 2)}
    with pytest.raises(RiskFreeError, match="2025-03"):
        monthly(holed, "2025-02", date(2025, 3, 6))
    with pytest.raises(RiskFreeError, match="2025-02"):  # nothing at all, long after it began
        monthly({}, "2025-02", date(2025, 3, 6))
    for bad in ("NaN", "425"):
        with pytest.raises(RiskFreeError, match="can't be one"):
            monthly({**whole, date(2025, 2, 2): D(bad)}, "2025-02", date(2025, 3, 6))


class Sources:
    def __init__(self, boi_text: str | Exception, closes: dict[date, D] | Exception) -> None:
        self.boi_text, self.closes = boi_text, closes
        self.asked: list[tuple[str, date, date]] = []

    def get(self, url: str) -> str:
        self.asked.append((url, date.min, date.min))
        if isinstance(self.boi_text, Exception):
            raise self.boi_text
        return self.boi_text

    def history(self, symbol: str, start: date, end: date) -> Quotes:
        self.asked.append((symbol, start, end))
        if isinstance(self.closes, Exception):
            raise self.closes
        return Quotes(self.closes, "USD")


def run(session: Session, sources: Sources, today: date = TODAY) -> RefreshReport:
    report = RefreshReport()
    refresh_risk_free(session, sources.get, sources.history, today, report)
    return report


def series(first: date, last: date, rate: str) -> str:
    return boi(*((d.isoformat(), str(r)) for d, r in daily(first, last, rate).items()))


@pytest.mark.postgres
def test_the_refresh_fetches_what_is_missing(session: Session) -> None:
    sources = Sources(
        series(date(1994, 1, 27), date(1994, 4, 10), "10.5"),
        daily(date(1994, 1, 20), date(1994, 4, 9), "3.04"),
    )
    report = run(session, sources)
    assert report.results == [] and not report.failed
    months = ("1994-02", "1994-03", "1994-04")
    assert stored(session) == {
        **{("ILS", m): D("10.5") for m in months}, **{("USD", m): D("3.04") for m in months}
    }  # fmt: skip
    assert sources.asked == [
        (boi_url(date(1994, 1, 22), TODAY), date.min, date.min), (IRX, date(1994, 1, 22), TODAY)
    ]  # fmt: skip
    assert FIRST_MONTH == "1994-02"
    # Nothing is asked again in the month, nor on the next one's first day.
    sources.asked.clear()
    run(session, sources, date(1994, 5, 1))
    assert sources.asked == []
    # Then only the next month is.
    later = Sources(
        series(date(1994, 4, 21), date(1994, 5, 3), "11"),
        daily(date(1994, 4, 21), date(1994, 4, 29)),
    )
    run(session, later, date(1994, 5, 3))
    assert later.asked[1] == (IRX, date(1994, 4, 21), date(1994, 5, 3))
    assert stored(session)["ILS", "1994-05"] == 11
    assert ("USD", "1994-05") not in stored(session)  # its figures don't reach it yet
    log = session.scalars(select(MarketdataFetch).order_by(MarketdataFetch.id)).all()
    assert [(f.source, f.status, f.rows_received) for f in log] == [
        ("boi", FetchStatus.OK, 3), ("yfinance", FetchStatus.OK, 3),
        ("boi", FetchStatus.OK, 1), ("yfinance", FetchStatus.EMPTY, 0),
    ]  # fmt: skip


def test_a_failure_stores_nothing_of_that_series_and_is_a_warning(session: Session) -> None:
    good = daily(date(1994, 1, 20), date(1994, 4, 9), "3.04")
    report = run(session, Sources(TimeoutError("slow"), good))
    assert [(level, n.code, n.params) for _, level, n in report.results] == [
        ("warning", "risk_free_failed",
         {"currency": "ILS", "provider": "boi", "reason": "timeout"})
    ]  # fmt: skip
    assert not report.failed
    assert {c for c, _ in stored(session)} == {"USD"}
    # A cut answer is refused whole.
    report = run(session, Sources(series(date(1994, 3, 1), TODAY, "10.5"), good))
    assert report.results[0][2].params["reason"] == "changed"
    assert {c for c, _ in stored(session)} == {"USD"}


def test_it_is_part_of_a_refresh(session: Session) -> None:
    sources = Sources(TimeoutError("slow"), TimeoutError("slow"))
    report = refresh(session, TODAY, sources.get, sources.history)
    assert [n.params["currency"] for _, _, n in report.results if n.code == "risk_free_failed"] == [
        "ILS", "USD"]  # fmt: skip


@pytest.mark.live
def test_live_policy_rate() -> None:  # pragma: no cover - network
    from tik.marketdata.refresh import http_get

    found = parse_boi(http_get(boi_url(date(1994, 1, 22), date(1994, 3, 5))))
    assert min(found) == date(1994, 1, 27)
    assert monthly(found, FIRST_MONTH, date(1994, 3, 5))["1994-02"] == D("10.5")


@pytest.mark.live
def test_live_treasury_bill() -> None:  # pragma: no cover - network
    from tik.marketdata.refresh import yfinance_history

    closes = yfinance_history(IRX, date(1994, 1, 22), date(1994, 3, 5)).closes
    assert 2 < monthly(closes, FIRST_MONTH, date(1994, 3, 5))["1994-02"] < 4
