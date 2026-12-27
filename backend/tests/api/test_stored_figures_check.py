"""The suite's own check that a stored figure equals a fresh computation (`no_stored_figures` in
`tests/conftest.py`, the `stored_figures` mark): a change another request commits while it compares
isn't reported, an outdated figure is (#252). The order of the commits is made here on purpose."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from tik.api import figures_cache
from tik.api.main import create_app
from tik.db.enums import PortfolioGroup, PriceUnit, SecurityKind
from tik.db.models import Account, AnalyticsCache, Security

from .test_analytics import build
from .test_routes import database

pytestmark = [pytest.mark.postgres_only, pytest.mark.stored_figures]


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def move(client: TestClient) -> Callable[[PortfolioGroup], None]:
    """Puts an account in a group, as another request would: the summary shows it."""
    account: int = build(client, "30/06/2025")[1].id

    def to(group: PortfolioGroup) -> None:
        with database(client).sessions() as session:
            session.get_one(Account, account).portfolio_group = group
            session.commit()

    to(PortfolioGroup.INVESTMENTS)
    return to


def unrelated() -> Security:
    """A row that moves the data version and changes no figure."""
    return Security(name="x", kind=SecurityKind.STOCK, currency="USD", price_unit=PriceUnit.MAJOR)


def summary(client: TestClient) -> bytes:
    resp = client.get("/api/analytics/summary", params={"end": "2025-06-30"})
    assert resp.status_code == 200, resp.text
    return resp.content


def test_a_change_committed_between_the_two_answers_is_not_reported(
    client: TestClient,
    move: Callable[[PortfolioGroup], None],
    monkeypatch: pytest.MonkeyPatch,
    no_stored_figures: list[str],
) -> None:
    before = summary(client)
    assert summary(client) == before  # stored: the next request reads it
    real, found = figures_cache._lookup, list[bool]()

    def look_up_then_change(*args: Any) -> Any:
        answer = real(*args)
        found.append(answer is not None)
        if len(found) == 1:
            move(PortfolioGroup.RETIREMENT)  # after the stored answer, before the fresh one
        return answer

    monkeypatch.setattr(figures_cache, "_lookup", look_up_then_change)
    after = summary(client)
    assert found[0] and not any(found[1:])  # the check asked again: the app computed by itself
    looked = len(found)
    assert after != before
    assert summary(client) == after and found[looked:] == [True]  # and serves it from then on
    assert no_stored_figures == []


@pytest.mark.parametrize("written_meanwhile", [False, True])
def test_an_outdated_figure_is_reported(
    client: TestClient,
    move: Callable[[PortfolioGroup], None],
    monkeypatch: pytest.MonkeyPatch,
    no_stored_figures: list[str],
    written_meanwhile: bool,
) -> None:
    """Also when something else is written during the first comparison."""
    before = summary(client)
    move(PortfolioGroup.RETIREMENT)
    real, lookups = figures_cache._lookup, list[str | None]()

    def of_any_version(engine: Any, key: Any, stamps: Any, model: Any) -> Any:
        with database(client).sessions() as session:
            version = session.scalar(
                select(AnalyticsCache.data_version).where(
                    AnalyticsCache.endpoint == key[1], AnalyticsCache.params == key[2]
                )
            )
            lookups.append(version)
            if written_meanwhile and len(lookups) == 1:
                session.add(unrelated())
                session.commit()
        return real(engine, key, (version, *stamps[1:]), model)

    monkeypatch.setattr(figures_cache, "_lookup", of_any_version)
    assert summary(client) == before
    assert len(lookups) == (2 if written_meanwhile else 1)
    assert len(no_stored_figures) == 1 and no_stored_figures[0].startswith("summary ")
    no_stored_figures.clear()  # reported, as it should be: this test passes


@pytest.mark.parametrize("order", ["cm", "cmc", "ccm", "ccmc"])
def test_a_change_the_data_version_missed_is_reported(
    no_stored_figures: list[str], order: str
) -> None:
    """Changes made in the app, counted (c) or missed (m): whatever comes before and after the
    missed one, and though the test itself asks for nothing."""
    with TestClient(create_app()) as client:
        account = build(client, "30/06/2025")[1].id
        for n, change in enumerate(order):
            with database(client).sessions.begin() as session:
                triggers = "ENABLE" if change == "c" else "DISABLE"
                session.execute(text(f"ALTER TABLE accounts {triggers} TRIGGER USER"))
            group = [PortfolioGroup.INVESTMENTS, PortfolioGroup.RETIREMENT][n % 2]
            resp = client.patch(f"/api/accounts/{account}", json={"portfolio_group": group})
            assert resp.status_code == 200, resp.text
            assert bool(no_stored_figures) == ("m" in order[: n + 1])
    assert any(found.startswith("summary ") for found in no_stored_figures)
    no_stored_figures.clear()  # reported, as it should be: this test passes
