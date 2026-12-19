"""House-price indices: reading CBS and FHFA, when a series is asked for, and what is stored."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal as D
from email.message import Message
from urllib.error import HTTPError

import pytest
from sqlalchemy import Engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik.db.enums import (
    AccountKind,
    CashModel,
    FetchStatus,
    FxSource,
    Institution,
    Occupancy,
    PropertyValueKind,
)
from tik.db.models import (
    Account,
    Cpi,
    FxRate,
    HouseIndexPoint,
    MarketdataFetch,
    Portfolio,
    Property,
    PropertyValue,
)
from tik.marketdata.cpi import FIRST_PERIOD
from tik.marketdata.house_index import (
    METRO_URL,
    NATIONAL,
    HouseIndexError,
    Points,
    due_series,
    next_release,
    parse_cbs,
    parse_fhfa,
    provider_of,
    series_in_use,
    store,
)
from tik.marketdata.refresh import Quotes, refresh, refresh_house_index
from tik.marketdata.refresh import RefreshReport as Report
from tik.marketdata.yahoo_http import HttpStatusError

from .test_fx import boi

TEL_AVIV = "cbs:60400"
METRO = "fhfa:99990"
TODAY = date(2026, 10, 1)


def cbs(series: str, *rows: tuple[int, int, object], base: str = "1993", last_page: int = 1) -> str:
    """An answer of the CBS API, newest first, with invented figures."""
    return json.dumps({
        "month": [{"code": int(series.split(":")[1]), "name": "x", "date": [
            {"year": y, "month": m, "percent": 0.1, "currBase": {"baseDesc": base, "value": v}}
            for y, m, v in sorted(rows, reverse=True)
        ]}],
        "paging": {"total_items": len(rows), "last_page": last_page},
    })  # fmt: skip


def metro(*rows: tuple[int, int, str], code: str = "99990") -> str:
    return "".join(f'"Sample City, XX",{code},{y},{q},{v},( 1.00)\n' for y, q, v in rows)


def add_property(session: Session, series: str | None, currency: str = "ILS") -> Account:
    portfolio = Portfolio(name="Dana")
    session.add(portfolio)
    session.flush()
    account = Account(portfolio_id=portfolio.id, institution=Institution.MANUAL,
                      display_name="Invented home", account_kind=AccountKind.PROPERTY,
                      cash_model=CashModel.INSIDE, base_currency=currency)  # fmt: skip
    session.add(account)
    session.flush()
    session.add(Property(account_id=account.id, country="IL", occupancy=Occupancy.RENTED,
                         index_series=series))  # fmt: skip
    session.flush()
    return account


def stored(session: Session, series: str) -> Points:
    rows = session.scalars(select(HouseIndexPoint).where(HouseIndexPoint.series == series))
    return {p.date: p.value for p in rows}


class Source:
    """Answers by the part of the address it knows; what it doesn't raises."""

    def __init__(self, **answers: str | Exception) -> None:
        self.answers = answers
        self.urls: list[str] = []

    def get(self, url: str) -> str:
        self.urls.append(url)
        key = next(k for k in self.answers if k.lstrip("_") in url)
        found = self.answers[key]
        if isinstance(found, Exception):
            raise found
        return found


def test_the_cbs_series_is_dated_by_the_end_of_its_months() -> None:
    text = cbs(TEL_AVIV, (2017, 10, 414.5), (2024, 2, 500.0), (2024, 3, 501))
    assert parse_cbs(text, TEL_AVIV) == {
        date(2017, 10, 31): D("414.5"),
        date(2024, 2, 29): D("500.0"),
        date(2024, 3, 31): D(501),
    }


@pytest.mark.parametrize(
    "text",
    [
        "<html>",
        "[]",
        '{"month": null, "paging": {"last_page": 1}}',
        cbs("cbs:60100", (2024, 1, 5.0)),  # another series
        cbs(TEL_AVIV, (2024, 1, 5.0), last_page=2),
        cbs(TEL_AVIV, (2024, 1, 0)),
        cbs(TEL_AVIV, (2024, 13, 5.0)),
        cbs(TEL_AVIV, (2024, 1, None)),
        cbs(TEL_AVIV, (2024, 1, "x")),
        cbs(TEL_AVIV, (2024, 1, 5.0), (2024, 1, 6.0)),
        cbs(TEL_AVIV, (2024, 1, 5.0)).replace('"date": [', '"date": [{"year": 2023, "month": 1, '
                                              '"currBase": {"baseDesc": "2020", "value": 1}}, '),
    ],
)  # fmt: skip
def test_an_unexpected_cbs_answer_is_refused(text: str) -> None:
    with pytest.raises(HouseIndexError):
        parse_cbs(text, TEL_AVIV)


def test_the_fhfa_file_gives_the_wanted_areas() -> None:
    text = (
        metro((1990, 1, "-"), (1990, 2, "50.25"), (2026, 2, "300.5"))
        + "\n"
        + metro((2026, 2, "9"), code="99980")
    )
    assert parse_fhfa(text, {METRO, "fhfa:1"}) == {
        METRO: {date(1990, 6, 30): D("50.25"), date(2026, 6, 30): D("300.5")},
        "fhfa:1": {},
    }
    for bad in ('"A",99990,2026\n', metro((2026, 5, "1")), metro((2026, 1, "x")),
                metro((2026, 1, "NaN")), metro((2026, 1, "-5"))):  # fmt: skip
        with pytest.raises(HouseIndexError):
            parse_fhfa(bad, {METRO})


def test_series_names() -> None:
    assert (provider_of(NATIONAL), provider_of(METRO)) == ("cbs", "fhfa")
    for bad in ("cbs:120010", "fhfa:", "fhfa:a", "other:1", ""):
        with pytest.raises(HouseIndexError):
            provider_of(bad)


def test_when_the_next_figure_is_out() -> None:
    assert next_release("cbs", date(2026, 8, 31)) == date(2026, 12, 15)
    assert next_release("cbs", date(2026, 9, 30)) == date(2027, 1, 15)
    assert next_release("fhfa", date(2026, 9, 30)) == date(2027, 2, 19)  # 31/12 and 50 days


@pytest.mark.postgres
def test_only_what_a_property_uses_is_fetched(session: Session) -> None:
    source = Source()
    refresh_house_index(session, source.get, TODAY, Report())
    add_property(session, None)  # no index: its value stays flat
    add_property(session, "fhfa:x")  # one a later release might know
    refresh_house_index(session, source.get, TODAY, Report())
    assert source.urls == [] and series_in_use(session) == set()
    add_property(session, METRO)
    assert series_in_use(session) == {METRO}
    add_property(session, TEL_AVIV)  # and the national one, which it continues
    assert series_in_use(session) == {METRO, TEL_AVIV, NATIONAL}

    source = Source(
        _40010=cbs(NATIONAL, (1994, 1, 117.2), (2026, 6, 600.5)),
        _60400=cbs(TEL_AVIV, (2017, 10, 414.5), (2026, 6, 550.5)),
        fhfa=metro((2026, 2, "300.5")),
    )
    report = Report()
    refresh_house_index(session, source.get, TODAY, report)
    assert report.lines == [] and not report.failed
    assert len(source.urls) == 3 and source.urls[-1] == METRO_URL
    assert "id=40010" in source.urls[0] and "endPeriod=10-2026" in source.urls[0]
    assert stored(session, TEL_AVIV) == {
        date(2017, 10, 31): D("414.5"), date(2026, 6, 30): D("550.5")
    }  # fmt: skip
    assert stored(session, METRO) == {date(2026, 6, 30): D("300.5")}
    # Nothing more is asked for until the next figure should be out.
    refresh_house_index(session, source.get, TODAY, Report())
    assert len(source.urls) == 3


@pytest.mark.postgres
def test_a_fetch_replaces_the_series_with_its_revisions(session: Session) -> None:
    add_property(session, METRO)
    store(session, METRO, {date(2026, 3, 31): D(100), date(2026, 6, 30): D(110)})
    session.commit()
    source = Source(fhfa=metro((2026, 1, "101"), (2026, 2, "111"), (2026, 3, "120")))
    due = date(2026, 11, 19)
    assert due_series(session, date(2026, 11, 18)) == []
    refresh_house_index(session, source.get, due, Report())
    assert stored(session, METRO) == {
        date(2026, 3, 31): D(101), date(2026, 6, 30): D(111), date(2026, 9, 30): D(120)
    }  # fmt: skip
    # A late release: an answer with nothing newer isn't asked for again for a few days.
    late = date(2027, 2, 19)
    refresh_house_index(session, source.get, late, Report())
    assert len(source.urls) == 2
    assert due_series(session, date(2027, 2, 21)) == []
    assert due_series(session, date(2027, 2, 22)) == [METRO]
    logged = session.scalars(select(MarketdataFetch).order_by(MarketdataFetch.id)).all()
    assert [(f.source, f.key, f.status, f.rows_received) for f in logged] == [
        ("fhfa", "99990", FetchStatus.OK, 3), ("fhfa", "99990", FetchStatus.EMPTY, 3)
    ]  # fmt: skip


def test_a_cut_answer_never_loses_history(session: Session) -> None:
    whole = {date(2026, 3, 31): D(100), date(2026, 6, 30): D(110)}
    assert store(session, METRO, whole) == 2
    for points in ({}, {date(2026, 3, 31): D(100)}):  # no figures; ends earlier
        with pytest.raises(HouseIndexError):
            store(session, METRO, points)
    assert stored(session, METRO) == whole
    # A revision may leave out a few quarters, but no more.
    years = {date(2000 + n, 3, 31): D(50 + n) for n in range(27)}
    store(session, METRO, whole | years)
    with pytest.raises(HouseIndexError):
        store(session, METRO, dict(list(years.items())[5:]) | whole)
    assert len(stored(session, METRO)) == 28
    store(session, METRO, dict(list(years.items())[4:]) | whole)
    assert len(stored(session, METRO)) == 24


def test_an_answer_with_no_figures_is_not_asked_for_again_at_once(session: Session) -> None:
    add_property(session, METRO)  # an area that isn't in the file
    source = Source(fhfa=metro((2026, 2, "9"), code="99980"))
    for day in (1, 1, 2, 3):
        refresh_house_index(session, source.get, date(2026, 10, day), Report())
    assert len(source.urls) == 1
    assert due_series(session, date(2026, 10, 4)) == [METRO]


def test_a_series_another_refresh_stored_first_is_no_failure(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_property(session, METRO)

    def collide(*args: object) -> int:
        raise IntegrityError("insert", {}, Exception("unique"))

    monkeypatch.setattr("tik.marketdata.house_index.store", collide)
    report = Report()
    refresh_house_index(session, Source(fhfa=metro((2026, 2, "9"))).get, TODAY, report)
    assert report.results == []
    assert session.scalars(select(MarketdataFetch.status)).all() == [FetchStatus.EMPTY]


@pytest.mark.postgres_only
def test_two_refreshes_storing_one_series_at_once(session: Session) -> None:
    """The other one commits between this one's delete and its insert: no failure, one series."""
    add_property(session, METRO)
    session.commit()
    engine = session.get_bind()
    assert isinstance(engine, Engine)
    raced: list[str] = []

    def race(conn: object, cursor: object, statement: str, *rest: object) -> None:
        if statement.startswith("DELETE FROM house_index") and not raced:
            raced.append(statement)
            with Session(engine) as other:
                other.add(HouseIndexPoint(series=METRO, date=date(2026, 6, 30), value=D(9)))
                other.commit()

    event.listen(engine, "after_cursor_execute", race)
    try:
        report = Report()
        refresh_house_index(session, Source(fhfa=metro((2026, 2, "9"))).get, TODAY, report)
    finally:
        event.remove(engine, "after_cursor_execute", race)
    assert raced and report.results == []
    assert stored(session, METRO) == {date(2026, 6, 30): D(9)}
    assert session.scalars(select(MarketdataFetch.status)).all() == [FetchStatus.EMPTY]


def test_a_failed_write_keeps_the_series(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    add_property(session, METRO)
    store(session, METRO, {date(2026, 3, 31): D(100)})
    session.commit()
    # After the delete: a figure the database refuses.
    monkeypatch.setattr(
        "tik.marketdata.house_index.parse_fhfa",
        lambda text, wanted: {METRO: {date(2026, 3, 31): D("1e30"), date(2026, 6, 30): D(1)}},
    )
    refresh_report = Report()
    refresh_house_index(session, Source(fhfa="x").get, TODAY, refresh_report)
    assert [n.code for _, _, n in refresh_report.results] == ["house_index_failed"]
    assert stored(session, METRO) == {date(2026, 3, 31): D(100)}


@pytest.mark.postgres
def test_a_failure_keeps_what_is_stored_and_names_no_place(session: Session) -> None:
    add_property(session, TEL_AVIV)
    add_property(session, METRO)
    source = Source(
        _40010=cbs(NATIONAL, (2026, 6, 600.5)), _60400=OSError("down"), fhfa=metro((2026, 2, "-"))
    )
    report = Report()
    refresh_house_index(session, source.get, TODAY, report)
    assert not report.failed  # nothing else of the refresh depends on it
    [(security_id, level, note)] = report.results
    assert (security_id, level, note.code) == (None, "warning", "house_index_failed")
    assert note.params == {"reason": "unavailable"}
    assert str(note) == "House prices: an index couldn't be updated"
    assert len(stored(session, NATIONAL)) == 1 and stored(session, TEL_AVIV) == {}
    logged = session.scalars(select(MarketdataFetch).order_by(MarketdataFetch.id)).all()
    assert [f.status for f in logged] == [FetchStatus.OK, FetchStatus.ERROR, FetchStatus.EMPTY]
    assert logged[2].error is not None and "no figures" in logged[2].error
    # The whole file unread: the same, for each of its areas. A failure is tried again at once.
    session.delete(logged[2])
    broken = Source(_60400=cbs(TEL_AVIV, (2026, 6, 5.5)), fhfa="<html>")
    refresh_house_index(session, broken.get, TODAY, report)
    assert len(report.results) == 2 and report.results[1][2].params == {"reason": "changed"}
    assert stored(session, TEL_AVIV) and not stored(session, METRO)


def test_the_refresh_fetches_rates_from_the_first_property_value(session: Session) -> None:
    """A property has no transactions or files that say how far back its currency is needed."""
    account = add_property(session, None, currency="USD")
    for month in (FIRST_PERIOD, "2026-10"):  # nothing to ask for: it starts and ends there
        session.add(Cpi(period=month, value=D(1), base_period="2024"))
    session.add(PropertyValue(account_id=account.id, date=date(2026, 9, 10), amount=D(5),
                              kind=PropertyValueKind.PURCHASE))  # fmt: skip
    session.flush()
    source = Source(RER_USD_ILS=boi(("2026-09-01", "3.65")))

    def history(symbol: str, start: date, end: date) -> Quotes:
        raise AssertionError(symbol)

    refresh(session, TODAY, source.get, history)
    assert "startperiod=2026-08-31" in source.urls[0]
    rate = session.get(FxRate, ("USD", date(2026, 9, 1), FxSource.BOI))
    assert rate is not None and rate.rate_to_ils == D("3.65")


@pytest.mark.parametrize("nothing", [Quotes({}, None), HttpStatusError(400)])
def test_days_before_a_currencys_first_rate_are_asked_for_once(
    session: Session, nothing: Quotes | HttpStatusError
) -> None:
    """An old property: neither source has rates that early, which is no news at each refresh."""
    account = add_property(session, None, currency="USD")
    for month in (FIRST_PERIOD, "2026-10"):  # nothing to ask for: it starts and ends there
        session.add(Cpi(period=month, value=D(1), base_period="2024"))
    session.add(PropertyValue(account_id=account.id, date=date(1965, 5, 1), amount=D(5),
                              kind=PropertyValueKind.PURCHASE))  # fmt: skip
    session.add(FxRate(currency="USD", date=TODAY, source=FxSource.BOI, rate_to_ils=D("3.6")))
    session.add(FxRate(currency="USD", date=date(1977, 11, 1), source=FxSource.BOI,
                       rate_to_ils=D("1.5")))  # fmt: skip
    session.flush()
    missing = HTTPError("u", 404, "Not Found", Message(), None)
    source = Source(RER_USD_ILS=missing)
    asked: list[date] = []

    def history(symbol: str, start: date, end: date) -> Quotes:
        asked.append(start)
        if len(asked) == 1:
            raise OSError("down")  # no answer: asked again
        if isinstance(nothing, HttpStatusError):  # what Yahoo answers before its first price
            raise nothing
        return nothing

    for _ in range(4):
        refresh(session, TODAY, source.get, history)
    assert asked == [date(1965, 4, 21)] * 2 and len(source.urls) == 2


@pytest.mark.live
def test_the_real_sources() -> None:  # pragma: no cover - network
    from tik.marketdata.house_index import DISTRICTS, cbs_url
    from tik.marketdata.refresh import http_get

    today = datetime.now(UTC).date()
    national = parse_cbs(http_get(cbs_url(NATIONAL, today)), NATIONAL)
    assert min(national) == date(1994, 1, 31)
    joined = date(2017, 10, 31)
    for series in DISTRICTS.values():  # each continues the national index
        found = parse_cbs(http_get(cbs_url(series, today)), series)
        assert min(found) == joined and found[joined] == national[joined]
    [area] = parse_fhfa(http_get(METRO_URL), {"fhfa:49740"}).values()
    assert len(area) > 100
