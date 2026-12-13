"""The stored analytics figures (old#528): served only while the data version, the day and the code
are the ones they were computed under; the same bytes as a fresh computation; one portfolio's rows
never reach another; computed ahead of time after a job or a change made in the app.

On SQLite the cache is off (the file's change counter would move with every stored row), so these
tests turn it on by replacing `figures_cache.token` with a controlled version. The Postgres
tests at the end use the database's real counter."""

from __future__ import annotations

import json
import logging
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from tik.analytics.series import Freq
from tik.api import figures_cache, main, warming
from tik.api.main import create_app
from tik.api.routes import analytics
from tik.config import get_settings
from tik.db.enums import JobKind, JobStatus, PortfolioGroup, PriceUnit, SecurityKind
from tik.db.models import Account, AnalyticsCache, Job, Portfolio, PortfolioTag, Price, Security
from tik.ingest.staging import ImportService

from ..synthetic import make_synthetic as ms
from ..test_followups import load
from .test_analytics import build
from .test_routes import database

END = {"end": "2025-06-30"}
ENDPOINTS = ("summary", "returns", "costs", "allocation", "value_series")
URL = {
    "summary": "/api/analytics/summary",
    "returns": "/api/analytics/returns",
    "costs": "/api/analytics/costs",
    "allocation": "/api/analytics/allocation",
    "value_series": "/api/analytics/value-series",
}
# (endpoint, query): a few parameter sets for each.
CASES: list[tuple[str, dict[str, str]]] = [
    ("summary", END),
    ("summary", END | {"group": "retirement"}),
    ("summary", END | {"currency": "USD", "view": "gross_of_fees"}),
    ("summary", {}),  # the home page's: to today
    ("returns", END),
    ("returns", END | {"by": "security", "yearly": "true"}),
    ("returns", END | {"by": "tag"}),
    ("returns", END | {"start": "2025-03-01"}),
    ("costs", END),
    ("allocation", {"day": "2025-06-30"}),
    ("allocation", {"day": "2025-06-30", "currency": "USD"}),
    ("allocation", {}),
    ("value_series", END),
    ("value_series", END | {"freq": "week", "start": "2025-01-01"}),
    ("value_series", {}),
]
# What the home page sends by default (`frontend/src/analytics/queries.ts`).
HOME = [
    ("summary", {"currency": "ILS", "view": "net"}),
    ("allocation", {"currency": "ILS"}),
    ("returns", {"by": "year", "currency": "ILS", "view": "net"}),
    ("value_series", {"currency": "ILS", "freq": "month"}),
]
HOME_ENDPOINTS = ("summary", "allocation", "returns", "value_series")
NET = {"currency": "ILS", "view": "net"}
# The series the warmer stores for a value chart: the monthly one, and the finer one it draws
# (the tests that count them use `short_history`).
CHART = 2


def drill_downs(
    groups: list[str], accounts: list[int], tagged: bool = False
) -> list[tuple[str, dict[str, str]]]:
    """What the drill-down pages send by default (`frontend/src/analytics/queries.ts`, old#559): the
    costs page; the returns page on a group (`useSummary`, `useReturnsByYear`, the growth chart's
    `useValueSeries` and, when the portfolio has tags, `useReturnsByTag`); an account's securities
    opened (`useSecurityReturns`, `useSecurityYearsOf`)."""
    found: list[tuple[str, dict[str, str]]] = [("costs", {"currency": "ILS"})]
    if tagged:
        found.append(("returns", {"by": "tag"} | NET))
    for g in groups:
        found += [
            ("summary", NET | {"group": g}),
            ("returns", {"by": "year"} | NET | {"group": g}),
            ("value_series", {"currency": "ILS", "freq": "month", "group": g}),
        ]
        if tagged:
            found.append(("returns", {"by": "tag"} | NET | {"group": g}))
    for a in accounts:
        found += [
            ("returns", {"by": "security"} | NET | {"account_id": str(a)}),
            ("returns", {"by": "security", "yearly": "true"} | NET | {"account_id": str(a)}),
        ]
    return found


# The Data checks the warmer stores besides (old#557): the badge's counts store the ones they count.
WARMED_CHECKS = (
    "open-counts", "quiet", "transfers", "accounts", "tracks", "closed", "splits", "same-funds",
    "quiet-confirmed", "prices", "missing", "funds", "track-files",
)  # fmt: skip


REAL_TOKEN = figures_cache.token  # (the suite turns it off for every test: conftest)
REAL_WARM_AT_START = main._warm_at_start  # (likewise)
PAUSED: list[bool] = [False]  # a fresh computation (the cache off) isn't counted


@dataclass
class Cache:
    version: int = 1
    counts: Counter[str] = field(default_factory=Counter)

    def bump(self) -> None:
        self.version += 1


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def cache(monkeypatch: pytest.MonkeyPatch) -> Cache:
    """The cache on, with a version the test moves, and a count of the computations."""
    state = Cache()
    monkeypatch.setattr(figures_cache, "token", lambda session: f"test:{state.version}")
    for name in ENDPOINTS:
        original: Callable[..., Any] = getattr(analytics, f"_compute_{name}")

        def counting(*a: Any, _name: str = name, _original: Any = original, **k: Any) -> Any:
            if not PAUSED[0]:
                state.counts[_name] += 1
            return _original(*a, **k)

        monkeypatch.setattr(analytics, f"_compute_{name}", counting)
    return state


@pytest.fixture
def short_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """The synthetic history always counts as short enough for a weekly chart, however late the
    tests run (it starts in 2025 and runs to today), so the counts below don't change by the day."""
    monkeypatch.setattr(warming, "CHART_WEEKLY_MAX_DAYS", 10**6)


@pytest.fixture
def accounts(client: TestClient) -> tuple[Account, Account]:
    return build(client, "30/06/2025")


def get(client: TestClient, endpoint: str, query: dict[str, str], **kw: Any) -> bytes:
    resp = client.get(URL[endpoint], params=query, **kw)
    assert resp.status_code == 200, resp.text
    return resp.content


def fresh(client: TestClient, endpoint: str, query: dict[str, str], **kw: Any) -> bytes:
    """What a computation gives right now: the cache off."""
    PAUSED[0] = True
    try:
        with mock.patch.object(figures_cache, "token", lambda session: None):
            return get(client, endpoint, query, **kw)
    finally:
        PAUSED[0] = False


def all_rows(client: TestClient) -> list[AnalyticsCache]:
    with database(client).sessions() as session:
        found = list(session.scalars(select(AnalyticsCache).order_by(AnalyticsCache.id)))
        session.expunge_all()
        return found


def rows(client: TestClient) -> list[AnalyticsCache]:
    """The analytics' rows (the Data checks' are `tests/api/test_stored_checks.py`'s)."""
    return [r for r in all_rows(client) if not r.endpoint.startswith("health/")]


def test_a_second_request_is_served_without_computing_and_is_the_same_bytes(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    for endpoint, query in CASES:
        before = cache.counts[endpoint]
        first = get(client, endpoint, query)
        assert cache.counts[endpoint] == before + 1, (endpoint, query)
        second = get(client, endpoint, query)
        assert cache.counts[endpoint] == before + 1, (endpoint, query)  # a hit: no computing
        assert second == first, (endpoint, query)
        assert fresh(client, endpoint, query) == first, (endpoint, query)
    assert len(rows(client)) == len(CASES)  # one row per (endpoint, parameters)


def test_the_parameters_are_normalised_so_equal_requests_share_a_row(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    get(client, "value_series", {"freq": "month", "currency": "ILS"})
    get(client, "value_series", {})  # the defaults, written out or not
    assert cache.counts["value_series"] == 1
    (row,) = rows(client)
    assert row.endpoint == "value_series"
    assert row.params == (
        '{"account_id": null, "currency": "ILS", "end": null, "freq": "month", '
        '"group": null, "security_id": null, "start": null}'
    )
    assert figures_cache.normalised({"d": date(2025, 1, 2), "n": None}) == (
        '{"d": "2025-01-02", "n": null}'
    )


# A day that is never the real one, server's or Israel's (a fixed date failed on that day, old#622).
NEW_DAY = date.today() + timedelta(days=3)
NEW_TODAY = f"{NEW_DAY.isoformat()}|{NEW_DAY.isoformat()}"


class FakeDate(date):
    @classmethod
    def today(cls) -> FakeDate:  # type: ignore[override]
        return cls(NEW_DAY.year, NEW_DAY.month, NEW_DAY.day)


def answer(client: TestClient, accounts: tuple[Account, Account], c: Cache) -> None:
    resp = client.patch(f"/api/accounts/{accounts[1].id}", json={"portfolio_group": "retirement"})
    assert resp.status_code == 200, resp.text


def price(client: TestClient, accounts: tuple[Account, Account], c: Cache) -> None:
    with database(client).sessions() as session:
        session.execute(update(Price).where(Price.date >= date(2025, 6, 1)).values(close=D(150)))
        session.commit()


def imported(client: TestClient, accounts: tuple[Account, Account], c: Cache) -> None:
    """A later export of the first account, with rows the first one lacks, imported."""
    with database(client).sessions() as session:
        portfolio = session.scalars(select(Portfolio)).one()
        svc = ImportService(session, get_settings(), portfolio.id, today=date(2026, 11, 1))
        otsar = session.get_one(Account, accounts[0].id)
        fee = ms.OtsarTx(
            date(2025, 5, 20), "קניה בבורסה", ms.ETF, D(1), D(1600), D("-16.00"), D("-5.00")
        )
        later = ms.otsar_transactions_xls([*ms.OTSAR_TXS, fee])
        load(svc, "otsar-more.xls", later, account=otsar)


@pytest.mark.parametrize("kind", ["import", "answer", "price"])
def test_after_a_change_the_figures_are_computed_again_and_equal_a_fresh_computation(
    client: TestClient,
    cache: Cache,
    accounts: tuple[Account, Account],
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the requests compute here (on Postgres the answer would also start the warmer).
    monkeypatch.setattr("tik.api.main._warm_after_change", lambda app, p: None)
    change = {"import": imported, "answer": answer, "price": price}[kind]
    before = {(e, tuple(q.items())): get(client, e, q) for e, q in CASES}
    counted = Counter(cache.counts)
    change(client, accounts, cache)
    for e, q in CASES:  # the version hasn't moved: what is stored is still served
        assert get(client, e, q) == before[(e, tuple(q.items()))]
    assert cache.counts == counted
    cache.bump()  # the write is committed: the counter moves
    differs = 0
    for e, q in CASES:
        computed = cache.counts[e]
        now = get(client, e, q)
        assert cache.counts[e] == computed + 1, (e, q)  # a miss: computed again
        assert now == fresh(client, e, q), (kind, e, q)
        assert get(client, e, q) == now  # and is stored again
        differs += now != before[(e, tuple(q.items()))]
    if kind != "import":  # (the synthetic export adds nothing the figures show)
        assert differs, "the change should have moved at least one figure"
    assert len(rows(client)) == len(CASES)  # replaced, not added to


def test_a_new_day_computes_again(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    get(client, "summary", {})
    assert get(client, "summary", {}) and cache.counts["summary"] == 1
    monkeypatch.setattr(figures_cache, "today", lambda: NEW_TODAY)
    monkeypatch.setattr(analytics, "date", FakeDate)
    now = get(client, "summary", {})
    assert cache.counts["summary"] == 2
    assert now == fresh(client, "summary", {})
    assert get(client, "summary", {}) == now and cache.counts["summary"] == 2
    (row,) = rows(client)
    assert row.today == NEW_TODAY


def test_a_new_code_version_computes_again(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    query = {"day": "2025-06-30"}
    get(client, "allocation", query)
    assert get(client, "allocation", query) and cache.counts["allocation"] == 1
    monkeypatch.setattr(figures_cache, "code_version", lambda: "another-deploy")
    now = get(client, "allocation", query)
    assert cache.counts["allocation"] == 2
    assert get(client, "allocation", query) == now == fresh(client, "allocation", query)
    assert cache.counts["allocation"] == 2
    (row,) = rows(client)
    assert row.code_version == "another-deploy"


def test_a_row_is_stored_with_what_it_was_computed_under(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    get(client, "costs", END)
    (row,) = rows(client)
    assert (row.endpoint, row.data_version) == ("costs", "test:1")
    assert row.today == figures_cache.today() and row.code_version == figures_cache.code_version()
    assert row.portfolio_id == accounts[0].portfolio_id


def second_portfolio(client: TestClient) -> tuple[int, int]:
    """A second portfolio with one account (the first has two): (first id, second id)."""
    first = client.get("/api/portfolios").json()[0]["id"]
    other = client.post("/api/portfolios", json={"name": "Eli"}).json()["id"]
    with database(client).sessions() as session:
        svc = ImportService(session, get_settings(), other, today=date(2026, 11, 1))
        load(svc, "o.xls", ms.otsar_transactions_xls())
        session.commit()
    return first, other


@pytest.mark.postgres
def test_one_portfolio_never_gets_the_rows_of_another(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    mine, other = second_portfolio(client)
    header = {"headers": {"X-Tik-Portfolio": str(mine)}}
    theirs = {"headers": {"X-Tik-Portfolio": str(other)}}
    for endpoint, query in CASES:
        a = get(client, endpoint, query, **header)
        b = get(client, endpoint, query, **theirs)
        assert b == fresh(client, endpoint, query, **theirs), (endpoint, query)
        assert a == fresh(client, endpoint, query, **header), (endpoint, query)
        assert get(client, endpoint, query, **theirs) == b
        assert get(client, endpoint, query, **header) == a
    assert get(client, "summary", END, **header) != get(client, "summary", END, **theirs)
    found = rows(client)
    assert {r.portfolio_id for r in found} == {mine, other}
    assert len(found) == 2 * len(CASES)
    # A row planted for one portfolio under the other's key is still not served to the other.
    with database(client).sessions() as session:
        planted = session.scalars(
            select(AnalyticsCache).where(
                AnalyticsCache.portfolio_id == mine, AnalyticsCache.endpoint == "costs"
            )
        ).one()
        session.expunge(planted)
        session.execute(
            update(AnalyticsCache)
            .where(AnalyticsCache.portfolio_id == other, AnalyticsCache.endpoint == "costs")
            .values(body="{}")
        )
        session.commit()
    before = cache.counts["costs"]
    # The other's own row is junk now: it fails validation and is computed, never replaced by
    # the first portfolio's.
    assert get(client, "costs", END, **theirs) == fresh(client, "costs", END, **theirs)
    assert cache.counts["costs"] == before + 1


def test_a_failure_to_read_or_write_a_row_never_fails_the_request(
    client: TestClient,
    cache: Cache,
    accounts: tuple[Account, Account],
    monkeypatch: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    expected = fresh(client, "summary", END)

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("secret value 12345")

    with monkeypatch.context() as m:
        m.setattr(figures_cache, "_store", boom)
        with caplog.at_level(logging.WARNING):
            assert get(client, "summary", END) == expected
    assert rows(client) == []
    assert "RuntimeError" in caplog.text and "12345" not in caplog.text  # the type only
    caplog.clear()
    with monkeypatch.context() as m:
        m.setattr(figures_cache, "_lookup", boom)
        with caplog.at_level(logging.WARNING):
            assert get(client, "summary", END) == expected
    assert "RuntimeError" in caplog.text and "12345" not in caplog.text
    assert len(rows(client)) == 1  # the lookup failed, the store worked


def test_an_error_is_never_stored(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    for endpoint, query in [
        ("summary", {"end": tomorrow}),
        ("returns", {"start": "2025-07-01", "end": "2025-06-30"}),
        ("allocation", {"day": tomorrow}),
        ("value_series", {"freq": "day"}),
        ("value_series", {"start": "2025-07-01", "end": "2025-06-30"}),
        ("costs", {"end": tomorrow}),
    ]:
        assert client.get(URL[endpoint], params=query).status_code == 422, (endpoint, query)
        assert client.get(URL[endpoint], params=query).status_code == 422
    assert client.get(URL["summary"], params={"currency": "usd"}).status_code == 422
    assert rows(client) == []


def test_old_rows_nobody_asked_for_are_dropped_when_one_is_stored(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    get(client, "costs", END)
    with database(client).sessions() as session:
        old = session.scalars(select(AnalyticsCache)).one()
        old.computed_at = old.computed_at - figures_cache.KEEP_UNUSED - timedelta(days=1)
        session.commit()
    get(client, "summary", END)
    assert [r.endpoint for r in rows(client)] == ["summary"]


@pytest.mark.sqlite_only
def test_the_cache_is_off_where_there_is_no_data_version(
    client: TestClient, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    """SQLite: nothing is read or written (its file change counter would move with every stored
    row)."""
    monkeypatch.setattr(figures_cache, "token", REAL_TOKEN)
    db = database(client)
    with db.sessions() as session:
        assert figures_cache.token(session) is None
    assert not figures_cache.enabled(db)
    first = get(client, "summary", END)
    assert get(client, "summary", END) == first
    assert rows(client) == []


# ---- ahead of time ----


def drawn(client: TestClient, group: str | None = None, **kw: Any) -> dict[str, str]:
    """The series the value chart draws by default, asked for once the monthly one is there
    (`WealthCard`, `freqForDays`)."""
    scope = {"currency": "ILS"} | ({"group": group} if group else {})
    points = json.loads(get(client, "value_series", {"freq": "month"} | scope, **kw))["points"]
    start = points[0]["day"][:8] + "01"
    days = (date.fromisoformat(points[-1]["day"]) - date.fromisoformat(start)).days
    if days <= 366:
        return {"freq": "day", "start": start} | scope
    return {"freq": "week" if days <= 5 * 366 else "month"} | scope


def default_requests(client: TestClient, cache: Cache, **kw: Any) -> None:
    """The home page's requests: served from the table, without computing."""
    before = Counter(cache.counts)
    for endpoint, query in [*HOME, ("value_series", drawn(client, **kw))]:
        assert get(client, endpoint, query, **kw) == fresh(client, endpoint, query, **kw)
    assert cache.counts == before


@pytest.mark.usefixtures("short_history")
def test_warm_stores_the_home_pages_defaults_for_every_portfolio(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    mine, other = second_portfolio(client)
    warming.warm(database(client))
    # Each portfolio: the home page's, then costs, its one group's summary, returns and value
    # chart, and two by security for each account (the first portfolio has two, the second one).
    assert cache.counts == Counter(
        summary=4, allocation=2, returns=2 + 2 + 2 * 3, value_series=4 * CHART, costs=2
    )
    assert {(r.portfolio_id, r.endpoint) for r in rows(client)} == {
        (p, e) for p in (mine, other) for e in (*HOME_ENDPOINTS, "costs")
    }
    analytics_rows = {(r.portfolio_id, r.endpoint) for r in rows(client)}
    checks = {(r.portfolio_id, r.endpoint) for r in all_rows(client)} - analytics_rows
    assert checks == {(p, f"health/{e}") for p in (mine, other) for e in WARMED_CHECKS}
    default_requests(client, cache, headers={"X-Tik-Portfolio": str(mine)})
    default_requests(client, cache, headers={"X-Tik-Portfolio": str(other)})
    cache.counts.clear()
    warming.warm(database(client), [mine])  # current rows: nothing to compute
    assert cache.counts == Counter()
    cache.bump()
    warming.warm(database(client), [other])  # only the one asked for
    assert cache.counts == Counter(
        summary=2, allocation=1, returns=1 + 1 + 2, value_series=2 * CHART, costs=1
    )


@pytest.mark.usefixtures("short_history")
def test_warm_stores_the_drill_downs_after_every_portfolios_home_page(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    otsar, exc = accounts
    mine, other = second_portfolio(client)
    with database(client).sessions() as session:  # both groups; the first account closed
        session.get_one(Account, exc.id).portfolio_group = PortfolioGroup.RETIREMENT
        session.get_one(Account, otsar.id).closed_through = date(2025, 6, 30)
        session.add(  # a tag on the first portfolio only
            PortfolioTag(
                portfolio_id=mine, name="Core", name_key="core", created_at=datetime.now(UTC)
            )
        )
        session.commit()
    warming.warm(database(client))
    found = all_rows(client)
    later = {
        r.id
        for r in found
        if not r.endpoint.startswith("health/")
        and (
            r.endpoint == "costs"
            or '"group": null' not in r.params
            or '"by": "security"' in r.params
            or '"by": "tag"' in r.params
        )
    }
    # Costs, the groups, the first portfolio's by tag (the whole and two groups), the open accounts.
    assert len(later) == 2 + (2 + 1) * (2 + CHART) + 3 + 2 * 2
    by_tag = [r.portfolio_id for r in found if '"by": "tag"' in r.params]
    assert by_tag == [mine] * 3  # never where there are no tags
    assert max(r.id for r in found if r.id not in later) < min(later)  # home pages first
    cache.counts.clear()
    header = {"headers": {"X-Tik-Portfolio": str(mine)}}
    for endpoint, query in drill_downs(["investments", "retirement"], [exc.id], tagged=True):
        assert get(client, endpoint, query, **header) == fresh(client, endpoint, query, **header)
    assert cache.counts == Counter()  # served from the table
    get(client, "returns", {"by": "security"} | NET | {"account_id": str(otsar.id)}, **header)
    assert cache.counts == Counter(returns=1)  # the closed account's: not warmed
    with database(client).sessions() as session:
        theirs = session.scalars(select(Account.id).where(Account.portfolio_id == other)).one()
    cache.counts.clear()
    header = {"headers": {"X-Tik-Portfolio": str(other)}}
    for endpoint, query in drill_downs(["investments"], [theirs]):
        assert get(client, endpoint, query, **header) == fresh(client, endpoint, query, **header)
    assert cache.counts == Counter()


@pytest.mark.parametrize(
    ("days", "start", "freq"),
    [
        (0, date(2025, 1, 1), Freq.DAY),
        (366, date(2025, 1, 1), Freq.DAY),
        (367, None, Freq.WEEK),
        (5 * 366, None, Freq.WEEK),
        (5 * 366 + 1, None, Freq.MONTH),
    ],
)
def test_the_chart_is_drawn_by_the_days_since_the_first_points_month_began(
    days: int, start: date | None, freq: Freq
) -> None:
    end = date(2025, 1, 1) + timedelta(days=days)
    for first in (date(2025, 1, 1), date(2025, 1, 31)):
        assert warming._chart_request(first, end) == (start, freq)


@pytest.mark.parametrize(
    ("today", "freq"),
    [(date(2025, 7, 31), "day"), (date(2026, 11, 1), "week"), (date(2032, 11, 1), "month")],
)
def test_warm_stores_the_series_the_value_chart_draws(
    client: TestClient,
    cache: Cache,
    accounts: tuple[Account, Account],
    monkeypatch: Any,
    today: date,
    freq: str,
) -> None:
    class Today(date):
        @classmethod
        def today(cls) -> Today:  # type: ignore[override]
            return cls(today.year, today.month, today.day)

    get(client, "summary", {})  # the routes are built on the first request: before the new date
    monkeypatch.setattr(analytics, "date", Today)
    with database(client).sessions() as session:  # both groups
        session.get_one(Account, accounts[1].id).portfolio_group = PortfolioGroup.RETIREMENT
        session.commit()
    warming.warm(database(client))
    # The whole portfolio and each group: the monthly series, and the finer one if there is one.
    assert cache.counts["value_series"] == 3 * (1 if freq == "month" else 2)
    cache.counts.clear()
    for group in (None, "investments", "retirement"):
        query = drawn(client, group)
        assert query["freq"] == freq
        found = get(client, "value_series", query)
        assert found == fresh(client, "value_series", query)
        assert json.loads(found)["points"][-1]["day"] == today.isoformat()
    assert cache.counts == Counter()  # served from the table


def test_a_portfolio_with_no_history_asks_for_no_second_series(
    client: TestClient, cache: Cache
) -> None:
    client.post("/api/portfolios", json={"name": "Noa"})
    warming.warm(database(client))
    assert cache.counts["value_series"] == 1  # the monthly one, with no points


def test_the_warmer_warms_every_home_page_asked_for_before_the_drill_downs(
    monkeypatch: Any,
) -> None:
    done: list[str] = []
    hold = {"home 1": threading.Event(), "drill 1": threading.Event()}
    reached = {k: threading.Event() for k in hold}

    def step(name: str, ids: list[int]) -> list[int]:
        done.append(f"{name} {','.join(map(str, ids))}")
        if done[-1] in hold:
            reached[done[-1]].set()
            assert hold[done[-1]].wait(30)
        return ids

    monkeypatch.setattr(warming, "warm_homes", lambda db, ids, s: step("home", ids))
    monkeypatch.setattr(warming, "warm_drill_downs", lambda db, ids, s: step("drill", ids))
    warmer = warming.Warmer(mock.Mock())
    try:
        warmer.ask(1)
        assert reached["home 1"].wait(30)
        warmer.ask(2)  # while the first home page is computed
        warmer.ask(3)
        hold["home 1"].set()
        assert reached["drill 1"].wait(30)
        warmer.ask(4)  # during a drill-down: before the others still due
        hold["drill 1"].set()
        assert warmer.wait_idle()
    finally:
        warmer.stop()
    assert done == ["home 1", "home 2,3", "drill 1", "home 4", "drill 2", "drill 3", "drill 4"]


@pytest.mark.sqlite_only
def test_warm_does_nothing_while_the_cache_is_off_and_never_raises(
    client: TestClient, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    db = database(client)
    monkeypatch.setattr(figures_cache, "token", REAL_TOKEN)
    warming.warm(db)
    assert rows(client) == []
    monkeypatch.setattr(figures_cache, "token", lambda session: "x:1")

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(analytics, "summary_figures", boom)
    warming.warm(db)  # one figure failing leaves the others
    assert {r.endpoint for r in rows(client)} == {"allocation", "returns", "value_series", "costs"}
    monkeypatch.setattr(warming, "_warm_one", boom)
    warming.warm(db)
    warming.warm(db, [99999])  # no such portfolio


def test_after_a_refresh_the_home_page_is_served_without_computing(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    from tik.marketdata.refresh import RefreshReport

    def refresh(session: Session, today: date, retry_failed: bool = False) -> RefreshReport:
        session.execute(update(Price).where(Price.date >= date(2025, 6, 1)).values(close=D(120)))
        session.commit()
        cache.bump()  # a committed write
        return RefreshReport()

    monkeypatch.setattr("tik.api.routes.marketdata.refresh", refresh)
    before = get(client, "summary", {"currency": "ILS", "view": "net"})
    resp = client.post("/api/marketdata/refresh")
    assert resp.status_code == 202
    job = client.get(f"/api/marketdata/jobs/{resp.json()['id']}").json()
    assert job["status"] == "succeeded"  # the warming comes after the job row is final
    default_requests(client, cache)
    assert get(client, "summary", {"currency": "ILS", "view": "net"}) != before


def test_after_an_import_queue_run_the_home_page_is_served_without_computing(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    from tik.api.import_queue import run_queue
    from tik.api.routes.marketdata import claim_job
    from tik.db.enums import JobKind

    db = database(client)
    with db.sessions() as session:
        job, created = claim_job(session, JobKind.IMPORT_QUEUE)
        assert created
        job_id = job.id
    run_queue(db, get_settings(), job_id)
    default_requests(client, cache)


def test_a_worker_that_is_stopping_does_not_warm(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account]
) -> None:
    import threading

    from tik.api.import_queue import run_queue
    from tik.api.routes.marketdata import claim_job
    from tik.db.enums import JobKind

    db = database(client)
    with db.sessions() as session:
        job, _ = claim_job(session, JobKind.IMPORT_QUEUE)
        job_id = job.id
    stop = threading.Event()
    stop.set()  # the app is stopping: it is about to close the database
    run_queue(db, get_settings(), job_id, stop=stop)
    assert rows(client) == [] and cache.counts == Counter()


# ---- a change made in the app ----


def test_a_change_made_in_the_app_warms_that_portfolio_in_the_background(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    monkeypatch.setattr(figures_cache, "enabled", lambda db: True)
    mine = accounts[0].portfolio_id
    header = {"X-Tik-Portfolio": str(mine)}
    assert client.get("/api/analytics/summary", params=END, headers=header).status_code == 200
    assert client.app.state.warmer is None  # reading never starts it
    resp = client.patch(
        f"/api/accounts/{accounts[1].id}", json={"portfolio_group": "retirement"}, headers=header
    )
    assert resp.status_code == 200
    cache.bump()  # (the real counter moved when the change committed)
    warmer = client.app.state.warmer
    assert warmer is not None
    # Asking again before it ran is one run; this one is for the new version.
    warmer.ask(mine)
    warmer.ask(mine)
    assert warmer.wait_idle()
    assert {r.endpoint for r in rows(client)} >= {
        "summary",
        "allocation",
        "returns",
        "value_series",
    }
    default_requests(client, cache, headers=header)


def test_only_a_successful_change_with_a_portfolio_asks_for_warming(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    monkeypatch.setattr(figures_cache, "enabled", lambda db: True)
    header = {"X-Tik-Portfolio": str(accounts[0].portfolio_id)}
    url = f"/api/accounts/{accounts[1].id}"
    client.patch(url, json={"portfolio_group": "nope"}, headers=header)  # refused
    client.get("/api/analytics/summary", params=END, headers=header)  # a read
    client.patch(url, json={"portfolio_group": "retirement"}, headers={"X-Tik-Portfolio": "z"})
    client.patch(url, json={"portfolio_group": "retirement"}, headers={"X-Tik-Portfolio": "999"})
    # A route that takes no portfolio: a header naming one (not theirs) asks for nothing.
    assert client.patch(
        "/api/me", json={"name": "N"}, headers={"X-Tik-Portfolio": "999"}
    ).is_success
    assert client.app.state.warmer is None  # refused changes, a read, a portfolio not checked
    pid = accounts[0].portfolio_id
    asked: list[int] = []
    monkeypatch.setattr("tik.api.main._warm_after_change", lambda app, p: asked.append(p))
    client.patch(url, json={"portfolio_group": "retirement"}, headers=header)
    assert asked == [pid]  # the header's, as the route's dependency checked it


def test_the_warmer_survives_a_failure_and_stops_with_the_app(client: TestClient) -> None:
    warmer = warming.Warmer(database(client))
    with mock.patch.object(warming, "warm_homes", side_effect=RuntimeError("x")) as warm:
        warmer.ask(1)
        assert warmer.wait_idle()
        warmer.ask(2)  # the thread is still there for the next one
        assert warmer.wait_idle()
    assert [c.args[1] for c in warm.call_args_list] == [[1], [2]]
    assert warmer.thread is not None and warmer.thread.is_alive()
    warmer.stop()
    assert not warmer.thread.is_alive()
    warmer.ask(3)  # after stop: ignored
    assert warmer.wait_idle()
    assert warmer.thread is not None and not warmer.thread.is_alive()


# ---- after a deploy ----

# The home page's, then costs, the one group's summary, returns and value chart, and each of
# the two accounts' securities with and without their years.
HOME_COUNTS = Counter(
    summary=2, allocation=1, returns=1 + 1 + 2 * 2, value_series=2 * CHART, costs=1
)


def start(app_ready: Callable[[TestClient], None] | None = None) -> None:
    """Start the app, let its start-up warming finish, then stop it."""
    with TestClient(create_app()) as c:
        c.app.state.warm_thread.join(30)
        assert not c.app.state.warm_thread.is_alive()
        if c.app.state.warmer is not None:
            assert c.app.state.warmer.wait_idle()
        if app_ready is not None:
            app_ready(c)


@pytest.mark.usefixtures("short_history")
def test_after_a_deploy_the_app_warms_the_stale_figures_in_the_background_at_start(
    cache: Cache, monkeypatch: Any
) -> None:
    monkeypatch.setattr(figures_cache, "enabled", lambda db: True)
    with TestClient(create_app()) as c:
        build(c, "30/06/2025")
        warming.warm(database(c))
        old = figures_cache.code_version()
        assert {r.code_version for r in rows(c)} == {old}
    # The next revision starts: every stored figure carries the old code version.
    monkeypatch.setattr(main, "_warm_at_start", REAL_WARM_AT_START)
    monkeypatch.setattr(figures_cache, "code_version", lambda: "next-deploy")
    cache.counts.clear()
    started, release = threading.Event(), threading.Event()
    real_list = warming.to_warm_at_start

    def held(db: Any) -> list[int]:
        started.set()
        assert release.wait(30)
        return real_list(db)

    monkeypatch.setattr(warming, "to_warm_at_start", held)
    with TestClient(create_app()) as c:
        # The app serves while the start's thread is held: the start doesn't wait for it.
        assert started.wait(30)
        assert c.get("/api/health").status_code == 200
        assert {r.code_version for r in rows(c)} == {old}  # nothing computed yet
        assert cache.counts == Counter()
        release.set()
        c.app.state.warm_thread.join(30)
        assert not c.app.state.warm_thread.is_alive()
        assert c.app.state.warmer.wait_idle()
        assert cache.counts == HOME_COUNTS
        assert {r.code_version for r in rows(c)} == {"next-deploy"}
        default_requests(c, cache)
    monkeypatch.setattr(warming, "to_warm_at_start", real_list)
    # Another start of the same revision (a second instance, a cold start): nothing to compute.
    start()
    assert cache.counts == HOME_COUNTS
    # A warm an earlier start left halfway is finished by the next start.

    def drop_two(c: TestClient) -> None:
        with database(c).sessions() as session:
            for row in session.scalars(select(AnalyticsCache)):
                if row.endpoint in ("returns", "value_series"):
                    session.delete(row)
            session.commit()

    start(drop_two)
    cache.counts.clear()
    start()
    assert cache.counts == Counter(
        returns=HOME_COUNTS["returns"], value_series=HOME_COUNTS["value_series"]
    )


def test_what_to_warm_at_start(
    client: TestClient, cache: Cache, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    db = database(client)
    mine, other = second_portfolio(client)
    assert warming.to_warm_at_start(db) == [mine, other]
    with mock.patch.object(figures_cache, "token", lambda session: None):
        assert warming.to_warm_at_start(db) == []  # the cache is off
    with mock.patch.object(figures_cache, "token", side_effect=RuntimeError("x")):
        assert warming.to_warm_at_start(db) == []  # never raises


def test_warming_at_start_never_fails_the_start(monkeypatch: Any) -> None:
    monkeypatch.setattr(main, "_warm_at_start", REAL_WARM_AT_START)
    monkeypatch.setattr(figures_cache, "enabled", lambda db: True)
    failing = mock.patch.object(warming, "to_warm_at_start", side_effect=RuntimeError("x"))
    with failing, TestClient(create_app()) as c:
        c.app.state.warm_thread.join(30)
        assert c.get("/api/health").status_code == 200


def test_no_warmer_starts_once_the_app_is_stopping(monkeypatch: Any) -> None:
    monkeypatch.setattr(figures_cache, "enabled", lambda db: True)
    with TestClient(create_app()) as c:
        database(c)
        app = c.app
    assert app.state.stopping
    app.state.database = database_left = mock.Mock()
    main._warm_after_change(app, 1)  # e.g. the start's thread, still asking after the stop
    assert app.state.warmer is None
    assert database_left.mock_calls == []


@pytest.mark.sqlite_only
def test_no_thread_starts_where_the_cache_is_off(monkeypatch: Any) -> None:
    monkeypatch.setattr(main, "_warm_at_start", REAL_WARM_AT_START)
    with TestClient(create_app()) as c:
        assert c.app.state.warm_thread is None


@pytest.mark.postgres_only
def test_on_postgres_a_new_revision_warms_at_start(monkeypatch: Any) -> None:
    """The real start path: the real dialect check and data version."""
    monkeypatch.setattr(figures_cache, "token", REAL_TOKEN)
    with TestClient(create_app()) as c:
        build(c, "30/06/2025")
    monkeypatch.setattr(main, "_warm_at_start", REAL_WARM_AT_START)
    monkeypatch.setattr(figures_cache, "code_version", lambda: "next-deploy")

    def check(c: TestClient) -> None:
        found = rows(c)
        assert {r.endpoint for r in found} == {*HOME_ENDPOINTS, "costs"}  # the drill-downs too
        assert {r.code_version for r in found} == {"next-deploy"}
        assert all(r.data_version.startswith("pg:") for r in found)

    start(check)


# ---- Postgres: the database's own counter ----


@pytest.mark.postgres_only
def test_the_real_counter_serves_the_second_request_and_moves_with_a_change(
    client: TestClient, accounts: tuple[Account, Account], monkeypatch: Any
) -> None:
    monkeypatch.setattr(figures_cache, "token", REAL_TOKEN)
    monkeypatch.setattr("tik.api.main._warm_after_change", lambda app, p: None)  # requests only
    counts: Counter[str] = Counter()
    for name in ENDPOINTS:
        original: Callable[..., Any] = getattr(analytics, f"_compute_{name}")

        def counting(*a: Any, _n: str = name, _o: Any = original, **k: Any) -> Any:
            if not PAUSED[0]:
                counts[_n] += 1
            return _o(*a, **k)

        monkeypatch.setattr(analytics, f"_compute_{name}", counting)
    first = get(client, "summary", END)
    assert counts["summary"] == 1
    assert get(client, "summary", END) == first and counts["summary"] == 1
    (row,) = rows(client)
    assert row.data_version.startswith("pg:")
    resp = client.patch(f"/api/accounts/{accounts[1].id}", json={"portfolio_group": "retirement"})
    assert resp.status_code == 200
    changed = get(client, "summary", END)
    assert counts["summary"] == 2 and changed != first
    assert changed == fresh(client, "summary", END)
    # A write to a table the figures never read leaves the stored figures valid.
    with database(client).sessions() as session:
        session.add(
            Job(
                kind=JobKind.MARKETDATA_REFRESH,
                status=JobStatus.SUCCEEDED,
                created_at=datetime.now(UTC),
            )
        )
        session.commit()
    assert get(client, "summary", END) == changed and counts["summary"] == 2
    with database(client).sessions() as session:  # a security is read by the figures
        session.add(
            Security(name="x", kind=SecurityKind.STOCK, currency="USD", price_unit=PriceUnit.MAJOR)
        )
        session.commit()
    get(client, "summary", END)
    assert counts["summary"] == 3


def test_one_process_of_an_instance_warms_at_start(monkeypatch: Any) -> None:
    """`tik serve --workers 2` (old#558): both processes start at once; the first to ask warms, the
    other doesn't compute the same figures again, nor does one restarted while the first runs.
    Once the first stops, the next start warms."""
    monkeypatch.setattr(figures_cache, "enabled", lambda db: True)
    monkeypatch.setattr(main, "_warm_at_start", REAL_WARM_AT_START)
    asked: list[int] = []

    def to_warm(db: Any) -> list[int]:
        asked.append(1)
        return []

    monkeypatch.setattr(warming, "to_warm_at_start", to_warm)
    first, second, third = create_app(), create_app(), create_app()
    with TestClient(first):
        first.state.warm_thread.join(30)
        with TestClient(second):
            second.state.warm_thread.join(30)
            assert asked == [1]  # only the first asked what to warm
            assert second.state.warm_lock is None
        assert first.state.warm_lock is not None
    assert first.state.warm_lock is None  # released when the app stopped
    with TestClient(third):
        third.state.warm_thread.join(30)
    assert asked == [1, 1]


def test_warming_at_start_goes_ahead_when_the_lock_cant_be_opened(
    monkeypatch: Any, tmp_path: Path
) -> None:
    app = create_app()
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("TIK_DATA_DIR", str(blocker))  # a file, not a directory
    assert main._first_process(app)
    assert app.state.warm_lock is None
