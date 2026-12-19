"""The history before the transactions in the API (old#285): what each page gets, and the question
about a change that looks like a split. All figures are invented."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik.api.main import create_app
from tik.db.models import Account, Portfolio

from ..analytics.helpers import flat_cpi
from ..analytics.test_early import END, otsar, statement
from ..analytics.test_known import World, d
from .test_routes import database, error

pytestmark = pytest.mark.stored_figures  # checked against fresh figures on Postgres (old#541)

AT = {"end": END.isoformat()}


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def ids(client: TestClient) -> dict[str, int]:
    """Ten units became a hundred in February, at about the same value."""
    with database(client).sessions() as session:
        flat_cpi(session)
        w = World(session)
        a = w.security("1111111", {d(31, 3): "12", END: "13"})
        account: Account = otsar(w, {a: "100"})
        statement(w, account, d(31, 1), {a: ("10", "100", "1000")})
        statement(w, account, d(28, 2), {a: ("100", "11", "1100")})
        other = Portfolio(name="Other")
        session.add(other)
        session.commit()
        return {"account": account.id, "security": a.id, "mine": w.portfolio.id,
                "other": other.id}  # fmt: skip


def test_the_question_and_what_it_holds_back(client: TestClient, ids: dict[str, int]) -> None:
    mine = {"X-Tik-Portfolio": str(ids["mine"])}
    other = {"X-Tik-Portfolio": str(ids["other"])}

    def get(url: str, **params: Any) -> Any:
        resp = client.get(url, params=AT | params, headers=mine)
        assert resp.status_code == 200, resp.text
        return resp.json()

    asked = get("/api/health/splits")
    assert asked == {"answered": [], "questions": [{
        "account_id": ids["account"], "security_id": ids["security"], "security_name": "S1111111",
        "start": "2025-01-31", "end": "2025-02-28", "units_before": "10",
        "units_after": "100"}]}  # fmt: skip
    codes = [n["code"] for n in get("/api/analytics/returns")["problems"]]
    assert codes == ["statements_wait_for_answer"]
    assert get("/api/analytics/summary")["lines"][0]["since"] == "2025-03-01"

    q = {"account_id": ids["account"], "security_id": ids["security"], "start": "2025-01-31",
         "end": "2025-02-28", "split": True}  # fmt: skip
    url = "/api/health/splits"
    error(client.post(url, json=q, headers=other), 404, "account_not_found")
    error(client.post(url, json=q | {"end": "2025-02-27"}, headers=mine), 409, "not_suggested")
    assert client.post(url, json=q, headers=mine).status_code == 204
    assert client.get(url, headers=other).json() == {"answered": [], "questions": []}
    found = get(url)
    assert found["questions"] == [] and found["answered"][0]["split"] is True

    estimated = [{"account_id": ids["account"], "start": "2025-02-01", "exact_from": "2025-04-01"}]
    summary = get("/api/analytics/summary")
    assert summary["estimated_history"] == estimated
    assert summary["lines"][0]["exact_from"] == summary["total"]["exact_from"] == "2025-04-01"
    assert summary["total"]["this_year"]["exact_from"] == "2025-04-01"
    returns = get("/api/analytics/returns")
    assert returns["estimated_history"] == estimated and returns["problems"] == []
    assert [r["exact_from"] for r in returns["rows"] + returns["all_time"]] == ["2025-04-01"] * 2
    exact = get("/api/analytics/returns", start="2025-04-01")["all_time"][0]
    assert (exact["start"], exact["exact_from"]) == ("2025-04-01", None)
    for by in ("security", "tag"):
        out = get("/api/analytics/returns", by=by)
        row = out["rows"][0] if by == "security" else out["tags"][0]["period"]
        assert (row["start"], row["exact_from"]) == ("2025-02-01", "2025-04-01")
    series = get("/api/analytics/value-series")
    assert series["estimated_history"] == estimated and series["points"][0]["value"] == "1100"
    assert get("/api/analytics/value-series", start="2025-04-01")["estimated_history"] == []
    one = get("/api/analytics/value-series", security_id=ids["security"])
    assert one["estimated_history"] == estimated and one["points"] == series["points"]
    assert get("/api/analytics/allocation", day="2025-02-28")["estimated_history"] != []
    assert get("/api/analytics/allocation", day="2025-06-30")["estimated_history"] == []
    assert [y["start"] for y in get("/api/analytics/costs")["rows"]] == ["2025-04-01"]

    answer = f"{url}/{found['answered'][0]['id']}"
    error(client.delete(answer, headers=other), 404, "split_answer_not_found")
    assert client.delete(answer, headers=mine).status_code == 204
    error(client.delete(answer, headers=mine), 404, "split_answer_not_found")
    assert get(url) == asked
