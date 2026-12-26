"""Another value tried for a property and saved nowhere (#514), worked out by hand. Invented places,
values and rates."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.analytics.property_value import TRIED, Entered, trying
from tik.api.figures_cache import cached
from tik.api.main import create_app
from tik.db.enums import PropertyValueKind, Role
from tik.db.models import Account, Portfolio, PropertyValue
from tik.marketdata.house_index import NATIONAL

from ..test_mortgage_figures import statement
from ..test_property_rows import save, value
from .test_access import as_user
from .test_properties import add, get, index
from .test_property_figures import figures, first, rate
from .test_routes import database, error

pytestmark = pytest.mark.stored_figures


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def ask(client: TestClient, home: int, **body: str) -> Any:
    return client.post(f"/api/properties/{home}/trial", json=body)


def trial(client: TestClient, home: int, day: str | None = None, amount: str | None = None,
          **body: str) -> Any:  # fmt: skip
    if day is not None and amount is not None:
        body |= {"day": day, "amount": amount}
    found = ask(client, home, **body)
    assert found.status_code == 200, found.text
    return found.json()


def bought(client: TestClient, amount: str = "1200000", **changes: Any) -> int:
    """Bought on 1 January 2023, with an index that rises by 12% after it."""
    home: int = add(client, city="Ariel", first_value=first(amount=amount), **changes)["account_id"]
    index(client, NATIONAL, _2022_12_01="100", _2024_06_01="112")
    return home


def now(client: TestClient) -> Any:
    """Everything a page shows of the property, to compare before and after a trial."""
    return get(client, "properties"), get(client, "summary"), client.get("/api/properties").json()


@pytest.mark.postgres
def test_a_value_on_the_purchase_day_is_carried_and_its_gain_said_apart(
    client: TestClient,
) -> None:
    home = bought(client)
    save(client, "10/03/2024,rent,owner,ILS,60000,,")
    found = trial(client, home, "2023-01-01", "1330000")
    assert (D(found["now"]["value"]), D(found["trial"]["value"])) == (1344000, 1489600)
    assert D(found["gain_on_day"]) == 130000 and found["day"] == "2023-01-01"
    assert D(found["difference"]["value"]) == D(found["difference"]["equity"]) == 145600
    # Nothing else is in the portfolio.
    assert (D(found["now"]["net_worth"]), D(found["trial"]["net_worth"])) == (1344000, 1489600)
    assert D(found["difference"]["net_worth"]) == 145600

    shown = figures(client, home)
    assert found["now"]["xirr"] == shown["xirr"]
    assert found["trial"]["xirr"]["rate"] > found["now"]["xirr"]["rate"]
    assert found["difference"]["xirr"] == pytest.approx(
        found["trial"]["xirr"]["rate"] - found["now"]["xirr"]["rate"]
    )
    # What was paid stays 1,200,000: worth as much as it says, the XIRR solves
    # 1,200,000 x (1 + r)^t = 60,000 x (1 + r)^s + 1,489,600.
    r = found["trial"]["xirr"]["rate"]
    end = date.fromisoformat(found["end"])
    years, since = ((end - d).days / 365 for d in (date(2023, 1, 1), date(2024, 3, 10)))
    assert 1200000 * (1 + r) ** years == pytest.approx(60000 * (1 + r) ** since + 1489600, rel=1e-3)
    points = {p["day"]: (D(p["now"]), D(p["trial"])) for p in found["points"]}
    assert points["2023-01-01"] == points["2024-05-31"] == (1200000, 1330000)
    assert points["2024-06-30"] == points[found["end"]] == (1344000, 1489600)


@pytest.mark.postgres
def test_a_trial_changes_nothing_stored(client: TestClient) -> None:
    home = bought(client)
    before = now(client)
    version = client.get("/api/data-version").json()
    trial(client, home, "2023-01-01", "1330000")
    trial(client, home, below_market="10")
    error(ask(client, home, day="2022-12-31", amount="1"), 422, "before_start")
    assert client.get("/api/data-version").json() == version
    assert now(client) == before
    with database(client).sessions() as session:
        [only] = session.scalars(select(PropertyValue)).all()
        assert (only.date, only.amount) == (date(2023, 1, 1), 1200000)


def test_a_later_day_leaves_what_was_before_it_and_values_after_it(client: TestClient) -> None:
    home = bought(client)
    value(client, home, "2024-07-01", "1500000")
    # Later values win on their own dates, so today's figures are the same.
    found = trial(client, home, "2023-06-15", "1000000")
    assert found["gain_on_day"] is None
    assert found["now"] == found["trial"] and D(found["trial"]["value"]) == 1500000
    assert D(found["difference"]["value"]) == 0 and found["difference"]["xirr"] == 0
    points = {p["day"]: (D(p["now"]), D(p["trial"])) for p in found["points"]}
    assert points["2023-06-14"] == (1200000, 1200000)
    assert points["2023-06-15"] == (1200000, 1000000)
    assert points["2024-06-30"] == (1344000, 1120000)
    assert points["2024-07-31"] == (1500000, 1500000)
    # In place of the later value, on its day.
    found = trial(client, home, "2024-07-01", "1600000")
    assert (D(found["trial"]["value"]), D(found["difference"]["value"])) == (1600000, 100000)


def test_a_trial_says_what_saving_the_value_would(client: TestClient) -> None:
    home = bought(client)
    bought_too = add(client, name="Other", first_value=first(amount="700000"))["account_id"]
    found = trial(client, home, "2024-03-01", "1300000")
    value(client, home, "2024-03-01", "1300000")
    [line] = [e for e in client.get("/api/properties").json() if e["account_id"] == home]
    assert found["trial"]["value"] == line["estimate"]["value"]
    assert D(found["trial"]["net_worth"]) == D(get(client, "summary")["total"]["value"])
    assert found["trial"]["xirr"] == figures(client, home)["xirr"]
    assert D(found["now"]["net_worth"]) == 1344000 + 700000 and bought_too != home


def test_a_price_below_the_market(client: TestClient) -> None:
    home = bought(client)
    found = trial(client, home, below_market="20")
    assert (found["day"], D(found["amount"])) == ("2023-01-01", 1500000)
    assert (D(found["gain_on_day"]), D(found["trial"]["value"])) == (300000, 1680000)
    assert D(trial(client, home, below_market="7.5")["amount"]) == D("1297297.30")
    # A lower value than the price is a loss of that day.
    assert D(trial(client, home, "2023-01-01", "1100000")["gain_on_day"]) == -100000


def test_a_renovation_on_the_purchase_day_comes_on_top_as_on_the_price(client: TestClient) -> None:
    home = bought(client)
    save(client, "01/01/2023,improvement,owner,ILS,100000,,")
    found = trial(client, home, "2023-01-01", "1330000")
    assert D(found["gain_on_day"]) == 130000
    assert (D(found["now"]["value"]), D(found["trial"]["value"])) == (1456000, 1601600)


def test_a_mortgage_stays_as_it_is(client: TestClient) -> None:
    """800,000 lent for a purchase of 1,000,000, of which 780,000 is still owed: a tenth more value
    is 45% more of the owner's own money."""
    home = add(client, has_mortgage=True)["account_id"]
    paid = {f"2023-{month:02}-01": "2000" for month in range(2, 12)}
    statement(client, home, 2023, "780000", paid, principal="20000")
    found = trial(client, home, "2023-01-01", "1100000")
    assert (D(found["now"]["equity"]), D(found["trial"]["equity"])) == (220000, 320000)
    assert D(found["difference"]["equity"]) == D(found["difference"]["net_worth"]) == 100000
    assert found["now"]["xirr"] == figures(client, home)["xirr"]
    assert found["trial"]["xirr"]["rate"] > found["now"]["xirr"]["rate"]
    assert D(found["gain_on_day"]) == 100000


def test_what_a_mortgage_owes_may_not_be_known_yet(client: TestClient) -> None:
    """Its only statement is this year's, so it is in no figure before the year ends."""
    home = add(client, has_mortgage=True)["account_id"]
    year = date.today().year
    statement(client, home, year, "780000", {f"{year}-05-01": "2000"}, principal="2000")
    found = trial(client, home, "2023-01-01", "1100000")
    for part in ("now", "trial", "difference"):
        assert found[part]["equity"] is found[part]["net_worth"] is None
    assert D(found["difference"]["value"]) == 100000


def test_what_is_still_to_pay_the_seller_is_of_the_price(client: TestClient) -> None:
    paid = [{"date": "2023-01-01", "amount": "400000", "paid_by": "owner"}]
    home = add(client, payments=paid)["account_id"]
    found = trial(client, home, "2023-01-01", "1100000")
    assert (D(found["now"]["equity"]), D(found["trial"]["equity"])) == (400000, 500000)


def test_a_home_lived_in_has_no_xirr(client: TestClient) -> None:
    home = bought(client, occupancy="lived_in")
    found = trial(client, home, "2023-01-01", "1330000")
    assert found["now"]["xirr"] is found["trial"]["xirr"] is found["difference"]["xirr"] is None
    assert D(found["trial"]["equity"]) == D(found["trial"]["net_worth"]) == 1489600


def test_without_a_purchase_it_starts_from_the_tried_value(client: TestClient) -> None:
    """Nothing says what was paid, so a value of the first day is what the return starts from."""
    home = add(client, first_value=first(kind="known_value"))["account_id"]
    found = trial(client, home, "2023-01-01", "1100000")
    assert found["gain_on_day"] is None and D(found["trial"]["value"]) == 1100000
    assert found["trial"]["xirr"]["rate"] == pytest.approx(0)
    error(ask(client, home, below_market="10"), 422, "no_purchase")


def test_a_property_abroad_is_in_its_currency_and_net_worth_in_shekels(client: TestClient) -> None:
    home = add(client, country="US", first_value=first(amount="100000"))["account_id"]
    found = trial(client, home, "2023-01-01", "110000")
    assert D(found["difference"]["value"]) == 10000 and found["trial"]["xirr"] is not None
    for part in ("now", "trial", "difference"):  # no exchange rate: it isn't in net worth
        assert found[part]["net_worth"] is None
    rate(client, _2023_01_01="3.5")
    found = trial(client, home, "2023-01-01", "110000")
    assert (D(found["now"]["net_worth"]), D(found["trial"]["net_worth"])) == (350000, 385000)


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"day": "2022-12-31", "amount": "1000000"}, "before_start"),
        ({"day": (date.today() + timedelta(days=1)).isoformat(), "amount": "1"}, "future_date"),
        ({"day": "2024-01-01", "amount": "0"}, "bad_amount"),
        ({"day": "2024-01-01", "amount": "1.234"}, "bad_amount"),
        ({"below_market": "0"}, "bad_percentage"),
        ({"below_market": "100"}, "bad_percentage"),
        ({"below_market": "7.555"}, "bad_percentage"),
        ({"below_market": "99." + "9" * 28}, "bad_percentage"),
        ({"day": "2024-01-01"}, "invalid_request"),
        ({"day": "2024-01-01", "amount": "1", "below_market": "5"}, "invalid_request"),
        ({}, "invalid_request"),
    ],
)
def test_what_can_be_tried(client: TestClient, body: dict[str, str], code: str) -> None:
    error(ask(client, bought(client), **body), 422, code)


def test_only_the_portfolios_own_property(client: TestClient) -> None:
    home = bought(client)
    other = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    asked = client.post(f"/api/properties/{home}/trial", json={"below_market": "5"},
                        headers={"X-Tik-Portfolio": str(other)})  # fmt: skip
    error(asked, 404, "property_not_found")


@pytest.mark.postgres
def test_a_viewer_may_try_a_value_and_no_one_else(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = bought(client)
    with database(client).sessions() as session:
        account = session.get_one(Account, home)
        portfolio, other = account.portfolio_id, Portfolio(name="Noa")
        session.add(other)
        session.commit()
        elsewhere = other.id
    as_user(client, monkeypatch, "noa@example.com", {portfolio: Role.VIEW})
    assert D(trial(client, home, "2023-01-01", "1330000")["trial"]["value"]) == 1489600
    as_user(client, monkeypatch, "dan@example.com", {elsewhere: Role.MANAGE})
    error(ask(client, home, below_market="5"), 404, "property_not_found")
    theirs = client.post(f"/api/properties/{home}/trial", json={"below_market": "5"},
                         headers={"X-Tik-Portfolio": str(portfolio)})  # fmt: skip
    error(theirs, 404, "portfolio_not_found")


def test_a_property_that_starts_after_the_figures_end(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tomorrow = date.today() + timedelta(days=1)
    monkeypatch.setattr("tik.api.routes.properties.local_today", lambda: tomorrow)
    home = add(client, first_value=first(tomorrow.isoformat()))["account_id"]
    error(ask(client, home, below_market="5"), 422, "not_started")


def test_no_stored_figure_is_served_or_kept_during_a_trial(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = bought(client)
    monkeypatch.setattr("tik.api.figures_cache.token", lambda session: pytest.fail("looked up"))
    with database(client).sessions() as session:
        account = session.get_one(Account, home)
        tried = Entered(date(2023, 1, 1), D(5), PropertyValueKind.KNOWN_VALUE)
        with trying(session, home, tried):
            assert cached(session, account.portfolio_id, "x", {}, int, lambda: 7) == 7
        assert TRIED not in session.info
