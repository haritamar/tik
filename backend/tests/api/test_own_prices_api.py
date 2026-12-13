"""Through the API: a portfolio's values use only its own reports and trades, whoever owns the
other portfolio (old#333)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.analytics.helpers import Book
from tests.marketdata.test_prices import History
from tik.api.main import create_app
from tik.api.routes.marketdata import job_out, run_refresh
from tik.db.enums import JobKind, JobStatus, PriceUnit, Role, SecurityKind
from tik.db.models import Import, Job, Security
from tik.marketdata.refresh import RefreshReport, refresh_prices

from ..marketdata.test_own_prices import trade
from .test_access import as_user
from .test_routes import database

pytestmark = pytest.mark.stored_figures  # checked against fresh figures on Postgres (old#541)

END = {"start": "2025-06-28", "end": "2025-06-30", "freq": "day"}


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def two_portfolios(client: TestClient) -> tuple[int, int, int]:
    """Portfolios A and B hold one security that has no fetched price: A's own trade says 70,
    B's says 5000. Returns (A's id, B's id, the security's id)."""
    with database(client).sessions() as session:
        a, b = Book(session), Book(session)
        b.portfolio.name = "Other"
        session.query(Import).filter(Import.account_id == b.account.id).one().file_sha256 = "c" * 64
        sec = Security(tase_number="700", name="S700", currency="ILS", price_unit=PriceUnit.MAJOR,
                       kind=SecurityKind.ETF)  # fmt: skip
        session.add(sec)
        session.flush()
        trade(session, a, sec, date(2025, 6, 27), "70")
        trade(session, b, sec, date(2025, 6, 27), "5000")
        session.commit()
        return a.portfolio.id, b.portfolio.id, sec.id


def last_value(client: TestClient, portfolio_id: int) -> D:
    resp = client.get("/api/analytics/value-series", params=END,
                      headers={"X-Tik-Portfolio": str(portfolio_id)})  # fmt: skip
    assert resp.status_code == 200, resp.text
    return D(resp.json()["points"][-1]["value"])


def test_one_user_owning_both_portfolios_still_sees_each_on_its_own_prices(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b, _ = two_portfolios(client)
    as_user(client, monkeypatch, "both@example.com", {a: Role.MANAGE, b: Role.MANAGE})
    assert last_value(client, a) == D(70)
    assert last_value(client, b) == D(5000)


@pytest.mark.postgres
def test_another_users_trade_never_changes_this_users_valuation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, _b, sec = two_portfolios(client)
    as_user(client, monkeypatch, "a@example.com", {a: Role.MANAGE})
    before = last_value(client, a)
    with database(client).sessions() as session:  # user B trades the same security later
        book = Book(session)
        book.portfolio.name = "B's second"
        session.query(Import).filter(Import.account_id == book.account.id).one().file_sha256 = (
            "f" * 64
        )
        trade(session, book, session.get_one(Security, sec), date(2025, 6, 29), "9999")
        session.commit()
    assert before == D(70) and last_value(client, a) == before


def test_a_refresh_line_caused_by_one_portfolio_is_shown_to_that_portfolio_only(
    client: TestClient,
) -> None:
    a, b, sec = two_portfolios(client)
    report = RefreshReport()
    with database(client).sessions() as session:
        security = session.get_one(Security, sec)
        from tik.marketdata.refresh import WARNING, Note

        report.about_portfolio(b, security, Note("price_differs", "differs"), WARNING)
        job = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED,
                  created_at=datetime.now(UTC),
                  result_json={"general": [], "securities": [], "results": [],
                               "scoped": [{"portfolio_id": p, "security_id": s, "level": lv,
                                           "code": n.code, "params": n.params, "text": str(n)}
                                          for p, s, lv, n in report.scoped]})  # fmt: skip
        session.add(job)
        session.flush()
        mine = {sec}
        assert [r.code for r in job_out(session, job, mine, b).results] == ["price_differs"]
        assert job_out(session, job, mine, a).results == []
        assert job_out(session, job, mine, a).lines == []


@pytest.mark.parametrize("holders", [1, 2])
def test_a_refused_refresh_is_shown_once_and_without_figures_to_a_later_holder(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, holders: int
) -> None:
    """Each holder sees the failure once, with its own reason; a portfolio that imports the
    security after the refresh sees that it failed, with no figure from another's rows (old#345)."""
    day = date(2025, 3, 6)

    def refused(session: Session, today: date, retry_failed: bool = False) -> RefreshReport:
        report = RefreshReport()
        refresh_prices(session, History({day: D(100)}, "ILS"), date(2025, 3, 20), report)
        return report

    monkeypatch.setattr("tik.api.routes.marketdata.refresh", refused)
    db = database(client)
    with db.sessions() as session:
        books = [Book(session) for _ in range(3)]
        for i, book in enumerate(books):
            book.portfolio.name = f"P{i}"
            imp = session.query(Import).filter(Import.account_id == book.account.id).one()
            imp.file_sha256 = str(i) * 64
        sec = Security(tase_number="701", name="S701", currency="ILS", ticker="ABC.TA",
                       price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
        session.add(sec)
        session.flush()
        for book, price in zip(books[:holders], ("250", "400"), strict=False):
            trade(session, book, sec, day, price)
        job = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.PENDING,
                  created_at=datetime.now(UTC))  # fmt: skip
        session.add(job)
        session.commit()
        run_refresh(db, job.id)
        session.refresh(job)
        assert job.status is JobStatus.FAILED
        texts = set()
        for book in books[:holders]:
            out = job_out(session, job, {sec.id}, book.portfolio.id)
            [result] = [r for r in out.results if r.security_id == sec.id]
            assert (result.level, result.code) == ("failure", "prices_failed")
            assert [x for x in out.lines if "ABC.TA" in x] == [f"S701 (701): {result.text}"]
            texts.add(result.text)
        assert len(texts) == holders  # each its own reason
        trade(session, books[2], sec, day, "100")  # imported after the refresh
        later = job_out(session, job, {sec.id}, books[2].portfolio.id)
        [result] = [r for r in later.results if r.security_id == sec.id]
        assert result.text == "ABC.TA failed (its prices don't match the reports)"
        assert [x for x in later.lines if "ABC.TA" in x] == [f"S701 (701): {result.text}"]
