"""The income tax on a property's rent, and its refund (#465): tax, and no running cost. Nothing
writes these rows in the release that adds them, so the tests store them as a file will. Invented
values."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik.api.main import create_app
from tik.cli import main
from tik.db.enums import PropertyItem, TransactionType
from tik.db.models import Import, Transaction
from tik.importers.base import ParsedTransaction
from tik.ingest.added_checks import RARE_DAYS, _alike

from .api.test_properties import add, get
from .api.test_property_figures import figures
from .api.test_routes import database
from .test_mortgage_figures import statement
from .test_property_rows import BOUGHT, get_rows, save, value

TAX, REFUND = PropertyItem.INCOME_TAX, PropertyItem.INCOME_TAX_REFUND
VIEWS = ("net", "pre_tax", "gross_of_fees")
COSTS = "01/01/2023,purchase_costs,owner,ILS,50000,,"
RENT = "01/01/2024,rent,owner,ILS,{},,"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def pay(client: TestClient, home: int, item: PropertyItem, day: str, amount: int,
        through: str = "owner", portfolio: int = 1) -> None:  # fmt: skip
    """A row of tax: below zero when paid, above when given back."""
    paid = item is TAX
    with database(client).sessions() as session:
        name = f"{item}-{day}-{through}"
        imp = Import(portfolio_id=portfolio, account_id=home, institution="manual", file_name=name,
                     file_sha256=name, raw_path="", imported_at=datetime.now(UTC),
                     status="committed")  # fmt: skip
        session.add(imp)
        session.flush()
        session.add(Transaction(
            account_id=home, import_id=imp.id, fingerprint=name, value_date=date.fromisoformat(day),
            type=TransactionType.TAX if paid else TransactionType.TAX_REFUND,
            raw_action=f"manual: {item}", currency="ILS", amount_ccy=D(-amount if paid else amount),
            commission=D(0), custody_fee=D(0), tax_il=D(0), tax_foreign=D(0), raw_json={},
            property_item=item, outside_cash=through == "owner",
        ))  # fmt: skip
        session.commit()


def rates(client: TestClient, **params: str) -> dict[str, float]:
    """The return in each view: the same for the property, its group and the whole portfolio, as it
    is all there is."""
    out = {}
    for view in VIEWS:
        found = []
        for scope in ({}, {"group": "real_estate"}):
            said = get(client, "summary", end="2024-12-31", view=view, **scope, **params)
            found += [x["nominal"]["rate"] for x in (*said["lines"], said["total"])]
        [row] = get(client, "returns", end="2024-12-31", view=view, **params)["all_time"]
        found.append(row["mwr"]["rate"])
        assert found == pytest.approx([found[0]] * len(found))
        out[view] = float(found[0])
    return out


@pytest.mark.postgres
def test_tax_the_owner_paid(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    """100,000 of rent less 40,000 of tax a year after 1,050,000 went in, and 1,204,500 at the end:
    1,050,000 x 1.21 = 60,000 x 1.1 + 1,204,500, 10% a year after tax."""
    home = add(client, first_value=BOUGHT)["account_id"]
    value(client, home, "2024-12-31", "1204500")
    save(client, COSTS, RENT.format(100000))
    without = rates(client)
    pay(client, home, TAX, "2024-01-01", 40000)
    after = rates(client)
    assert after["net"] == pytest.approx(0.1, abs=1e-6)
    assert after["pre_tax"] == pytest.approx(without["net"]) and without["net"] > 0.11
    assert after["gross_of_fees"] == pytest.approx(after["net"])
    capsys.readouterr()
    for view in VIEWS:
        args = ["report", "--portfolio", "Dana", "--end", "31/12/2024", "--view", view]
        assert main(args) == 0
        assert f"{after[view]:.2%}" in capsys.readouterr().out
    # No cost, and found by what it is.
    years = get(client, "costs", end="2024-12-31")["totals"]
    assert {t["year"]: D(t["total"]) for t in years} == {2023: 0, 2024: 0}
    assert all(t["property_costs_by_item"] == [] for t in years)
    [row] = get_rows(client, property_item="income_tax")
    assert (row["type"], row["direction"], D(row["amount_ccy"])) == ("TAX", "in", -40000)


def test_tax_given_back_to_the_owner(client: TestClient) -> None:
    """20,000 of rent and 40,000 given back are the same 60,000."""
    home = add(client, first_value=BOUGHT)["account_id"]
    value(client, home, "2024-12-31", "1204500")
    save(client, COSTS, RENT.format(20000))
    without = rates(client)
    pay(client, home, REFUND, "2024-01-01", 40000)
    after = rates(client)
    assert after["net"] == pytest.approx(0.1, abs=1e-6)
    assert after["pre_tax"] == pytest.approx(without["net"]) and without["net"] < 0.09
    assert after["gross_of_fees"] == pytest.approx(after["net"])
    [row] = get_rows(client, property_item="income_tax_refund")
    assert (row["type"], row["direction"], D(row["amount_ccy"])) == ("TAX_REFUND", "out", 40000)


@pytest.mark.parametrize(
    ("item", "instead", "rent"), [(TAX, "withdrawal", 108000), (REFUND, "deposit", 92000)]
)
def test_tax_through_a_manager(
    client: TestClient, item: PropertyItem, instead: str, rent: int
) -> None:
    """The manager collects the rent, withholds 8,000 (or receives as much back), pays 60,000 out
    after a year and holds 50,000 at the end beside 1,154,500: the same 10% a year. Before tax it is
    as if those 8,000 had been paid out to the owner (or sent by them) that day."""
    home = add(client, first_value=BOUGHT)["account_id"]
    value(client, home, "2024-12-31", "1154500")
    rows = [COSTS, f"01/07/2023,rent,manager,ILS,{rent + 10000},,",
            "01/01/2024,withdrawal,,ILS,60000,,"]  # fmt: skip
    save(client, *rows)
    pay(client, home, item, "2023-07-01", 8000, "manager")
    after = rates(client)
    assert after["net"] == pytest.approx(0.1, abs=1e-6)
    assert after["gross_of_fees"] == pytest.approx(after["net"])
    assert D(figures(client, home)["held"]) == 50000
    with database(client).sessions() as session:
        session.query(Transaction).filter_by(property_item=item).delete()
        session.commit()
    save(client, *rows, f"01/07/2023,{instead},,ILS,8000,,")
    assert after["pre_tax"] == pytest.approx(rates(client)["net"])
    assert (after["pre_tax"] > after["net"]) is (item is TAX)


@pytest.mark.postgres
def test_the_propertys_own_figures_are_before_it(client: TestClient) -> None:
    """Net rent and every rate of the year stay as they were; only the XIRR moves. The tax counts in
    the year it was paid."""
    home = add(client, first_value=BOUGHT)["account_id"]
    save(client, "01/06/2023,rent,owner,ILS,50000,,", "02/06/2023,property_tax,owner,ILS,500,,",
         "01/06/2024,rent,owner,ILS,50000,,")  # fmt: skip
    before = figures(client, home)
    assert before["income_tax"] is None and before["net_rent"] == "99500"
    assert {p["income_tax"] for p in before["periods"]} == {None}

    pay(client, home, TAX, "2023-08-01", 3000)
    pay(client, home, TAX, "2024-02-01", 1000, "manager")
    pay(client, home, REFUND, "2024-09-01", 1200)
    after = figures(client, home)
    assert D(after["income_tax"]) == 2800
    taxes = [p["income_tax"] for p in after["periods"]]
    assert [D(t) for t in taxes[:2]] == [3000, -200] and set(taxes[2:]) <= {None}
    assert after["xirr"]["rate"] < before["xirr"]["rate"]

    def rest(found: dict[str, Any]) -> dict[str, Any]:
        years = [{**p, "income_tax": None} for p in found["periods"]]
        return {**found, "periods": years, "income_tax": None, "xirr": None, "held": None}

    assert rest(after) == rest(before)


def test_cash_on_cash_is_before_it(client: TestClient) -> None:
    """100,000 of rent less 66,000 of payments is 34,000, with 9,000 of tax that year or without."""
    home = add(client, first_value=BOUGHT)["account_id"]
    save(client, "01/03/2023,rent,owner,ILS,100000,,")
    statement(client, home, 2023, "550000", {"2023-07-15": "66000"},
              principal="50000", interest="16000")  # fmt: skip
    before = figures(client, home)["cash_on_cash"]
    assert D(before["left"]) == 34000 and before["rate"] is not None
    pay(client, home, TAX, "2023-08-01", 9000)
    after = figures(client, home)
    assert after["cash_on_cash"] == before and D(after["income_tax"]) == 9000


def test_a_home_lived_in_shows_none(client: TestClient) -> None:
    home = add(client, occupancy="lived_in")["account_id"]
    pay(client, home, TAX, "2023-08-01", 3000)
    found = figures(client, home)
    assert found["income_tax"] is found["periods"][0]["income_tax"] is None
    assert len(get_rows(client, property_item="income_tax")) == 1


@pytest.mark.parametrize(
    ("one", "other", "apart", "same"),
    [
        (TAX, TAX, RARE_DAYS, True),
        (TAX, TAX, RARE_DAYS + 1, False),
        (REFUND, REFUND, RARE_DAYS, True),
        (REFUND, REFUND, RARE_DAYS + 1, False),
        (TAX, PropertyItem.PROPERTY_TAX, RARE_DAYS, True),
        (TAX, REFUND, 0, False),  # out, and in
        (REFUND, PropertyItem.REPAIR, 0, False),
        (REFUND, PropertyItem.DEPOSIT, 0, True),
    ],
)
def test_a_likely_duplicate(one: PropertyItem, other: PropertyItem, apart: int, same: bool) -> None:
    """Both kinds seldom come every month, and a refund is money that came in."""

    def row(item: PropertyItem, day: date) -> ParsedTransaction:
        came_in = item in (REFUND, PropertyItem.DEPOSIT)
        return ParsedTransaction(
            file_row_index=1, value_date=day, raw_action=str(item), currency="ILS",
            amount_ccy=D(500 if came_in else -500), property_item=item, raw={},
        )  # fmt: skip

    first = date(2025, 3, 10)
    later = date.fromordinal(first.toordinal() + apart)
    assert _alike(row(one, first), row(other, later)) is same
