"""The risk figures beside the returns, as the Returns page asks for them. Invented values."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.analytics.series import month_end
from tik.api.main import create_app
from tik.db.enums import TransactionType
from tik.db.models import Portfolio, RiskFreeRate

from ..analytics.helpers import Book, flat_cpi
from .test_properties import add
from .test_property_figures import first
from .test_routes import database

pytestmark = pytest.mark.stored_figures  # checked against fresh figures on Postgres (old#541)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


@pytest.mark.postgres
def test_risk_figures_of_each_scope(client: TestClient) -> None:
    """Two whole years of an account (+3% and -1% in turn), beside a rented home."""
    home = add(client, first_value=first("2024-01-01"))["account_id"]
    with database(client).sessions() as session:
        flat_cpi(session)
        book = Book(session, session.scalars(select(Portfolio)).one())
        bank = book.account.id
        level, prices = D(100), {date(2024, 1, 1): D(100)}
        for i in range(24):
            level *= D("0.99") if i % 2 else D("1.03")
            day = month_end(date(2024 + i // 12, i % 12 + 1, 1))
            prices[day] = level.quantize(D("1e-12"))
            session.add(RiskFreeRate(currency="ILS", month=f"{day:%Y-%m}", rate=D("2.4")))
        x = book.security("1100001", prices)
        book.add(book.account, x, date(2024, 1, 1), TransactionType.BUY, "10", "-1000")
        session.commit()
        security = x.id
    params = {"end": "2025-12-31"}
    out = client.get("/api/analytics/returns", params=params).json()
    by_scope = {r["account_id"]: r["risk"] for r in out["all_time"]}
    figures = by_scope[bank]
    assert figures["months"] == 24 and figures["why"] is None and figures["left_out"] == []
    assert figures["nominal"]["volatility"] == pytest.approx(0.0707713, abs=1e-6)
    assert figures["nominal"]["fall"] == pytest.approx(-0.01)
    assert (figures["nominal"]["peak"], figures["nominal"]["trough"]) == (
        "2024-01-31", "2024-02-29")  # fmt: skip
    assert figures["sharpe"] == pytest.approx(1.356466, abs=1e-5)
    assert figures["real"] == pytest.approx(figures["nominal"])  # the index is flat
    assert by_scope[home]["nominal"] is None
    assert by_scope[home]["why"]["code"] == "risk_property"
    # The total is the other account's alone, and names the home it leaves out.
    total = by_scope[None]
    assert {k: v for k, v in total.items() if k != "left_out"} == {
        k: v for k, v in figures.items() if k != "left_out"
    }
    assert [(x["account_id"], x["why"]["code"]) for x in total["left_out"]] == [
        (home, "risk_property")]  # fmt: skip
    assert all(r["risk"] is None for r in out["rows"])  # calendar years have none
    plain = client.get("/api/analytics/returns", params=params | {"by": "security"}).json()
    (row,) = plain["rows"]
    assert row["security_id"] == security and row["risk"] == figures
    yearly = client.get("/api/analytics/returns",
                        params=params | {"by": "security", "yearly": True}).json()  # fmt: skip
    assert yearly["all_time"][0]["risk"] is None  # the page reads them from the other answer
    late = client.get("/api/analytics/returns", params=params | {"start": "2024-02-01"}).json()
    assert {r["risk"]["why"]["code"] for r in late["all_time"] if r["account_id"] != home} == {
        "risk_too_short"}  # fmt: skip
