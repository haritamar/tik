"""What was paid for a property before the day it was bought (#458): the row keeps its day, and
every figure counts it on the purchase day. Every value is invented."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik.api.main import create_app
from tik.cli import main
from tik.db.enums import FxSource
from tik.db.models import FxRate

from .api.test_imports import commit, staged, upload
from .api.test_properties import add, get
from .api.test_routes import database, error
from .test_property_rows import BOUGHT, get_rows, rows_file, save, value

pytestmark = pytest.mark.stored_figures
COVERS = "01/01/2021,31/12/2024"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def figures(client: TestClient, home: int) -> Any:
    """Its figures, without whose they are."""
    [found] = [p for p in get(client, "properties")["properties"] if p["account_id"] == home]
    return {k: v for k, v in found.items() if k not in ("account_id", "name", "costs_in_rows")}


def equity(client: TestClient, day: str) -> dict[int, D]:
    found = get(client, "allocation", day=day)["properties"]
    return {p["account_id"]: D(p["equity"]) for p in found}


def days(client: TestClient, home: int) -> list[tuple[str, str, str | None]]:
    rows = get_rows(client, account_id=str(home), order="asc")
    return [(r["value_date"], r["amount_ccy"], r["counts_on"]) for r in rows]


def notes(
    client: TestClient, *rows: str, covers: str = COVERS
) -> tuple[dict[str, Any], dict[str, Any], int]:
    imp = staged(upload(client, **{"h.csv": rows_file(*rows, covers=covers)})["h.csv"])
    said = imp["preview"]
    return (
        {n["code"]: n["params"] for n in said["conflicts"]},
        {n["code"]: n["params"] for n in said["warnings"]},
        imp["id"],
    )


@pytest.mark.postgres
def test_a_cost_from_before_counts_on_the_purchase_day(client: TestClient) -> None:
    """From a file and from the form, as one paid on the purchase day: 2023 has 1,000,000 of price
    and 8,000 of costs put in, all with the whole year's weight, and the value ends at 1,050,000:
    1,050,000 / 1,008,000 - 1."""
    on_day = add(client, name="On", first_value=BOUGHT, costs=[{"amount": "8000"}])["account_id"]
    form = add(client, name="Form", first_value=BOUGHT,
               costs=[{"amount": "5000", "date": "2022-12-20"},
                      {"amount": "3000", "date": "2023-01-01"}])["account_id"]  # fmt: skip
    filed = add(client, name="Filed", first_value=BOUGHT)["account_id"]
    for home in (on_day, form, filed):
        value(client, home, "2023-12-31", "1050000")
    save(client, "20/12/2022,purchase_costs,owner,ILS,5000,,",
         "01/01/2023,purchase_costs,owner,ILS,3000,,", home="Filed", covers=COVERS)  # fmt: skip

    expected = figures(client, on_day)
    assert (expected["purchase_costs"], expected["periods"][0]["put_in"]) == ("8000", "1008000.00")
    assert expected["periods"][0]["capital"] == pytest.approx(42000 / 1008000)
    assert expected["periods"][0]["start"] == "2023-01-01"  # its history still starts there
    assert figures(client, form) == figures(client, filed) == expected
    rates = {
        r["account_id"]: r["mwr"] for r in get(client, "returns", end="2023-12-31")["all_time"]
    }
    assert rates[form] == rates[filed] == rates[on_day] is not None
    # The day it was paid stays, with the day it counts on.
    for home in (form, filed):
        assert days(client, home) == [
            ("2022-12-20", "5000", "2023-01-01"), ("2023-01-01", "3000", None)]  # fmt: skip
    assert main(["rebuild", "--yes"]) == 0
    assert figures(client, form) == figures(client, filed) == expected


def test_a_payment_from_before_is_the_owners_from_the_purchase_day(client: TestClient) -> None:
    """100,000 before the signing and 300,000 on it: 600,000 are then owed to the seller."""
    early = [{"date": "2022-12-01", "amount": "100000"}, {"date": "2023-01-01", "amount": "300000"}]
    typed = add(client, name="Form", first_value=BOUGHT, payments=early)
    whole = add(client, name="On", first_value=BOUGHT,
                payments=[{"date": "2023-01-01", "amount": "400000"}])["account_id"]  # fmt: skip
    filed = add(client, name="Filed", first_value=BOUGHT)["account_id"]
    save(client, "01/12/2022,purchase_payment,owner,ILS,100000,,",
         "01/01/2023,purchase_payment,owner,ILS,300000,,", home="Filed", covers=COVERS)  # fmt: skip
    form = typed["account_id"]
    assert [p["date"] for p in typed["payments"]] == ["2022-12-01", "2023-01-01"]
    assert D(typed["to_pay"]) == 600000
    assert equity(client, "2023-01-01") == {form: 400000, whole: 400000, filed: 400000}
    assert equity(client, "2022-12-31") == {}  # not known before the purchase
    assert figures(client, form) == figures(client, filed) == figures(client, whole)


def test_early_payments_count_against_the_price(client: TestClient) -> None:
    add(client, first_value=BOUGHT)
    refused, _, imp = notes(client, "01/12/2022,purchase_payment,owner,ILS,100000,,",
                            "01/02/2023,purchase_payment,owner,ILS,900001,,")  # fmt: skip
    assert "property_payments_above_price" in refused
    assert commit(client, imp).status_code == 409


def test_a_file_says_which_rows_count_on_the_purchase_day(client: TestClient) -> None:
    """And those of more than a year before, whose year may be wrong; it can still be saved."""
    add(client, first_value=BOUGHT)
    refused, said, imp = notes(client, "01/01/2022,purchase_costs,owner,ILS,1,,",
                               "31/12/2021,purchase_costs,owner,ILS,2,,",
                               "01/01/2023,purchase_costs,owner,ILS,3,,")  # fmt: skip
    assert refused == {}
    assert said["property_paid_early"] == {"start": "2023-01-01", "rows": "7, 8"}
    assert said["property_paid_long_before"] == {"start": "2023-01-01", "rows": "8"}
    assert commit(client, imp).status_code == 200


def test_a_day_too_far_back_is_refused_as_in_the_form(client: TestClient) -> None:
    add(client, first_value=BOUGHT)
    refused, said, _ = notes(client, "31/12/1985,purchase_costs,owner,ILS,1,,",
                             "01/01/1975,purchase_payment,owner,ILS,1,,",
                             covers="01/01/1970,31/12/2024")  # fmt: skip
    assert refused["property_paid_too_early"] == {"earliest": "1986-01-01", "rows": "7, 8"}
    assert "property_paid_early" not in said


def test_the_mortgages_payment_from_before_is_the_loans_from_the_purchase_day(
    client: TestClient,
) -> None:
    """In another currency too: the figures are those of the same payments on the purchase day."""

    def bought(name: str, day: str) -> int:
        payments = [{"date": day, "amount": "300000"},
                    {"date": day, "amount": "700000", "paid_by": "mortgage"}]  # fmt: skip
        made = add(client, name=name, country="US", first_value=BOUGHT, payments=payments)
        return int(made["account_id"])

    early, on_day = bought("Early", "2022-11-01"), bought("On", "2023-01-01")
    for home in (early, on_day):
        value(client, home, "2023-12-31", "1100000")
    with database(client).sessions() as session:
        for day, rate in (
            (date(2022, 11, 1), "3"),
            (date(2023, 1, 1), "4"),
            (date(2023, 12, 31), "5"),
        ):
            session.add(FxRate(date=day, currency="USD", rate_to_ils=D(rate), source=FxSource.BOI))
        session.commit()
    assert figures(client, early) == figures(client, on_day)
    returns = {
        r["account_id"]: r["mwr"] for r in get(client, "returns", end="2023-12-31")["all_time"]
    }
    assert returns[early] == returns[on_day]
    assert returns[early]


def test_other_rows_from_before_are_still_refused(client: TestClient) -> None:
    add(client, first_value=BOUGHT)
    refused, _, _ = notes(client, "20/12/2022,purchase_costs,owner,ILS,1,,",
                          "20/12/2022,repair,owner,ILS,2,,",
                          "20/12/2022,improvement,owner,ILS,3,,")  # fmt: skip
    assert refused == {"property_rows_early": {"start": "2023-01-01", "rows": "8, 9"}}


def test_without_a_purchase_no_cost_is_from_before(client: TestClient) -> None:
    add(client, first_value={**BOUGHT, "kind": "known_value"})
    refused, said, _ = notes(client, "20/12/2022,purchase_costs,owner,ILS,1,,")
    assert refused == {"property_rows_early": {"start": "2023-01-01", "rows": "7"}}
    assert "property_paid_early" not in said


def test_the_purchase_day_moves_past_what_was_paid_for_it(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    url = f"/api/properties/{home}"
    save(client, "01/02/2023,purchase_costs,owner,ILS,500,,")
    later = {**BOUGHT, "date": "2023-03-01"}
    assert client.patch(url, json={"first_value": later}).status_code == 200
    assert days(client, home) == [("2023-02-01", "500", "2023-03-01")]
    assert figures(client, home)["purchase_costs"] == "500"
    # A value known on a day has no costs of buying: they can't then be from before it.
    known = client.patch(url, json={"first_value": {**later, "kind": "known_value"}})
    error(known, 409, "rows_before")


def test_it_counts_in_shekels_at_the_purchase_days_rate(client: TestClient) -> None:
    home = add(client, country="US", first_value=BOUGHT,
               costs=[{"amount": "100", "date": "2022-12-01"}])["account_id"]  # fmt: skip
    with database(client).sessions() as session:
        for day, rate in ((date(2022, 12, 1), "3"), (date(2023, 1, 1), "4")):
            session.add(FxRate(date=day, currency="USD", rate_to_ils=D(rate), source=FxSource.BOI))
        session.commit()
    page = client.get("/api/transactions", params={"account_id": home}).json()
    [row] = page["items"]
    assert (row["value_date"], row["counts_on"]) == ("2022-12-01", "2023-01-01")
    assert D(row["amount_in_ils"]) == D(row["flow_ils"]) == D(page["totals"]["into"]) == 400
