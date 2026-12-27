"""The property routes and the figures they lead to, worked out by hand. Invented places, values and
index figures."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from tik.api.main import create_app
from tik.cli import main
from tik.db.enums import FxSource
from tik.db.models import FxRate, HouseIndexPoint, PropertyValue
from tik.marketdata.house_index import NATIONAL
from tik.properties import nadlan_page

from ..analytics.helpers import flat_cpi
from ..synthetic.make_synthetic import BUILDING_DEALS, FLAT_KIND, tax_deals_xls
from ..test_properties import add_property
from .test_routes import database, error

TAX_DEALS = tax_deals_xls()


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def body(**changes: Any) -> dict[str, Any]:
    first = {"date": "2023-01-01", "amount": "1000000", "kind": "purchase"}
    return {"name": "Home", "country": "IL", "occupancy": "rented", "first_value": first} | changes


def add(client: TestClient, **changes: Any) -> dict[str, Any]:
    made = client.post("/api/properties", json=body(**changes))
    assert made.status_code == 201, made.text
    found: dict[str, Any] = made.json()
    return found


def index(client: TestClient, series: str, **figures: str) -> None:
    with database(client).sessions() as session:
        for day, value in figures.items():
            on = date.fromisoformat(day[1:].replace("_", "-"))
            session.add(HouseIndexPoint(series=series, value=D(value), date=on))
        session.commit()


def get(client: TestClient, page: str, **params: str) -> Any:
    found = client.get(f"/api/analytics/{page}", params=params)
    assert found.status_code == 200, found.text
    return found.json()


@pytest.mark.postgres
def test_a_property_is_added_valued_and_deleted(client: TestClient) -> None:
    home = add(client, city="Jerusalem", street="Example 1", area_sqm="82.5", has_mortgage=True)
    assert (home["currency"], home["city"], home["street"], home["area_sqm"]) == (
        "ILS", "Jerusalem", "Example 1", "82.5")  # fmt: skip
    assert home["index_series"].startswith("cbs:") and home["has_mortgage"] is True
    assert (
        home["estimate"]["value"] == "1000000.00" and home["estimate"]["basis"] == "awaiting_index"
    )
    url = f"/api/properties/{home['account_id']}"

    seen = {"date": "2024-05-20", "month_only": True, "amount": "1200000", "kind": "appraisal"}
    home = client.post(f"{url}/values", json=seen).json()
    assert [(v["date"], v["month_only"], v["amount"]) for v in home["values"]] == [
        ("2023-01-01", False, "1000000"), ("2024-05-01", True, "1200000")]  # fmt: skip
    value = f"{url}/values/{home['values'][1]['id']}"
    home = client.put(value, json=seen | {"month_only": False, "amount": "1300000.50"}).json()
    assert (home["values"][1]["date"], home["values"][1]["amount"]) == ("2024-05-20", "1300000.50")
    home = client.delete(value).json()
    assert len(home["values"]) == 1
    last = client.delete(f"{url}/values/{home['values'][0]['id']}")
    error(last, 409, "last_value")

    [listed] = client.get("/api/properties").json()
    # The worker settles the address's check whenever it gets to it.
    assert listed | {"location": None} == home | {"location": None}
    assert client.delete(url).status_code == 204
    assert client.get("/api/properties").json() == client.get("/api/accounts").json() == []
    error(client.delete(url), 404, "property_not_found")


def test_where_it_is_chooses_the_index(client: TestClient) -> None:
    assert add(client)["index_series"] is None  # no city
    assert add(client, city="Ariel")["index_series"] == NATIONAL
    assert add(client, city="Nowhere", index_series=NATIONAL)["index_series"] == NATIONAL
    assert add(client, city="Haifa", index_series=None)["index_series"] is None
    error(client.post("/api/properties", json=body(city="Nowhere")), 422, "unknown_city")
    error(client.post("/api/properties", json=body(index_series="cbs:1")), 422, "unknown_index")
    abroad = add(client, country="US", city="Abilene")
    assert (abroad["currency"], abroad["index_series"]) == ("USD", None)

    url = f"/api/properties/{add(client, city='Haifa')['account_id']}"
    moved = client.patch(url, json={"city": "Jerusalem", "area_sqm": "90"}).json()
    assert moved["index_series"] != NATIONAL and moved["area_sqm"] == "90"
    kept = client.patch(url, json={"occupancy": "lived_in", "street": "B 2"}).json()
    assert kept["index_series"] == moved["index_series"] and kept["occupancy"] == "lived_in"
    assert client.patch(url, json={"index_series": NATIONAL}).json()["index_series"] == NATIONAL
    error(client.patch(url, json={"city": "Nowhere"}), 422, "unknown_city")
    error(client.patch(url, json={"area_sqm": "0"}), 422, "bad_area")
    error(client.patch(url, json={"occupancy": None}), 422, "occupancy_required")
    assert client.get("/api/properties").json()[-1]["city"] == "Jerusalem"  # nothing half-changed

    listed = client.get("/api/properties/places").json()
    assert listed["national"] == NATIONAL and NATIONAL in listed["israeli"]
    assert {"series": "fhfa:10180", "name": "Abilene, TX"} in listed["areas"]
    [haifa] = [t for t in listed["towns"] if t["en"] == "Haifa"]
    assert haifa["he"] == "חיפה" and haifa["series"] in listed["israeli"]


def test_what_a_value_may_be(client: TestClient) -> None:
    def first(**changes: Any) -> Any:
        given = body()["first_value"] | changes
        return client.post("/api/properties", json=body(first_value=given))

    tomorrow = (date.today() + timedelta(days=2)).isoformat()
    error(first(date=tomorrow), 422, "future_date")
    error(first(date="1985-12-31"), 422, "too_early")  # another currency
    for amount in ("0", "-5", "1.234", "9" * 20):
        error(first(amount=amount), 422, "bad_amount")
    error(first(amount=5), 422, "invalid_request")
    url = f"/api/properties/{add(client)['account_id']}/values"

    def then(day: str, kind: str) -> Any:
        return client.post(url, json={"date": day, "amount": "1", "kind": kind})

    error(then("2022-12-31", "appraisal"), 422, "before_purchase")
    error(then("2024-01-01", "purchase"), 409, "purchase_exists")
    assert then("2024-01-01", "appraisal").status_code == 201
    error(then("2024-01-01", "appraisal"), 409, "value_exists")
    error(client.delete(f"{url}/999"), 404, "value_not_found")
    assert client.get("/api/accounts").json()[0]["display_name"] == "Home"


def test_a_property_is_its_portfolios_own(client: TestClient) -> None:
    home = add(client)["account_id"]
    other = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    headers = {"X-Tik-Portfolio": str(other)}
    assert client.get("/api/properties", headers=headers).json() == []
    for call in (
        client.patch(f"/api/properties/{home}", json={"street": "X"}, headers=headers),
        client.delete(f"/api/properties/{home}", headers=headers),
        client.post(f"/api/properties/{home}/values", json=body()["first_value"], headers=headers),
        client.post(f"/api/properties/{home}/address", headers=headers),
        client.put(
            f"/api/properties/{home}/address",
            json={"matched": "X", "correct": True},
            headers=headers,
        ),
    ):
        error(call, 404, "property_not_found")


def test_its_index_carries_the_figures(client: TestClient) -> None:
    home = add(client, city="Haifa")
    index(client, home["index_series"], _2022_12_31="100", _2023_12_31="110", _2024_12_31="121")
    summary = get(client, "summary", end="2024-12-31")
    assert (summary["total"]["value"], summary["total"]["since"]) == ("1210000.00", "2023-01-01")
    # Two years and a day (2024 is a leap year): 1.21 ^ (365 / 730) - 1.
    assert summary["total"]["nominal"]["rate"] == pytest.approx(0.1, abs=1e-6)
    year = summary["total"]["this_year"]
    assert [D(year[k]) for k in ("opening", "deposits", "gain")] == [1100000, 0, 110000]
    [p] = summary["properties"]
    assert (p["basis"], p["index_day"], p["low"], p["high"]) == (
        "district_index", "2024-12-31", "1137400.00", "1282600.00")  # fmt: skip

    years = get(client, "returns", end="2024-12-31")["rows"]
    assert [(r["start"][:4], round(r["mwr"]["rate"], 6)) for r in years] == [
        ("2023", 0.1), ("2024", 0.1)]  # fmt: skip
    series = get(client, "value-series", start="2023-01-01", end="2024-12-31")
    assert series["points"][-1]["value"] == "1210000.00" and len(series["properties"]) == 1

    split = get(client, "allocation", day="2024-12-31")
    assert [(c["key"], c["value"]) for c in split["by_class"]] == [("real_estate", "1210000.00")]
    [h] = split["holdings"]
    assert h["is_property"]
    assert len(split["properties"]) == 1
    assert get(client, "costs", end="2024-12-31")["properties"] == summary["properties"]
    [tag] = get(client, "returns", by="tag", end="2024-12-31")["tags"]
    assert (tag["kind"], tag["value"], tag["period"]) == ("property", "1210000.00", None)


def test_a_home_lived_in_counts_in_the_value_and_in_no_return(client: TestClient) -> None:
    rented = add(client, city="Haifa")
    index(client, rented["index_series"], _2022_12_31="100", _2023_12_31="110", _2024_12_31="121")
    before = get(client, "summary", end="2024-12-31")["total"]
    years = get(client, "returns", end="2024-12-31")
    first = {"date": "2020-01-01", "amount": "3000000", "kind": "known_value"}
    home = add(client, name="Own", occupancy="lived_in", first_value=first)["account_id"]

    summary = get(client, "summary", end="2024-12-31")
    total = summary["total"]
    assert D(total["value"]) == D(before["value"]) + 3000000
    assert total["since"] == before["since"] == "2023-01-01"  # the return's first day, beside it
    assert get(client, "summary", end="2024-12-31", group="investments")["total"] is None
    assert total["nominal"] == before["nominal"]
    [own] = [line for line in summary["lines"] if line["account_id"] == home]
    assert own["value"] == "3000000.00" and own["nominal"]["rate"] is None
    assert own["since"] == "2020-01-01"
    assert D(own["this_year"]["change"]) == 0
    [said] = [p for p in summary["properties"] if p["account_id"] == home]
    assert said["lived_in"] and not said["has_purchase"]

    after = get(client, "returns", end="2024-12-31")
    for rows in ("rows", "all_time"):  # with two properties there is a total, of the rented one
        assert [r for r in after[rows] if r["account_id"] is not None] == years[rows]
        totals = [r for r in after[rows] if r["account_id"] is None]
        assert [(r["mwr"], r["twr"]) for r in totals] == [(r["mwr"], r["twr"]) for r in years[rows]]
    assert home not in after["left_out"] and after["problems"] == years["problems"]
    alone = get(client, "returns", end="2024-12-31", account_id=str(home))
    assert alone["rows"] == alone["all_time"] == [] and len(alone["properties"]) == 1
    assert get(client, "summary", end="2021-12-31")["total"]["nominal"]["rate"] is None


def test_a_property_abroad_is_converted_with_the_stored_rates(client: TestClient) -> None:
    with database(client).sessions() as session:
        for day, rate in ((date(2023, 1, 1), "3.5"), (date(2024, 12, 31), "4")):
            session.add(FxRate(date=day, currency="USD", rate_to_ils=D(rate), source=FxSource.BOI))
        session.commit()
    first = {"date": "2023-01-01", "amount": "200000", "kind": "purchase"}
    add(client, country="US", first_value=first, index_series="fhfa:10180")
    index(client, "fhfa:10180", _2022_12_31="200", _2024_12_31="230")
    summary = get(client, "summary", end="2024-12-31")
    assert summary["total"]["value"] == "920000.00"  # 200,000 x 1.15 x 4
    assert summary["properties"][0]["value"] == "230000.00"
    assert summary["properties"][0]["basis"] == "area_index"
    dollars = get(client, "summary", end="2024-12-31", currency="USD")
    assert dollars["total"]["value"] == "230000.00"


def test_a_property_abroad_without_the_old_rates(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bought before its currency's first stored rate: it counts from the first day that has one,
    at what it was worth then."""
    with database(client).sessions() as session:
        session.add(FxRate(date=date(2024, 1, 2), currency="USD", rate_to_ils=D(4),
                           source=FxSource.BOI))  # fmt: skip
        session.commit()
    first = {"date": "2023-01-01", "amount": "200000", "kind": "purchase"}
    add(client, country="US", first_value=first)
    assert get(client, "summary", end="2024-01-05")["total"]["value"] == "800000.00"
    years = get(client, "returns", end="2024-01-05")
    assert years["left_out"] == [] and get(client, "returns", by="tag", end="2024-01-05")["tags"]
    [year] = get(client, "costs", end="2024-01-05")["totals"]
    assert D(year["average_value"]) == 800000 and year["share"] == 0
    main(["report", "--portfolio", "Dana", "--costs", "--end", "05/01/2024"])
    costs = capsys.readouterr().out.split("Costs in ILS")[1]
    assert "2024" in costs and "2023" not in costs  # the same years as the API's
    early = get(client, "summary", end="2023-06-30")
    assert early["total"] is None and early["problems"]  # said, not counted as nothing


def test_one_property_without_a_rate_leaves_the_others_in_the_tag_table(client: TestClient) -> None:
    add(client)
    add(client, country="US")  # no dollar rate is stored
    found = get(client, "returns", by="tag", end="2024-01-05")
    assert [(r["kind"], r["value"]) for r in found["tags"]] == [("property", "1000000.00")]
    assert len(found["problems"]) == 1


def test_costs_leave_out_a_property_without_any_rate(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    with database(client).sessions() as session:
        flat_cpi(session)
        session.commit()
    add(client)
    abroad = add(client, name="Abroad", country="US")["account_id"]  # no dollar rate is stored
    # The pages say this one only lacks a rate by the note's code and account.
    for figures in (get(client, "summary", end="2024-12-31"),
                    get(client, "allocation", day="2024-12-31")):  # fmt: skip
        assert figures["left_out"] == [abroad]
        assert [(p["code"], p["params"]["account"]) for p in figures["problems"]] == [
            ("no_rate_at_all", "Abroad")
        ]
    found = get(client, "costs", end="2024-12-31")
    assert found["left_out"] == [abroad] and "Abroad" in found["problems"][0]["text"]
    # The rest is still valued; a share is of everything, so there is none while one is left out.
    for year in found["totals"]:
        assert D(year["average_value"]) == 1000000 and year["share"] is None
        assert year["accounts_left_out"] == [abroad]
    assert main(["report", "--portfolio", "Dana", "--costs", "--end", "31/12/2024"]) == 1
    assert "skipped Abroad" in capsys.readouterr().out


def test_recorded_rows_are_deleted_only_when_agreed_to(client: TestClient) -> None:
    with database(client).sessions() as session:
        home = add_property(session, 1).id
        session.commit()
    [found] = client.get("/api/properties").json()
    assert found["estimate"]["value"] == "1550000.25"  # with its renovation
    assert found["rows"] == 2
    for agreed in ("", "?rows=1", "?rows=3"):
        error(client.delete(f"/api/properties/{home}{agreed}"), 409, "has_rows")
    assert client.get("/api/properties").json() == [found]
    assert client.delete(f"/api/properties/{home}?rows=2").status_code == 204
    assert client.get("/api/properties").json() == client.get("/api/accounts").json() == []


def test_a_property_with_no_value_is_left_out_by_name(client: TestClient) -> None:
    home = add(client)["account_id"]
    with database(client).sessions() as session:
        session.execute(delete(PropertyValue))
        session.commit()
    assert client.get("/api/properties").json()[0]["estimate"] is None
    summary = get(client, "summary", end="2024-12-31")
    assert summary["left_out"] == [home] and "Home" in summary["problems"][0]["text"]


def test_two_changes_at_once_are_refused_not_failed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other request's value came in after this one looked."""
    url = f"/api/properties/{add(client)['account_id']}"
    monkeypatch.setattr("tik.properties._fits", lambda _: None)
    again = client.post(f"{url}/values", json=body()["first_value"])
    error(again, 409, "property_changed")
    assert len(client.get("/api/properties").json()[0]["values"]) == 1
    client.patch(url, json={"area_sqm": "70"})
    sales = {"sales": SALES, "amount": "1540000"}
    assert client.post(f"{url}/sales", json=sales).status_code == 200
    error(client.post(f"{url}/sales", json=sales), 409, "property_changed")


def test_the_cli_lists_adds_and_values_one(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(*argv: str) -> tuple[int, str]:
        code = main(["property", *argv, "--portfolio", "Dana"])
        return code, capsys.readouterr().out

    where = ("--country", "IL", "--use", "lived_in")
    bought = ("--date", "05/03/2023", "--amount", "1000000")
    code, out = run("add", "Home", *bought, "--month-only", "--city", "Ariel", *where)
    assert code == 0 and "Ariel, IL, lived in, index cbs:40010" in out
    assert "03/2023  1,000,000.00 ILS  the purchase price" in out
    home = out[1 : out.index("]")]
    code, out = run("value", home, "--date", "01/01/2024", "--amount", "1100000")
    assert code == 0 and "01/01/2024  1,100,000.00 ILS  an appraisal" in out
    assert (
        "held flat until its index is fetched, last checked against an appraisal of 01/01/2024"
        in out
    )
    assert run()[1] == out == run("list")[1]
    for argv, said in (
        (("add", "B", *bought), "say where it is"),
        (("add", "B", *bought, *where, "--city", "Nowhere"), "doesn't know the town"),
        (("add", "B", *bought, *where, "--index", "cbs:1"), "no house-price index"),
        (("add",), "give a name"),
        (("value", "99", *bought), "no property 99"),
        (("value", str(2**70), *bought), "no property"),
        (("add", "B", *bought, *where, "--city", "x" * 201, "--index", "none"), "city"),
        (("add", " ", *bought, *where), "can't be empty"),
        (("value", home, "--date", "x", "--amount", "1"), "x"),
        (("value", home, "--date", "", "--amount", "1"), "give a date"),
        (("value", home, "--date", "01/01/2022", "--amount", "1"), "before the purchase"),
    ):
        code, out = run(*argv)
        assert code == 1 and said in out, argv
    assert main(["property", "--portfolio", "Nobody"]) == 1
    capsys.readouterr()
    assert main(["report", "--portfolio", "Dana", "--group", "real_estate"]) == 0
    out = capsys.readouterr().out
    assert "Real estate total" in out and "lived in: counted in the value" in out
    assert main(["report", "--portfolio", "Dana", "--by", "year"]) == 0
    assert "note: Home is lived in" in capsys.readouterr().out
    assert main(["report", "--portfolio", "Dana", "--allocation"]) == 0
    assert "Home" in capsys.readouterr().out


def sale(day: str, area: int, price: int, **more: Any) -> dict[str, Any]:
    return {"date": day, "area_sqm": str(area), "price": str(price)} | more


SALES = [  # 20,000, 22,000 and 24,000 per m2
    sale("2024-02-01", 100, 2_000_000), sale("2024-03-01", 50, 1_100_000, rooms="2.5", floor=3),
    sale("2024-04-01", 80, 960_000, share="0.5", note="half"),
]  # fmt: skip


TYPED = {
    "parts": [],
    "sale_value": None,
    "land_parcel": None,
}  # what only a sale read from a file has


@pytest.mark.postgres
def test_an_estimate_from_sales_is_shown_then_saved(client: TestClient) -> None:
    home = add(client, area_sqm="70")
    url = f"/api/properties/{home['account_id']}"
    shown = client.post(f"{url}/sales/preview", json={"sales": SALES}).json()
    assert (shown["low"], shown["amount"], shown["high"]) == (
        "1463000.00", "1540000.00", "1617000.00")  # fmt: skip
    assert (shown["basis"], shown["enough"]) == ("flat", 3)
    assert [s["per_sqm"] for s in shown["sales"]] == ["20000.00", "22000.00", "24000.00"]
    assert shown["sales"][2]["whole"] == "1920000.00"
    [part] = shown["checks"]
    assert (part["code"], part["sale"], part["asks"]) == ("part", 2, False)
    assert len(client.get("/api/properties").json()[0]["values"]) == 1  # nothing saved yet

    saved = client.post(f"{url}/sales", json={"sales": SALES, "amount": shown["amount"]})
    assert saved.status_code == 200, saved.text
    value = saved.json()["values"][-1]
    assert (value["kind"], value["amount"]) == ("comparable_sales", "1540000")
    assert value["date"] == shown["day"]
    assert value["sales"][1] == SALES[1] | {"share": "1", "note": None} | TYPED
    assert value["sales"][2] == SALES[2] | {"rooms": None, "floor": None} | TYPED
    estimate = saved.json()["estimate"]
    assert (estimate["low"], estimate["value"], estimate["high"], estimate["checked_kind"]) == (
        "1463000.00", "1540000.00", "1617000.00", "comparable_sales")  # fmt: skip

    # Another one of that day, then a correction of the first, which keeps its day.
    again = {"sales": SALES, "amount": shown["amount"]}
    error(client.post(f"{url}/sales", json=again), 409, "value_exists")
    corrected = {"sales": [*SALES[:2], SALES[0] | {"date": "2024-05-01"}], "value_id": value["id"]}
    amount = client.post(f"{url}/sales/preview", json=corrected).json()["amount"]
    home = client.post(f"{url}/sales", json=corrected | {"amount": amount}).json()
    assert [v["amount"] for v in home["values"]] == ["1000000", "1400000"]
    # An amount typed over it is no estimate from sales any more.
    typed = {"date": value["date"], "amount": "1500000", "kind": "comparable_sales"}
    home = client.put(f"{url}/values/{value['id']}", json=typed).json()
    assert [home["values"][1][k] for k in ("sales", "low", "high")] == [None] * 3
    assert home["estimate"]["low"] == "1425000.00"


def test_an_estimate_is_saved_only_as_it_was_shown_and_answered(client: TestClient) -> None:
    home = add(client, area_sqm="70")
    url = f"/api/properties/{home['account_id']}/sales"
    asked = [*SALES, SALES[0]]
    shown = client.post(f"{url}/preview", json={"sales": asked}).json()
    keys = [c["key"] for c in shown["checks"] if c["asks"]]
    assert keys == ["same_sale:3"] and shown["checks"][-1]["other"] == 0
    given = {"sales": asked, "amount": shown["amount"]}
    error(client.post(url, json=given), 409, "sales_unanswered")
    error(client.post(url, json=given | {"agreed": ["same_sale:2"]}), 409, "sales_unanswered")
    other = given | {"agreed": keys, "amount": "1"}
    error(client.post(url, json=other), 409, "estimate_changed")
    assert client.post(url, json=given | {"agreed": keys}).status_code == 200

    few = client.post(f"{url}/preview", json={"sales": SALES[:2]}).json()
    assert (few["amount"], few["low"], few["high"]) == (None, None, None)
    error(client.post(url, json={"sales": SALES[:2], "amount": "1"}), 422, "too_few_sales")
    first = {"sales": SALES, "amount": "1", "value_id": home["values"][0]["id"]}
    error(client.post(url, json=first), 422, "not_from_sales")
    error(client.post(url, json=first | {"value_id": 999}), 404, "value_not_found")


def test_what_cant_be_a_sale_is_refused(client: TestClient) -> None:
    home = add(client)
    url = f"/api/properties/{home['account_id']}"

    def refused(code: str, **changes: Any) -> None:
        sales = {"sales": [SALES[0] | changes]}
        error(client.post(f"{url}/sales/preview", json=sales), 422, code)

    refused("no_area")
    client.patch(url, json={"area_sqm": "70"})
    refused("bad_area", area_sqm="0")
    refused("bad_amount", price="0")
    refused("bad_amount", price="1000.001")
    refused("bad_share", share="0")
    refused("bad_share", share="1.5")
    refused("too_early", date="1985-12-31")
    refused("bad_amount", price="1000000000000", share="0.5")
    refused("bad_amount", price="1000000000000", area_sqm="0.01")
    refused("invalid_request", rooms="-1")
    refused("bad_amount", sale_value="-1")
    half = {"price": "1000000", "share": "0.5"}
    refused("bad_parts", parts=[half])
    refused("bad_parts", parts=[half | {"price": "900000"}, half])
    refused("bad_parts", parts=[half, half], share="0.9")
    refused("bad_share", parts=[half, half | {"share": "0"}])
    refused("bad_amount", parts=[half | {"price": "3000000"}, half | {"price": "-1000000"}])


def test_the_index_brings_the_sales_to_today(client: TestClient) -> None:
    home = add(client, area_sqm="70", index_series=NATIONAL)
    index(client, NATIONAL, _2024_01_31="200", _2024_06_30="220")
    url = f"/api/properties/{home['account_id']}/sales/preview"
    shown = client.post(url, json={"sales": SALES}).json()
    assert (shown["amount"], shown["basis"], shown["index_day"]) == (
        "1694000.00", "national_index", "2024-06-30")  # fmt: skip


@pytest.mark.parametrize("view", ["address", "street", "neighborhood"])
def test_only_the_kind_and_number_of_a_nadlan_link_are_kept(client: TestClient, view: str) -> None:
    given = f"https://www.nadlan.gov.il/?view={view}&id=123456&page=rent&x=1#top"
    kept = f"https://www.nadlan.gov.il/?view={view}&id=123456&page=deals"
    home = add(client, nadlan_link=given)
    assert home["nadlan_url"] == kept
    url = f"/api/properties/{home['account_id']}"
    assert client.patch(url, json={"nadlan_link": None}).json()["nadlan_url"] is None
    assert client.patch(url, json={"nadlan_link": kept}).json()["nadlan_url"] == kept
    assert client.patch(url, json={"name": "Flat"}).json()["nadlan_url"] == kept
    assert nadlan_page("IL", given) == f"{view}:123456"
    digits = min(20, 32 - len(f"{view}:"))  # what the column holds, on Postgres
    longest = kept.replace("123456", "9" * digits)
    assert client.patch(url, json={"nadlan_link": longest}).json()["nadlan_url"] == longest
    for bad in (
        longest.replace("999", "9999", 1),
        "https://nadlan.gov.il.example.com/?view=address&id=1",
        "https://www.nadlan.gov.il@example.com/?view=address&id=1",
        "https://example.com/?view=address&id=1",
        "javascript://www.nadlan.gov.il/?view=address&id=1",
        "https://www.nadlan.gov.il/?view=city&id=1",
        "https://www.nadlan.gov.il/?view=neighbourhood&id=1",
        "https://www.nadlan.gov.il/?view=Street&id=1",
        "https://www.nadlan.gov.il/?view=address&view=street&id=1",
        "https://www.nadlan.gov.il/?id=1",
        "https://www.nadlan.gov.il/?view=address&id=1&id=2",
        "https://www.nadlan.gov.il/?view=address&id=1a",
        "https://www.nadlan.gov.il/?view=address&id=\u0661",
        "https://www.nadlan.gov.il/?view=address",
        "https://[www.nadlan.gov.il/?view=address&id=1",
        "somewhere",
    ):
        error(client.patch(url, json={"nadlan_link": bad}), 422, "bad_link")
    abroad = add(client, country="US")
    us = client.patch(f"/api/properties/{abroad['account_id']}", json={"nadlan_link": given})
    error(us, 422, "bad_link")


def sales_file(client: TestClient, home: dict[str, Any], data: bytes = TAX_DEALS) -> Any:
    url = f"/api/properties/{home['account_id']}/sales/file"
    return client.post(url, files={"file": ("deals.xls", data)})


@pytest.mark.postgres
def test_the_tax_authoritys_file_fills_the_form(client: TestClient) -> None:
    home = add(client, area_sqm="70", city="Haifa", street="Other 1", index_series=None)
    read = sales_file(client, home).json()
    assert [(s["price"], s["share"]) for s in read["sales"]] == [
        ("1400000", "1"), ("1540000", "1"), ("1680000", "1"), ("365000", "0.250"),
        ("1000000", "1"), ("1650000", "1")]  # fmt: skip
    assert (read["rows"], read["counted"], read["joined"], read["left_out"]) == (10, True, 3, 0)
    assert (read["cities"], read["street"], read["apart"]) == (["חיפה"], "הדוגמה", [])
    assert read["kinds"][0] == {"kind": FLAT_KIND, "sales": 5}
    [of] = read["properties"]
    assert (of["account_id"], of["same_city"], of["other_street"]) == (
        home["account_id"], True, True)  # fmt: skip

    # 20,000, 22,000, 24,000, 20,000 (a quarter, as a whole), 12,500 and 22,000 per m2.
    url = f"/api/properties/{home['account_id']}/sales"
    shown = client.post(f"{url}/preview", json={"sales": read["sales"]}).json()
    assert (shown["low"], shown["amount"], shown["high"]) == (
        "1396500.00", "1470000.00", "1543500.00")  # fmt: skip
    assert shown["sales"][3]["whole"] == "1460000.00"
    assert [(c["key"], c["asks"]) for c in shown["checks"]] == [
        ("part:3", False), ("far_below:4", True), ("uneven:4", True), ("value:5", False),
    ]  # fmt: skip
    assert (shown["checks"][2]["low"], shown["checks"][2]["high"]) == ("400000.00", "1600000.00")
    given = {"sales": read["sales"], "amount": shown["amount"], "agreed": ["far_below:4"]}
    error(client.post(url, json=given), 409, "sales_unanswered")
    given["agreed"].append("uneven:4")
    saved = client.post(url, json=given).json()["values"][-1]
    assert saved["sales"][4]["parts"][1] == {"price": "200000", "share": "0.500"}
    assert saved["sales"][5]["sale_value"] == "1720000"


@pytest.mark.postgres
def test_the_block_and_parcel_tell_the_propertys_own_sale(client: TestClient) -> None:
    home = add(client, area_sqm="64", land_parcel="990001-0012-005", index_series=None)
    assert home["land_parcel"] == "990001-12-5"
    read = sales_file(client, home, tax_deals_xls(BUILDING_DEALS)).json()
    assert [s["land_parcel"] for s in read["sales"]] == [
        "990001-30-2", "990001-12-9", "990001-12-5", "990002-4"]  # fmt: skip
    url = f"/api/properties/{home['account_id']}"
    shown = client.post(f"{url}/sales/preview", json={"sales": read["sales"]}).json()
    assert [(c["key"], c["asks"]) for c in shown["checks"]] == [("own_home:2", True)]
    given = {"sales": read["sales"], "amount": shown["amount"]}
    error(client.post(f"{url}/sales", json=given), 409, "sales_unanswered")
    saved = client.post(f"{url}/sales", json=given | {"agreed": ["own_home:2"]}).json()
    assert [s["land_parcel"] for s in saved["values"][-1]["sales"]] == [
        s["land_parcel"] for s in read["sales"]]  # fmt: skip
    # Without the property's own, nothing is asked, and the estimate is the same.
    assert client.patch(url, json={"name": "Renamed"}).json()["land_parcel"] == "990001-12-5"
    assert client.patch(url, json={"land_parcel": None}).json()["land_parcel"] is None
    plain = client.post(f"{url}/sales/preview", json={"sales": read["sales"]}).json()
    assert plain == shown | {"checks": []}
    odd = [read["sales"][0] | {"land_parcel": "990001-0030-002"}]
    assert client.post(f"{url}/sales/preview", json={"sales": odd}).status_code == 422
    for bad in ("990001", "990001-0", "990001-12-5-1", "a-b", ""):
        error(client.patch(url, json={"land_parcel": bad}), 422, "bad_parcel")
    abroad = add(client, country="US")["account_id"]
    error(client.patch(f"/api/properties/{abroad}", json={"land_parcel": "1-2"}), 422, "bad_parcel")


def test_the_file_is_checked_against_the_property(client: TestClient) -> None:
    def of(**details: Any) -> tuple[bool | None, bool]:
        [found] = sales_file(client, add(client, index_series=None, **details)).json()["properties"]
        return found["same_city"], found["other_street"]

    assert of(city="חיפה", street="הדוגמה 12") == (True, False)
    assert of(city="Acre", street="הדוגמה 12") == (False, False)
    assert of() == (None, False)
    wrong = sales_file(client, add(client), b"x").json()
    assert (wrong["code"], wrong["details"]) == ("sales_invalid", {"reason": "header"})
    error(sales_file(client, add(client, country="US")), 422, "not_in_israel")


def test_the_file_given_on_data_suggests_a_property_or_asks(client: TestClient) -> None:
    def upload(data: bytes = TAX_DEALS) -> Any:
        [found] = client.post("/api/imports", files=[("files", ("deals.xls", data))]).json()
        assert (found["kind"], found["staged"]) == ("sales", None)
        return found

    assert upload()["error"]["code"] == "sales_no_property"
    add(client, country="US", city="Haifa")
    assert upload()["error"]["code"] == "sales_no_property"
    far = add(client, city="Acre", index_series=None)["account_id"]
    unsaid = add(client)["account_id"]
    sales = upload()["sales"]
    assert sales["suggested"] is None  # never a pick, also with a single property
    assert [p["account_id"] for p in sales["properties"]] == [far, unsaid]
    near = add(client, city="Haifa", index_series=None)["account_id"]
    assert upload()["sales"]["suggested"] == near
    add(client, city="חיפה", index_series=None)
    assert upload()["sales"]["suggested"] is None
    bad = upload(TAX_DEALS.replace("חלק נמכר".encode(), b"x"))["error"]
    assert bad["code"] == "sales_invalid"
    assert bad["details"] == {"reason": "unknown_column", "column": "x"}
    assert client.get("/api/imports").json() == []
