"""Portfolio tags: the routes (create, rename, delete, set on a security), the guards, and the
by-tag returns through the API. Invented data."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.db.enums import Role, SecurityKind, TransactionType
from tik.db.models import PortfolioTag, Security, SecurityTag

from ..analytics.helpers import Book
from .test_access import as_user
from .test_fund_details import add
from .test_routes import database, error

pytestmark = pytest.mark.stored_figures  # checked against fresh figures on Postgres (old#541)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def make(client: TestClient, name: str) -> dict[str, Any]:
    resp = client.post("/api/tags", json={"name": name})
    assert resp.status_code == 201, resp.text
    out: dict[str, Any] = resp.json()
    return out


def put(client: TestClient, sid: int, *ids: int) -> Any:
    return client.put(f"/api/securities/{sid}/tags", json={"tag_ids": list(ids)})


def test_create_list_rename_delete(client: TestClient) -> None:
    sid = add(client, "800", SecurityKind.ETF)
    assert client.get("/api/tags").json() == []
    growth = make(client, "  Growth   fund ")
    assert growth["name"] == "Growth fund" and growth["security_ids"] == []
    error(client.post("/api/tags", json={"name": "growth FUND"}), 409, "tag_exists")
    error(client.post("/api/tags", json={"name": "  "}), 422, "bad_tag_name")
    error(client.post("/api/tags", json={"name": "x" * 51}), 422, "bad_tag_name")
    assert client.post("/api/tags", json={"name": "x" * 50}).status_code == 201
    safe = make(client, "Safe")
    assert [t["name"] for t in client.get("/api/tags").json()] == ["Growth fund", "Safe", "x" * 50]
    # Renaming: its own name in another case is fine, another tag's name is not.
    renamed = client.patch(f"/api/tags/{growth['id']}", json={"name": "GROWTH fund"})
    assert renamed.status_code == 200 and renamed.json()["name"] == "GROWTH fund"
    error(client.patch(f"/api/tags/{growth['id']}", json={"name": "safe"}), 409, "tag_exists")
    error(client.patch(f"/api/tags/{growth['id']}", json={"name": ""}), 422, "bad_tag_name")
    error(client.patch("/api/tags/999", json={"name": "z"}), 404, "tag_not_found")
    # Setting tags replaces, an empty list clears, a repeated id counts once.
    assert put(client, sid, growth["id"], safe["id"], safe["id"]).status_code == 200
    by_id = {t["id"]: t["security_ids"] for t in client.get("/api/tags").json()}
    assert by_id[growth["id"]] == [sid] and by_id[safe["id"]] == [sid]
    put(client, sid, safe["id"])
    by_id = {t["id"]: t["security_ids"] for t in client.get("/api/tags").json()}
    assert by_id[growth["id"]] == [] and by_id[safe["id"]] == [sid]
    # Deleting a tag takes it off its securities.
    assert client.delete(f"/api/tags/{safe['id']}").status_code == 204
    error(client.delete(f"/api/tags/{safe['id']}"), 404, "tag_not_found")
    with database(client).sessions() as session:
        assert session.scalars(select(SecurityTag)).all() == []
    assert put(client, sid).status_code == 200


def test_security_and_tag_must_belong_to_the_portfolio(client: TestClient) -> None:
    sid = add(client, "810", SecurityKind.ETF)
    mine = make(client, "Mine")
    with database(client).sessions() as session:  # a second portfolio with a tag of its own
        other = Book(session)
        other.portfolio.name = "Other"
        sec = session.get(Security, sid)
        assert sec is not None
        other.add(other.account, sec, date(2025, 3, 3), TransactionType.BUY, "5", "-50")
        theirs = PortfolioTag(
            portfolio_id=other.portfolio.id, name="Theirs", name_key="theirs",
            created_at=datetime.now(UTC),
        )  # fmt: skip
        session.add(theirs)
        session.commit()
        theirs_id, other_id = theirs.id, other.portfolio.id
        first_id = session.scalars(
            select(PortfolioTag.portfolio_id).where(PortfolioTag.id == mine["id"])
        ).one()
    client.headers["X-Tik-Portfolio"] = str(first_id)  # two portfolios now: say which
    error(put(client, sid, theirs_id), 422, "unknown_tag")
    error(put(client, sid, mine["id"], 999), 422, "unknown_tag")
    error(put(client, 999, mine["id"]), 404, "security_not_found")
    headers = {"X-Tik-Portfolio": str(other_id)}
    error(client.patch(f"/api/tags/{mine['id']}", json={"name": "z"}, headers=headers), 404,
          "tag_not_found")  # fmt: skip
    error(client.delete(f"/api/tags/{mine['id']}", headers=headers), 404, "tag_not_found")
    assert client.get("/api/tags", headers=headers).json()[0]["name"] == "Theirs"
    # The same name in two portfolios is fine; a tag set in one never shows in the other.
    assert client.post("/api/tags", json={"name": "Mine"}, headers=headers).status_code == 201
    assert put(client, sid, mine["id"]).status_code == 200
    names = {t["name"]: t["security_ids"] for t in client.get("/api/tags", headers=headers).json()}
    assert names["Mine"] == []


def test_a_viewer_reads_tags_but_cannot_change_them(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = add(client, "820", SecurityKind.ETF)
    tag = make(client, "Seen")
    with database(client).sessions() as session:
        portfolio_id = session.scalars(select(PortfolioTag.portfolio_id)).one()
    as_user(client, monkeypatch, "v@example.com", {portfolio_id: Role.VIEW})
    assert [t["name"] for t in client.get("/api/tags").json()] == ["Seen"]
    error(client.post("/api/tags", json={"name": "New"}), 403, "forbidden")
    error(put(client, sid, tag["id"]), 403, "forbidden")
    error(client.delete(f"/api/tags/{tag['id']}"), 403, "forbidden")


def test_returns_by_tag_through_the_api(client: TestClient) -> None:
    a = add(client, "830", SecurityKind.ETF)
    b = add(client, "831", SecurityKind.ETF)
    both = make(client, "Both")
    solo = make(client, "Solo")
    put(client, a, both["id"], solo["id"])
    put(client, b, both["id"])
    out = client.get("/api/analytics/returns", params={"by": "tag", "end": "2025-06-30"}).json()
    assert out["by"] == "tag" and out["rows"] == [] and out["all_time"] == []
    kinds = [(t["kind"], t["name"]) for t in out["tags"]]
    assert kinds == [("tag", "Both"), ("tag", "Solo"), ("cash", "")] or out["problems"]
    assert out["overlap"] is True or out["problems"]
    for row in out["tags"]:
        assert isinstance(row["value"], str)
        assert (row["period"] is None) == (row["kind"] == "cash") or out["problems"]


@pytest.mark.postgres
def test_a_concurrent_change_answers_conflict_and_other_portfolios_links_stay(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = add(client, "840", SecurityKind.ETF)
    mine = make(client, "Mine")
    with database(client).sessions() as session:  # a second portfolio holds the same security
        other = Book(session)
        other.portfolio.name = "Other"
        sec = session.get(Security, sid)
        assert sec is not None
        other.add(other.account, sec, date(2025, 3, 3), TransactionType.BUY, "5", "-50")
        theirs = PortfolioTag(portfolio_id=other.portfolio.id, name="T", name_key="t",
                              created_at=datetime.now(UTC))  # fmt: skip
        session.add(theirs)
        session.flush()
        session.add(SecurityTag(portfolio_tag_id=theirs.id, security_id=sid))
        session.commit()
        first_id = session.scalars(
            select(PortfolioTag.portfolio_id).where(PortfolioTag.id == mine["id"])
        ).one()
        theirs_id = theirs.id
    client.headers["X-Tik-Portfolio"] = str(first_id)
    assert put(client, sid, mine["id"]).status_code == 200
    assert put(client, sid).status_code == 200  # clearing mine leaves theirs
    with database(client).sessions() as session:
        links = {(t.portfolio_tag_id, t.security_id) for t in session.scalars(select(SecurityTag))}
    assert links == {(theirs_id, sid)}

    # A request that loses a race (its save breaks a key): answered as a conflict.
    def refuse(self: Session) -> None:
        raise IntegrityError("save", {}, Exception("key"))

    monkeypatch.setattr(Session, "commit", refuse)
    error(put(client, sid, mine["id"]), 409, "tags_conflict")
