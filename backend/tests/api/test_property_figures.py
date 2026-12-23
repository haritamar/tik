"""A property's own return by year, and what the Real estate page's form saves (#33), worked out by
hand. Invented places, values and rates."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from tik.api.main import create_app
from tik.db.enums import FxSource
from tik.db.models import Cpi, FxRate
from tik.marketdata.cpi import parse_page

from ..test_property_rows import save, value
from .test_properties import add, get
from .test_routes import database, error

pytestmark = pytest.mark.stored_figures  # checked against fresh figures on Postgres (old#541)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def first(day: str = "2023-01-01", amount: str = "1000000", kind: str = "purchase") -> Any:
    return {"date": day, "amount": amount, "kind": kind}


def figures(client: TestClient, home: int) -> Any:
    [found] = [p for p in get(client, "properties")["properties"] if p["account_id"] == home]
    return found


def rate(client: TestClient, **days: str) -> None:
    with database(client).sessions() as session:
        for day, found in days.items():
            on = date.fromisoformat(day[1:].replace("_", "-"))
            session.add(FxRate(currency="USD", date=on, rate_to_ils=D(found), source=FxSource.BOI))
        session.commit()


@pytest.mark.postgres
def test_a_year_splits_into_rent_and_the_change_in_value(client: TestClient) -> None:
    home = add(client, costs=[{"amount": "50000"}])["account_id"]
    save(
        client,
        "10/03/2023,rent,owner,ILS,60000,,",
        "10/04/2023,repair,owner,ILS,7500,,",
        "02/07/2024,improvement,owner,ILS,100000,,",  # 183 of the year's 366 days are left
        "10/08/2024,rent,manager,ILS,58050,,",
        "11/08/2024,insurance,owner,ILS,2000,,",
        "12/08/2024,withdrawal,manager,ILS,50000,,",
    )
    value(client, home, "2023-12-31", "1071000")
    value(client, home, "2024-12-31", "1227050")
    found = figures(client, home)
    year, second, *later = found["periods"]

    # Bought on the year's first day: D = 1,050,000.
    assert (year["start"], year["end"], year["partial"]) == ("2023-01-01", "2023-12-31", False)
    assert (year["put_in"], year["change"], year["net_rent"]) == ("1050000.00", "21000.00", "52500")
    assert year["income"] == pytest.approx(0.05) and year["capital"] == pytest.approx(0.02)
    assert year["total"] == pytest.approx(0.07)
    assert year["yield_on_cost"] == pytest.approx(0.05)
    # D = 1,071,000 + 100,000 x 183 / 366 = 1,121,000.
    assert (second["put_in"], second["change"]) == ("100000", "56050.00")
    assert second["net_rent"] == "56050"
    assert second["income"] == pytest.approx(0.05) and second["capital"] == pytest.approx(0.05)
    assert second["total"] == pytest.approx(0.1)
    assert second["yield_on_cost"] == pytest.approx(56050 / 1150000)
    assert all(p["change"] == "0.00" and p["total"] == 0 for p in later)  # no index: flat
    assert later[-1]["end"] == date.today().isoformat()

    # Since the purchase: amounts, and the same XIRR as Returns shows for the account.
    assert (found["put_in"], found["change"], found["net_rent"]) == (
        "1150000.00", "77050.00", "108550")  # fmt: skip
    assert (found["purchase_costs"], found["costs_in_rows"]) == ("50000", False)
    assert (found["last_rent"], found["held"]) == ("2024-08-10", "8050")
    [whole] = get(client, "returns")["all_time"]
    assert (
        found["xirr"]["rate"] == pytest.approx(whole["mwr"]["rate"]) and found["xirr"]["rate"] > 0
    )
    assert found["xirr_ils"] is None and year["total_ils"] is None
    total = get(client, "properties")
    assert (total["value"], total["left_out"]) == ("1227050.00", [])


def test_the_costs_of_buying_count_once(client: TestClient) -> None:
    """Typed ones lower every return as a file's do, and give way to them."""
    typed = add(client, name="Typed", costs=[{"amount": "50000"}])["account_id"]
    filed = add(client, name="Filed", costs=[{"amount": "1"}])["account_id"]
    save(client, "01/01/2023,purchase_costs,,ILS,20000,tax,",
         "01/01/2023,purchase_costs,,ILS,30000,lawyer,", home="Filed")  # fmt: skip
    one, other = figures(client, typed), figures(client, filed)
    assert (one["costs_in_rows"], other["costs_in_rows"]) == (False, True)
    assert one["purchase_costs"] == other["purchase_costs"] == "50000"
    assert one["periods"] == other["periods"] and one["xirr"] == other["xirr"]
    assert one["xirr"]["rate"] < 0
    rows = {r["account_id"]: r["mwr"] for r in get(client, "returns")["all_time"]}
    assert rows[typed] == rows[filed] == one["xirr"]


def test_a_part_of_a_year_and_a_known_value(client: TestClient) -> None:
    day = date(2023, 10, 1)
    home = add(client, first_value=first(day.isoformat(), kind="known_value"))["account_id"]
    value(client, home, "2023-12-31", "1010000")
    found = figures(client, home)
    year = found["periods"][0]
    assert year["partial"] and year["start"] == "2023-10-01"
    # What it was worth isn't money put in, so nothing says what it cost.
    assert (found["first_value"], found["put_in"], year["put_in"]) == ("1000000.00", "0", "0")
    assert year["yield_on_cost"] is None and year["change"] == "10000.00"
    assert year["capital"] == year["total"] == pytest.approx(0.01) and year["income"] == 0
    assert found["purchase_costs"] == "0" and found["last_rent"] is None


def test_a_renovation_a_manager_paid_is_money_put_in_too(client: TestClient) -> None:
    home = add(client)["account_id"]
    save(client, "01/01/2023,deposit,manager,ILS,100000,,",
         "02/01/2023,improvement,manager,ILS,100000,,")  # fmt: skip
    year = figures(client, home)["periods"][0]
    assert (year["put_in"], year["change"], year["net_rent"]) == ("1100000.00", "0.00", "0")


def test_a_home_its_owner_lives_in_has_only_its_capital_return(client: TestClient) -> None:
    home = add(client, occupancy="lived_in")["account_id"]
    save(client, "10/03/2023,insurance,owner,ILS,1000,,")
    value(client, home, "2023-12-31", "1100000")
    found = figures(client, home)
    year = found["periods"][0]
    assert year["capital"] == pytest.approx(0.1)
    assert found["xirr"] is found["net_rent"] is None
    assert {year[k] for k in ("income", "total", "net_rent", "yield_on_cost")} == {None}


@pytest.mark.postgres
def test_a_property_in_dollars_is_shown_in_both(client: TestClient) -> None:
    home = add(client, country="US", first_value=first(amount="100000"))["account_id"]
    value(client, home, "2023-12-31", "110000")
    found = figures(client, home)
    assert found["value_ils"] is found["xirr_ils"] is found["periods"][0]["total_ils"] is None
    both = get(client, "properties")
    assert (both["value"], both["left_out"]) == ("0", [home])
    assert found["periods"][0]["total"] == pytest.approx(0.1) and found["xirr"]["rate"] > 0

    rate(client, _2023_01_01="3.5", _2023_12_31="3.85")
    found = figures(client, home)
    # 350,000 to 423,500.
    assert found["periods"][0]["total_ils"] == pytest.approx(0.21)
    assert found["periods"][0]["total"] == pytest.approx(0.1)
    assert found["value_ils"] == "423500.0000"
    assert found["xirr_ils"]["rate"] > found["xirr"]["rate"]
    [whole] = get(client, "returns", currency="USD")["all_time"]
    assert whole["mwr"] == found["xirr"]


def test_rates_that_start_late_leave_the_shekel_figures_out(client: TestClient) -> None:
    home = add(client, country="US", first_value=first(amount="100000"))["account_id"]
    rate(client, _2024_06_03="3.5")
    found = figures(client, home)
    assert found["xirr_ils"] is None and found["xirr"] is not None
    assert found["periods"][0]["total_ils"] is None and D(found["value_ils"]) == 350000


def test_a_property_starting_after_the_figures_end_has_none(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shortly after midnight in Israel the server's day can be the one before."""
    tomorrow = date.today() + timedelta(days=1)
    monkeypatch.setattr("tik.api.routes.properties.local_today", lambda: tomorrow)
    add(client, first_value=first(tomorrow.isoformat()))
    assert get(client, "properties")["properties"] == []


# --- the form --------------------------------------------------------------------------------


def test_the_form_adds_the_costs_and_a_current_value(client: TestClient) -> None:
    home = add(client, costs=[{"amount": "12000.50"}], current_value=first("2024-05-01", "1200000",
                                                                      "appraisal"))  # fmt: skip
    assert [c["amount"] for c in home["costs"]] == ["12000.5"]
    assert [v["kind"] for v in home["values"]] == ["purchase", "appraisal"]
    url = "/api/properties"
    known = first(kind="known_value")

    def made(**changes: Any) -> Any:
        body = {"name": "X", "country": "IL", "occupancy": "rented", "first_value": first()}
        return client.post(url, json=body | changes)

    error(made(costs=[{"amount": "5"}], first_value=known), 422, "costs_without_purchase")
    error(made(costs=[{"amount": "0"}]), 422, "bad_costs")
    error(made(costs=[{"amount": "5.001"}]), 422, "bad_costs")
    error(made(current_value=first("2022-01-01", kind="appraisal")), 422, "before_purchase")
    assert len(client.get(url).json()) == 1  # nothing half-added


def test_the_form_corrects_everything_at_once(client: TestClient) -> None:
    home = add(client, costs=[{"amount": "12000"}])
    url = f"/api/properties/{home['account_id']}"
    value(client, home["account_id"], "2024-05-01", "1200000")
    changed = client.patch(url, json={
        "name": "Flat", "first_value": first("2022-06-01", "900000") | {"month_only": True},
        "costs": [{"amount": "15000"}], "street": "B 2",
    })  # fmt: skip
    assert changed.status_code == 200, changed.text
    now = changed.json()
    assert (now["name"], now["street"]) == ("Flat", "B 2")
    assert [(c["amount"], c["date"]) for c in now["costs"]] == [("15000", None)]
    assert [(v["date"], v["kind"], v["month_only"]) for v in now["values"]] == [
        ("2022-06-01", "purchase", True), ("2024-05-01", "appraisal", False)]  # fmt: skip

    late = {"name": "Other", "first_value": first("2024-06-01")}
    error(client.patch(url, json=late), 422, "before_purchase")
    assert client.get("/api/properties").json() == [now]  # the name neither

    # A start that is no purchase has no costs of buying.
    known = client.patch(url, json={"first_value": first("2022-06-01", "900000", "known_value")})
    assert known.json()["costs"] == []
    error(client.patch(url, json={"costs": [{"amount": "5"}]}), 422, "costs_without_purchase")


@pytest.mark.postgres
def test_a_purchase_given_later_keeps_the_known_value(client: TestClient) -> None:
    """Today's value rests on the known one: entering what it was bought for doesn't move it."""
    known = first("2020-01-01", "1200000", "known_value")
    home = add(client, first_value=known)
    url = f"/api/properties/{home['account_id']}"
    bought = {"first_value": first("2015-01-01", "900000"), "costs": [{"amount": "9000"}]}
    now = client.patch(url, json=bought).json()
    assert [(v["date"], v["kind"], v["amount"]) for v in now["values"]] == [
        ("2015-01-01", "purchase", "900000"), ("2020-01-01", "known_value", "1200000"),
    ]  # fmt: skip
    assert now["estimate"]["value"] == home["estimate"]["value"] == "1200000.00"
    assert figures(client, home["account_id"])["change"] == "291000.00"


@pytest.mark.parametrize("day", ["2020-01-01", "2021-01-01"])
def test_a_purchase_on_or_after_the_known_value_replaces_it(client: TestClient, day: str) -> None:
    """Nothing can be known of a property before it was bought, so the start was wrong."""
    home = add(client, first_value=first("2020-01-01", "1200000", "known_value"))
    url = f"/api/properties/{home['account_id']}"
    now = client.patch(url, json={"first_value": first(day, "900000")}).json()
    assert [(v["date"], v["kind"]) for v in now["values"]] == [(day, "purchase")]


@pytest.mark.postgres
def test_the_costs_of_buying_go_with_the_purchase(client: TestClient) -> None:
    """Also when it is changed or deleted as one of the values."""
    for name, change in (("One", "put"), ("Two", "delete")):
        home = add(client, name=name, costs=[{"amount": "50000"}])
        url = f"/api/properties/{home['account_id']}/values"
        value(client, home["account_id"], "2024-05-01", "1200000")
        bought = f"{url}/{home['values'][0]['id']}"
        done = (client.put(bought, json=first(kind="known_value")) if change == "put"
                else client.delete(bought))  # fmt: skip
        assert done.status_code == 200 and done.json()["costs"] == []


def test_a_start_saved_twice_at_once_is_told_apart(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = add(client)["account_id"]

    def taken(*_args: Any) -> None:
        raise IntegrityError("x", None, Exception())

    monkeypatch.setattr("tik.api.routes.properties.set_start", taken)
    error(client.patch(f"/api/properties/{home}", json={"first_value": first("2022-01-01")}),
          409, "property_changed")  # fmt: skip


def test_a_viewed_portfolio_shows_only_its_own(client: TestClient) -> None:
    add(client)
    other = client.post("/api/portfolios", json={"name": "Other"}).json()["id"]
    seen = client.get("/api/analytics/properties", headers={"X-Tik-Portfolio": str(other)})
    assert seen.json()["properties"] == [] and seen.json()["value"] == "0"


def test_a_home_bought_in_1990_has_a_real_return(client: TestClient) -> None:
    """The official calculator takes 100 from 20/03/1990 to 425.62 on 20/10/2026 (test_cpi.py), so
    100,000 that became 851,240 doubled after inflation."""
    end = "2026-10-20"
    old = add(client, name="Old", first_value=first("1990-03-20", "100000"))["account_id"]
    value(client, old, end, "851240")
    new = add(client, name="New", first_value=first("2020-01-01", "500000"))["account_id"]
    recorded = Path(__file__).parents[1] / "marketdata" / "cbs_cpi_120010.json"

    def store(since: str, until: str) -> None:
        with database(client).sessions() as session:
            for p in parse_page(recorded.read_text())[0]:
                if since <= p.period < until:
                    session.add(Cpi(period=p.period, value=p.value, base_period=p.base))
            session.commit()

    def codes(page: str, **params: str) -> list[tuple[str, dict[str, Any]]]:
        return [(n["code"], n["params"]) for n in get(client, page, **params)["problems"]]

    assert codes("summary", end=end) == codes("returns", end=end) == [("no_cpi", {})]
    # An index from 2000 on: the newer home has a real return, the older one and the total don't.
    store("2000-01", "9999")
    late = [("cpi_starts_later", {"since": "2000-02-16"})]
    summary = get(client, "summary", end=end)
    assert {x["account_id"]: x["real"] is None for x in summary["lines"]} == {old: True, new: False}
    assert summary["total"]["real"] is None and codes("summary", end=end) == late
    assert codes("returns", end=end) == late
    assert codes("returns", end=end, by="tag") == []  # the homes' own rows there have no period
    # The index ends before the period does.
    past = get(client, "returns", end="2026-11-16")
    assert ("cpi_ends_earlier", {"until": "2026-11-15"}) in [
        (n["code"], n["params"]) for n in past["problems"]
    ]

    store("1985-01", "2000-01")
    summary = get(client, "summary", end=end)
    [line] = [x for x in summary["lines"] if x["account_id"] == old]
    assert line["real"]["cumulative"] == pytest.approx(1, abs=1e-4)
    assert summary["total"]["real"]["rate"] is not None and summary["problems"] == []
    returns = get(client, "returns", end=end)
    assert returns["problems"] == []
    for row in returns["all_time"]:
        assert row["real_mwr"] is not None and row["real_twr"] is not None
        assert row["inflation"] is not None
    [whole] = [r for r in returns["all_time"] if r["account_id"] == old]
    assert whole["inflation"] == pytest.approx(3.2562, abs=1e-4)
    assert whole["real_twr"]["cumulative"] == pytest.approx(1, abs=1e-4)
