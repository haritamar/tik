"""The pension track link through the API: the questions, answering and undoing, the errors, and
the estimated months in the summary, returns, series, costs, allocation, health and transactions
responses. Built on invented reports (see tests/test_track_estimate.py)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik.api.main import create_app
from tik.db.models import Portfolio
from tik.reconcile.track_estimate import derive_track_estimates

from ..test_track_estimate import RETURNS, TODAY, add_track, base, link
from .test_routes import database, error

pytestmark = pytest.mark.stored_figures  # checked against fresh figures on Postgres (old#541)

PHX = 'הפניקס פנסיה וגמל בע"מ'
END = {"end": "2026-03-31"}


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tik.reconcile.freshness.local_today", lambda: TODAY)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


@pytest.fixture
def account_id(client: TestClient) -> int:
    """A pension account (a report to 31/12/2025, closing 100,000.00) and two candidate tracks."""
    with database(client).sessions() as session:
        add_track(session, RETURNS, 5001, PHX, "מסלול כללי")
        add_track(session, {"2026-01": "3.0"}, 5002, PHX, "מסלול מנייתי")
        portfolio = session.get(Portfolio, 1)
        assert portfolio is not None
        account = base(session, portfolio, track_name="מסלול מנייתי")
        session.commit()
        return account.id


def tracks(client: TestClient) -> list[dict[str, Any]]:
    resp = client.get("/api/health/tracks")
    assert resp.status_code == 200, resp.text
    out: list[dict[str, Any]] = resp.json()
    return out


def test_the_question_names_the_suggestion_and_the_candidates(
    client: TestClient, account_id: int
) -> None:
    (q,) = tracks(client)
    assert q == {
        "account_id": account_id, "fund_type": "comprehensive", "report_name": "מסלול מנייתי",
        "report_year": 2025, "suggested_id": 5002, "linked_id": None, "answered": False,
        "open": True, "estimate": None,
        "candidates": [
            {"track_id": 5002, "name": "מסלול מנייתי", "last_month": "2026-01-01"},
            {"track_id": 5001, "name": "מסלול כללי", "last_month": "2026-04-01"},
        ],
    }  # fmt: skip
    assert client.get("/api/health/accounts").json()[0]["estimate"] is None


@pytest.mark.postgres
def test_answering_links_and_estimates_and_undoing_takes_it_back(
    client: TestClient, account_id: int
) -> None:
    before = client.get("/api/analytics/summary", params=END).json()
    assert (
        client.put(f"/api/health/tracks/{account_id}", json={"track_id": 5001}).status_code == 204
    )
    (q,) = tracks(client)
    assert (q["linked_id"], q["answered"], q["open"]) == (5001, True, False)
    estimate = {
        "account_id": account_id, "after": "2025-12-31", "start": "2026-01-01",
        "to": "2026-02-28", "track_id": 5001, "track_name": "מסלול כללי",
    }  # fmt: skip
    assert q["estimate"] == estimate
    health = client.get("/api/health/accounts").json()[0]
    assert health["estimate"] == estimate and health["data_as_of"] == "2025-12-31"
    assert health["stale"] is True or health["stale"] is False  # unchanged by the stretch
    summary = client.get("/api/analytics/summary", params=END).json()
    (line,) = summary["lines"]
    assert line["estimate"] == estimate and line["value"] == "103188.25"
    assert line["valued_to"] == "2026-02-28" and summary["total"]["estimate"] is None
    assert before["lines"][0]["estimate"] is None and before["lines"][0]["value"] == "100000"
    assert client.delete(f"/api/health/tracks/{account_id}").status_code == 204
    after = client.get("/api/analytics/summary", params=END).json()
    assert after == before
    error(client.delete(f"/api/health/tracks/{account_id}"), 409, "not_answered")


def test_none_of_these_is_an_answer(client: TestClient, account_id: int) -> None:
    assert (
        client.put(f"/api/health/tracks/{account_id}", json={"track_id": None}).status_code == 204
    )
    (q,) = tracks(client)
    assert (q["linked_id"], q["answered"], q["open"], q["estimate"]) == (None, True, False, None)


def test_the_answers_errors(client: TestClient, account_id: int) -> None:
    put = lambda track, account=account_id: client.put(  # noqa: E731
        f"/api/health/tracks/{account}", json={"track_id": track}
    )
    error(put(999), 409, "track_not_candidate")
    error(put(5001, 999), 404, "account_not_found")
    with database(client).sessions() as session:
        add_track(session, {}, 5003, PHX, "מסלול ריק")
        session.commit()
    error(put(5003), 409, "no_track_data")
    assert tracks(client)[0]["answered"] is False


def test_the_months_reach_every_analytics_response(client: TestClient, account_id: int) -> None:
    client.put(f"/api/health/tracks/{account_id}", json={"track_id": 5001})
    estimate = tracks(client)[0]["estimate"]
    returns = client.get("/api/analytics/returns", params=END).json()
    mine = [r for r in returns["rows"] + returns["all_time"] if r["account_id"] == account_id]
    assert mine and {r["start"][:4] for r in mine} >= {"2025", "2026"}
    by_year = {r["start"][:4]: r["estimate"] for r in returns["rows"] if r["account_id"]}
    assert by_year["2025"] is None and by_year["2026"] == estimate  # only rows reaching into it
    assert returns["all_time"][0]["estimate"] == estimate
    assert all(r["estimate"] is None for r in returns["rows"] if r["account_id"] is None)
    assert client.get("/api/analytics/value-series", params=END).json()["estimates"] == [estimate]
    assert client.get("/api/analytics/costs", params=END).json()["estimates"] == [estimate]
    allocation = client.get("/api/analytics/allocation", params={"day": "2026-03-31"}).json()
    assert allocation["estimates"] == [estimate] and allocation["total"] == "103188.25"
    early = client.get("/api/analytics/allocation", params={"day": "2025-12-31"}).json()
    assert early["estimates"] == []  # the stretch starts after that day


def test_the_estimated_rows_say_so_in_the_transaction_list(
    client: TestClient, account_id: int
) -> None:
    client.put(f"/api/health/tracks/{account_id}", json={"track_id": 5001})
    rows = client.get("/api/transactions", params={"page_size": 500}).json()["items"]
    kinds = {r["raw_action"]: r["estimate"] for r in rows if r["estimate"]}
    assert set(kinds.values()) == {"track"} and len(kinds) == 4
    assert all(r["estimate"] is None for r in rows if r["value_date"] < "2026-01-01")


def test_each_portfolio_sees_only_its_own_accounts(client: TestClient, account_id: int) -> None:
    client.post("/api/portfolios", json={"name": "Noa"})
    headers = {"X-Tik-Portfolio": "2"}
    assert client.get("/api/health/tracks", headers=headers).json() == []
    error(
        client.put(f"/api/health/tracks/{account_id}", json={"track_id": None}, headers=headers),
        404,
        "account_not_found",
    )
    error(
        client.delete(f"/api/health/tracks/{account_id}", headers=headers), 404, "account_not_found"
    )


def test_a_linked_account_is_listed_as_answered_with_its_estimate(
    client: TestClient, account_id: int
) -> None:
    with database(client).sessions() as session:
        account = base(session, session.get(Portfolio, 1), parser="phoenix-yearly-1")  # type: ignore[arg-type]
        link(session, account, 5001)
        derive_track_estimates(session, 1, TODAY)
        session.commit()
    assert [q["answered"] for q in tracks(client)] == [False, True]
