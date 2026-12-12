"""`/securities/{id}/classification`: what is derived, the user's tag and what counts; the guards
and error codes; a tag is shared across portfolios. Invented data."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik.api.main import create_app
from tik.db.enums import SecurityKind, TransactionType
from tik.db.models import Security, SecurityClassification
from tik.marketdata.fund_catalog import FundEntry

from ..analytics.helpers import Book
from .test_fund_details import add, book_of, catalog  # noqa: F401  (the fixture)
from .test_routes import database, error


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def url(sid: int) -> str:
    return f"/api/securities/{sid}/classification"


def put(client: TestClient, sid: int, **body: Any) -> Any:
    return client.put(url(sid), json=body)


def test_a_fund_not_in_the_catalog_is_unclassified_until_tagged(
    client: TestClient,
    catalog: dict[str, FundEntry],  # noqa: F811
) -> None:
    sid = add(client, "500", SecurityKind.ETF)
    out = client.get(url(sid)).json()
    assert out["security_id"] == sid and out["kind"] == "etf" and out["manual"] is None
    assert out["derived"] == out["effective"]
    assert out["look_through"] is None
    assert out["effective"]["asset_class"] == "unclassified"
    assert out["effective"]["classes"] == [{"asset_class": "unclassified", "pct": "100"}]
    assert (out["effective"]["region"], out["effective"]["style"]) == (
        "unclassified",
        "unclassified",
    )
    assert out["effective"]["manager"] == {
        "kind": "unclassified",
        "name": None,
        "institution": None,
    }

    saved = put(
        client,
        sid,
        asset_class="bonds",
        guaranteed=True,
        region="israel",
        style="government",
        manager="  Acme Funds ",
    ).json()
    assert saved["manual"] == {
        "asset_class": "bonds",
        "guaranteed": True,
        "region": "israel",
        "style": "government",
        "manager": "Acme Funds",
    }
    eff = saved["effective"]
    assert eff["classes"] == [{"asset_class": "bonds", "pct": "100"}] and eff["guaranteed"]
    assert (
        eff["class_source"],
        eff["region_source"],
        eff["style_source"],
        eff["manager_source"],
    ) == ("manual",) * 4
    assert eff["manager"]["name"] == "Acme Funds" and eff["estimated"] is False
    assert saved["derived"]["asset_class"] == "unclassified"  # what tik derives is still shown
    assert client.get(url(sid)).json() == saved


def test_a_fund_in_the_catalog_shows_its_look_through(
    client: TestClient,
    catalog: dict[str, FundEntry],  # noqa: F811
) -> None:
    catalog["600"] = FundEntry(
        number="600",
        kind="etf",
        share_band="3",
        manager=None,
        classification="Leveraged - Leveraged, High-Risk - Stocks Abroad",
    )
    sid = add(client, "600", SecurityKind.ETF)
    out = client.get(url(sid)).json()
    assert out["look_through"] is None  # no figure: the whole is unclassified, not looked through
    assert out["effective"]["classes"] == [{"asset_class": "unclassified", "pct": "100"}]
    assert (out["effective"]["region"], out["effective"]["style"]) == ("abroad", "leveraged")


def test_leverage_shows_as_a_negative_line(
    client: TestClient,
    catalog: dict[str, FundEntry],  # noqa: F811
) -> None:
    catalog["601"] = FundEntry(number="601", kind="mutual_fund", class_major="Flexible")
    sid = add(client, "601", SecurityKind.MUTUAL_FUND)
    with database(client).sessions() as session:
        from tik.db.models import FundMetadata

        session.add(FundMetadata(security_id=sid, equity_exposure_pct=D(150)))
        session.commit()
    out = client.get(url(sid)).json()
    assert out["look_through"]["classes"] == [
        {"asset_class": "stocks", "pct": "150"},
        {"asset_class": "leverage", "pct": "-50"},
    ]
    assert out["look_through"]["estimated"] is True  # the bond figure is unknown


def test_the_errors(client: TestClient) -> None:
    sid = add(client, "700", SecurityKind.ETF)
    error(put(client, sid, asset_class="unclassified"), 422, "bad_class")
    error(put(client, sid, region="unclassified"), 422, "bad_region")
    error(put(client, sid, style="unclassified"), 422, "bad_style")
    error(put(client, sid, guaranteed=True), 422, "guaranteed_not_bonds")
    error(put(client, sid, guaranteed=True, asset_class="stocks"), 422, "guaranteed_not_bonds")
    error(put(client, sid, manager="   "), 422, "bad_manager")
    error(put(client, sid, manager="x" * 101), 422, "bad_manager")
    error(put(client, sid, asset_class="gold"), 422, "invalid_request")
    assert put(client, sid, manager="x" * 100).status_code == 200
    with database(client).sessions() as session:
        assert session.get(SecurityClassification, sid) is not None


def test_all_null_removes_the_tag(client: TestClient) -> None:
    sid = add(client, "710", SecurityKind.ETF)
    put(client, sid, region="europe")
    with database(client).sessions() as session:
        assert session.get(SecurityClassification, sid) is not None
    out = put(client, sid).json()
    assert out["manual"] is None and out["effective"]["region"] == "unclassified"
    with database(client).sessions() as session:
        assert session.get(SecurityClassification, sid) is None
    assert put(client, sid, manager=None, guaranteed=False).json()["manual"] is None  # no row


def test_a_new_tag_replaces_the_old_one(client: TestClient) -> None:
    sid = add(client, "720", SecurityKind.ETF)
    put(client, sid, asset_class="stocks", region="europe")
    out = put(client, sid, style="sector").json()
    assert out["manual"] == {
        "asset_class": None,
        "guaranteed": False,
        "region": None,
        "style": "sector",
        "manager": None,
    }


def test_any_held_security_can_be_tagged_and_unknown_or_unheld_is_not_found(
    client: TestClient,
) -> None:
    stock = add(client, "730", SecurityKind.STOCK)
    out = put(client, stock, asset_class="real_estate").json()
    assert out["effective"]["asset_class"] == "real_estate"
    assert out["derived"]["asset_class"] == "stocks" and out["derived"]["region"] == "israel"
    assert out["derived"]["manager"]["kind"] == "direct"
    sold = add(client, "731", SecurityKind.ETF, held=False)
    assert client.get(url(sold)).status_code == 200  # traded by the portfolio: still its own
    error(client.get(url(999)), 404, "security_not_found")
    error(put(client, 999, region="israel"), 404, "security_not_found")


def test_a_portfolio_that_does_not_hold_it_gets_not_found_and_a_tag_is_shared(
    client: TestClient,
) -> None:
    sid = add(client, "740", SecurityKind.ETF)
    lone = add(client, "741", SecurityKind.ETF)  # held by the first portfolio only
    with database(client).sessions() as session:  # a second portfolio holds the same security
        other = Book(session)
        other.portfolio.name = "Other"
        sec = session.get(Security, sid)
        assert sec is not None
        other.add(other.account, sec, date(2025, 3, 3), TransactionType.BUY, "5", "-50")
        session.commit()
        other_id = other.portfolio.id
    mine, theirs = {"X-Tik-Portfolio": "1"}, {"X-Tik-Portfolio": str(other_id)}
    put_ = client.put(url(sid), json={"region": "europe"}, headers=mine)
    assert put_.status_code == 200
    assert client.get(url(sid), headers=theirs).json()["effective"]["region"] == "europe"
    # Only the holder can see or change it.
    error(client.get(url(lone), headers=theirs), 404, "security_not_found")
    error(client.put(url(lone), json={}, headers=theirs), 404, "security_not_found")


def test_a_save_that_loses_the_race_retries_as_an_update(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.orm import Session

    sid = add(client, "750", SecurityKind.ETF)
    put(client, sid, region="europe")  # the row another request made first
    real_get = Session.get
    calls = {"n": 0}

    def blind_once(self: Session, entity: Any, ident: Any, *a: Any, **k: Any) -> Any:
        if entity is SecurityClassification:
            calls["n"] += 1
            if calls["n"] <= 2:  # the look before the empty check, then the first save's look
                return None
        return real_get(self, entity, ident, *a, **k)

    monkeypatch.setattr(Session, "get", blind_once)
    out = put(client, sid, region="asia_pacific")
    assert out.status_code == 200, out.text
    assert out.json()["manual"]["region"] == "asia_pacific"


def test_a_viewer_cannot_tag(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from tik.db.enums import Role

    from .test_access import as_user, two

    ids = two.__wrapped__(client)  # type: ignore[attr-defined]
    as_user(client, monkeypatch, "noa@example.com", {ids["Noa"]: Role.VIEW})
    resp = client.put(
        url(1), json={"region": "israel"}, headers={"X-Tik-Portfolio": str(ids["Noa"])}
    )
    error(resp, 403, "admin_only")  # shared data: refused before the portfolio is looked at
