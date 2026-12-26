"""What was paid for a property before the day it was bought (#458): the row keeps its day, and
figures count it on the purchase day, but for the XIRR since the start, which has it on the day it
was paid, at that day's rate (#462). Every value is invented."""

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
from tik.db.models import Cpi, FxRate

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
    left_out = ("account_id", "name", "costs_in_rows", "xirr", "xirr_ils")
    return {k: v for k, v in found.items() if k not in left_out}


def xirrs(client: TestClient, home: int, end: str, currency: str = "ILS") -> set[float]:
    """The return since the start, as each page that shows it says it."""
    found = get(client, "returns", end=end, currency=currency)["all_time"]
    lines = get(client, "summary", end=end, currency=currency)["lines"]
    return {round(r["mwr"]["rate"], 8) for r in found if r["account_id"] == home} | {
        round(r["nominal"]["rate"], 8) for r in lines if r["account_id"] == home}  # fmt: skip


def rates(client: TestClient, **by_day: str) -> None:
    with database(client).sessions() as session:
        for day, rate in by_day.items():
            session.add(FxRate(date=date.fromisoformat(day[1:].replace("_", "-")), currency="USD",
                               rate_to_ils=D(rate), source=FxSource.BOI))  # fmt: skip
        session.commit()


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
    assert xirrs(client, form, "2023-12-31") == xirrs(client, filed, "2023-12-31")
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
    rates(client, d2022_11_01="4", d2023_01_01="4", d2023_12_31="5")
    assert figures(client, early) == figures(client, on_day)
    # Only the owner's 300,000 moved, two months earlier: the return since then is a little lower.
    [lower], [higher] = (xirrs(client, h, "2024-01-01", "USD") for h in (early, on_day))
    assert 0 < lower < higher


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


def test_the_xirr_has_it_on_the_day_it_was_paid(client: TestClient) -> None:
    """100,000 a year before the purchase, 1,000,000 on it, and 1,221,000 a year after:
    100,000 * 1.21 + 1,000,000 * 1.1, so 10%; from the purchase day it would be 11%."""
    early = add(client, name="Early", first_value=BOUGHT,
                costs=[{"amount": "100000", "date": "2022-01-01"}])["account_id"]  # fmt: skip
    on_day = add(client, name="On", first_value=BOUGHT, costs=[{"amount": "100000"}])["account_id"]
    for home in (early, on_day):
        value(client, home, "2024-01-01", "1221000")
    assert xirrs(client, early, "2024-01-01") == {0.1}
    assert xirrs(client, on_day, "2024-01-01") == {0.11}
    # Each single year, and what was put in, are as before.
    assert figures(client, early) == figures(client, on_day)
    years = get(client, "returns", end="2024-01-01")["rows"]
    of = {home: [(r["start"], r["mwr"], r["twr"]) for r in years if r["account_id"] == home]
          for home in (early, on_day)}  # fmt: skip
    assert of[early] == of[on_day] != []
    # A chosen period has it no earlier than its own first day.
    [part] = [r for r in get(client, "returns", start="2023-01-01", end="2024-01-01")["all_time"]
              if r["account_id"] == early]  # fmt: skip
    assert part["mwr"]["rate"] == pytest.approx(0.11)


def test_it_is_converted_at_the_rate_of_the_day_it_was_paid(client: TestClient) -> None:
    """In shekels, 100,000 dollars at 3 a year before the purchase, 1,000,000 at 4 on it, and
    1,190,750 at 4 a year after: 300,000 * 1.21 + 4,000,000 * 1.1 = 4,763,000, so 10%."""
    home = add(client, country="US", first_value=BOUGHT,
               costs=[{"amount": "100000", "date": "2022-01-01"}])["account_id"]  # fmt: skip
    value(client, home, "2023-12-31", "1190750")
    rates(client, d2022_01_01="3", d2023_01_01="4", d2024_01_01="4")
    assert xirrs(client, home, "2024-01-01") == {0.1}
    [part] = [p for p in get(client, "properties")["properties"] if p["account_id"] == home]
    [today] = get(client, "returns")["all_time"]
    assert part["xirr_ils"]["rate"] == today["mwr"]["rate"]
    assert part["periods"][0]["put_in"] == "1100000.00"
    # The year keeps the purchase day's rate: an older one would show as a jump that day.
    assert part["periods"][0]["total_ils"] == pytest.approx(1190750 / 1100000 - 1)
    years = get(client, "returns", end="2024-01-01")["rows"]
    assert years[0]["twr"]["rate"] == pytest.approx(1190750 / 1100000 - 1)


def test_without_a_rate_for_that_day_it_stays_on_the_purchase_day(client: TestClient) -> None:
    """Until the refresh has the older rates, nothing the property showed before is lost."""
    costs = [{"amount": "100000", "date": "2022-01-01"}]
    home = add(client, country="US", first_value=BOUGHT, costs=costs)["account_id"]
    value(client, home, "2024-01-01", "1221000")
    rates(client, d2022_12_22="4", d2023_01_01="4", d2024_01_01="4")
    [line] = get(client, "returns", end="2024-01-01")["all_time"]
    assert (line["start"], line["mwr"]["rate"]) == ("2023-01-01", pytest.approx(0.11))


def test_the_return_covers_the_time_since_the_purchase(client: TestClient) -> None:
    """A small payment long before doesn't make a month a year, nor compound over its days: worth
    2% more a month after the purchase, about 2%, not a yearly rate."""
    home = add(client, first_value=BOUGHT, costs=[{"amount": "500", "date": "2021-12-01"}])
    value(client, home["account_id"], "2023-01-31", "1020000")
    [line] = get(client, "returns", end="2023-01-31")["all_time"]
    assert (line["mwr"]["annualized"], line["mwr"]["days"]) == (False, 30)
    assert line["mwr"]["rate"] == pytest.approx(0.0195, abs=0.0005)


def test_a_return_under_a_year_is_the_gain_on_what_was_put_in(client: TestClient) -> None:
    """900,000 paid two years before the rest, and 1,200,000 a month after: 20%, and no part of
    it lost to compounding a two-year rate over a month."""
    payments = [{"date": "2021-01-01", "amount": "900000"},
                {"date": "2023-01-01", "amount": "100000"}]  # fmt: skip
    home = add(client, first_value=BOUGHT, payments=payments)["account_id"]
    value(client, home, "2023-01-31", "1200000")
    [line] = get(client, "returns", end="2023-01-31")["all_time"]
    assert (line["mwr"]["annualized"], line["mwr"]["rate"]) == (False, pytest.approx(0.2))


def test_every_page_and_the_real_return_have_it(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    """Prices rise 10% in the year before the purchase and not after: in real terms 110,000 a year
    before and 1,000,000 on it. The total with a second property has it too."""
    costs = [{"amount": "100000", "date": "2022-01-01"}]
    home = add(client, name="Early", first_value=BOUGHT, costs=costs)["account_id"]
    value(client, home, "2024-01-01", "1221000")
    with database(client).sessions() as session:
        for year in range(2021, 2025):
            for month in range(1, 13):
                level = D(100) if year < 2022 else D(110)
                session.add(Cpi(period=f"{year}-{month:02}", value=level, base_period="2020"))
        session.commit()
    [line] = get(client, "returns", end="2024-01-01")["all_time"]
    [summed] = get(client, "summary", end="2024-01-01")["lines"]
    # 110,000 * g^2 + 1,000,000 * g = 1,221,000
    real = (-1_000_000 + (1_000_000**2 + 4 * 110_000 * 1_221_000) ** 0.5) / 220_000 - 1
    assert line["real_mwr"]["rate"] == pytest.approx(real)
    assert summed["real"]["rate"] == pytest.approx(real)
    assert line["mwr"]["rate"] == pytest.approx(0.1)
    # What the whole period made is the gain on what was put in: 1,221,000 / 1,100,000.
    assert line["mwr"]["cumulative"] == pytest.approx(0.11)
    assert main(["report", "--portfolio", "Dana", "--end", "01/01/2024"]) == 0
    assert "10.00%" in capsys.readouterr().out
    [today] = get(client, "returns")["all_time"]
    [shown] = get(client, "properties")["properties"]
    assert shown["xirr"]["rate"] == today["mwr"]["rate"]
    second = add(client, name="Second", first_value=BOUGHT)["account_id"]
    value(client, second, "2024-01-01", "1100000")  # 10% too, so the total is as well
    total = [r for r in get(client, "returns", end="2024-01-01")["all_time"]
             if r["account_id"] is None]  # fmt: skip
    assert [r["mwr"]["rate"] for r in total] == [pytest.approx(0.1)]


def test_transactions_has_it_at_the_rate_of_the_day_it_was_paid(client: TestClient) -> None:
    home = add(client, country="US", first_value=BOUGHT,
               costs=[{"amount": "100", "date": "2022-12-01"}])["account_id"]  # fmt: skip
    rates(client, d2022_12_01="3", d2023_01_01="4")
    page = client.get("/api/transactions", params={"account_id": home}).json()
    [row] = page["items"]
    assert (row["value_date"], row["counts_on"]) == ("2022-12-01", "2023-01-01")
    assert D(row["amount_in_ils"]) == D(row["flow_ils"]) == D(page["totals"]["into"]) == 300
