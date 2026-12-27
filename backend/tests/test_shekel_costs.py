"""A property in dollars with costs its owner paid in shekels (#466): the row keeps the shekels, and
every figure converts them at the rate of the day they were paid. Every value is invented."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik.api.main import create_app
from tik.cli import main
from tik.db.models import FxRate, Import
from tik.marketdata.refresh import Quotes, RefreshReport, refresh

from .api.test_imports import commit, staged, upload
from .api.test_properties import add, get
from .api.test_routes import database
from .api.uploads import previews_made
from .marketdata.test_fx import boi
from .marketdata.test_refresh import EMPTY
from .test_paid_before_purchase import notes, rates
from .test_property_rows import get_rows, rows_file, save, value

pytestmark = pytest.mark.stored_figures
COVERS = "01/01/2022,31/12/2024"
PRICE = {"date": "2023-01-01", "amount": "100000", "kind": "purchase"}


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def abroad(client: TestClient, name: str = "Home", **more: Any) -> int:
    return int(add(client, name=name, country="US", first_value=PRICE, **more)["account_id"])


def figures(client: TestClient, home: int) -> Any:
    [found] = [p for p in get(client, "properties")["properties"] if p["account_id"] == home]
    return found


def xirr(client: TestClient, home: int, currency: str, end: str = "2024-01-01") -> Any:
    found = get(client, "returns", end=end, currency=currency)["all_time"]
    return next(r["mwr"] for r in found if r["account_id"] == home)


@pytest.mark.postgres
def test_every_page_converts_at_the_rate_of_the_day(client: TestClient) -> None:
    """100,000 dollars and 8,000 shekels at 4 are 102,000 dollars in. A year later 3,600 shekels at
    3.6 are a repair of 1,000, and the property is worth 113,200: 112,200 is 10% more. In shekels,
    408,000 in and 407,520 - 3,600 at the end: 1% less."""
    home = abroad(client)
    save(client, "01/01/2023,purchase_costs,,ILS,8000,lawyer,",
         "01/01/2024,repair,owner,ILS,3600,,", covers=COVERS)  # fmt: skip
    value(client, home, "2024-01-01", "113200")
    rates(client, d2023_01_01="4", d2023_12_31="3.6", d2024_01_01="3.6")
    assert xirr(client, home, "USD")["rate"] == pytest.approx(0.1)
    assert xirr(client, home, "ILS")["rate"] == pytest.approx(-0.01)

    found = figures(client, home)
    bought, repaired = found["periods"][:2]
    assert D(found["purchase_costs"]) == 2000 and D(bought["put_in"]) == 102000
    assert D(repaired["net_rent"]) == D(found["net_rent"]) == -1000
    assert found["missing_rate"] is False
    # The same costs in dollars, in both currencies.
    [cost] = get(client, "costs", end="2024-01-01", currency="USD")["totals"][-1:]
    assert [D(c["amount"]) for c in cost["property_costs_by_item"]] == [1000]
    [cost] = get(client, "costs", end="2024-01-01")["totals"][-1:]
    assert [D(c["amount"]) for c in cost["property_costs_by_item"]] == [3600]
    # The rows keep the shekels.
    rows = get_rows(client, account_id=str(home), order="asc")
    assert [(r["currency"], D(r["amount_ccy"]), D(r["amount_in_ils"])) for r in rows] == [
        ("ILS", 8000, 8000), ("ILS", -3600, -3600)]  # fmt: skip
    totals = client.get("/api/transactions", params={"account_id": home}).json()["totals"]
    assert (D(totals["into"]), D(totals["costs"]), totals["unvalued"]) == (11600, 3600, 0)


def test_the_figures_are_those_of_the_same_costs_in_dollars(client: TestClient) -> None:
    """Each kind of row, against a twin whose rows were converted by hand at each day's rate."""
    shekels, dollars = abroad(client, "Shekels"), abroad(client, "Dollars")
    rows = [  # day, action, shekels, dollars
        ("20/12/2022", "purchase_costs", "4000", "1000"),  # counts on the purchase day, at 4
        ("01/01/2023", "purchase_costs", "4000", "1000"),
        ("01/02/2023", "management_fee", "350", "100"),  # at 3.5
        ("01/02/2023", "insurance", "700", "200"),
        ("01/02/2023", "property_tax", "350", "100"),
        ("01/03/2023", "accounting", "740", "200"),  # at 3.7
        ("01/03/2023", "other_cost", "370", "100"),
        ("01/03/2023", "income_tax", "1480", "400"),
        ("01/09/2023", "income_tax_refund", "380", "100"),  # at 3.8
    ]
    rent = "01/06/2023,rent,owner,USD,6000,,"
    save(client, rent, *(f"{day},{what},owner,ILS,{ils},," for day, what, ils, _ in rows),
         home="Shekels", covers=COVERS)  # fmt: skip
    save(client, rent, *(f"{day},{what},owner,USD,{usd},," for day, what, _, usd in rows),
         home="Dollars", covers=COVERS)  # fmt: skip
    for home in (shekels, dollars):
        value(client, home, "2023-12-31", "110000")
    rates(client, d2022_12_20="4", d2023_01_01="4", d2023_02_01="3.5", d2023_03_01="3.7",
          d2023_06_01="3.6", d2023_09_01="3.8", d2023_12_31="3.5")  # fmt: skip

    def plain(found: Any) -> Any:
        """Numbers as numbers: 1000 and 1000.00 are one amount."""
        if isinstance(found, dict):
            return {k: plain(v) for k, v in found.items() if k != "account_id"}
        if isinstance(found, list):
            return [plain(v) for v in found]
        if isinstance(found, float):
            return pytest.approx(found)
        try:
            return D(found).quantize(D("0.0001"))
        except (ArithmeticError, TypeError, ValueError):
            return found

    one, other = figures(client, shekels), figures(client, dollars)
    assert plain(one) == plain(other)
    year = one["periods"][0]
    assert (D(year["put_in"]), D(year["net_rent"]), D(year["income_tax"])) == (102000, 5300, 300)
    assert year["income"] == pytest.approx(5300 / 102000)
    # 408,000 in and 385,000 at the end; 21,600 of rent less 2,510 of costs.
    assert year["total_ils"] == pytest.approx((385000 - 408000 + 21600 - 2510) / 408000)
    for currency in ("USD", "ILS"):
        assert xirr(client, shekels, currency, "2023-12-31")["rate"] == pytest.approx(
            xirr(client, dollars, currency, "2023-12-31")["rate"])  # fmt: skip
    assert main(["rebuild", "--yes"]) == 0
    assert plain(figures(client, shekels)) == plain(one)


def test_without_a_rate_the_figures_are_missing_and_never_zero(client: TestClient) -> None:
    home = abroad(client, costs=[{"amount": "50"}])
    save(client, "01/01/2023,purchase_costs,,ILS,8000,,", "01/02/2023,repair,owner,ILS,700,,",
         "01/02/2023,income_tax,owner,ILS,700,,", "01/06/2024,rent,owner,USD,500,,",
         covers=COVERS)  # fmt: skip
    rates(client, d2024_01_01="4", d2024_12_31="4")
    found = figures(client, home)
    missing = ("put_in", "change", "net_rent", "income_tax", "purchase_costs", "xirr", "xirr_ils")
    assert {found[k] for k in missing} == {None} and found["missing_rate"] is True
    first, second = found["periods"][:2]
    alike = ("put_in", "change", "net_rent", "income_tax", "income", "capital", "total",
             "yield_on_cost", "total_ils")  # fmt: skip
    assert {first[k] for k in alike} == {None}
    # The next year has what it needs, but for what the property cost.
    assert D(second["net_rent"]) == 500 and second["income"] == pytest.approx(0.005)
    assert second["yield_on_cost"] is None
    # Returns starts once there is a rate, and says why.
    page = get(client, "returns", currency="USD", end="2024-12-31")
    [line] = page["all_time"]
    assert line["start"] > "2023-02-01"
    assert any("rate" in n["code"] for n in page["problems"])


def test_a_home_lived_in_misses_only_what_it_shows(client: TestClient) -> None:
    """A repair counts in none of its figures, so its missing rate isn't said; a cost of buying
    does."""
    home = abroad(client, occupancy="lived_in")
    save(client, "01/02/2023,repair,owner,ILS,350,,", covers="01/02/2023,28/02/2023")
    found = figures(client, home)
    assert found["missing_rate"] is False and D(found["put_in"]) == 100000
    assert found["net_rent"] is None and found["periods"][0]["capital"] == 0
    save(client, "01/01/2023,purchase_costs,,ILS,8,,", covers="01/01/2023,31/01/2023")
    found = figures(client, home)
    assert found["missing_rate"] is True and found["put_in"] is None


def test_what_has_to_be_in_dollars_is_refused_by_row(client: TestClient) -> None:
    abroad(client)
    refused, _, imp = notes(
        client,
        "01/02/2023,rent,owner,ILS,1,,",  # row 7
        "01/02/2023,repair,manager,ILS,1,,",
        "01/02/2023,income_tax,manager,ILS,1,,",
        "01/02/2023,improvement,owner,ILS,1,,",
        "01/02/2023,purchase_payment,owner,ILS,1,,",
        "01/02/2023,withdrawal,manager,ILS,1,,",
        "01/02/2023,deposit,manager,ILS,1,,",
        "01/02/2023,repair,owner,EUR,1,,",
        "01/02/2023,repair,owner,ILS,1,,",
        "01/02/2023,rent,owner,USD,1,,",
    )
    assert refused == {
        "property_currency_abroad": {"currency": "USD", "rows": "7, 8, 9, 10, 11, 12, 13, 14"}
    }
    assert commit(client, imp).status_code == 409


def test_a_property_in_shekels_takes_no_dollars(client: TestClient) -> None:
    add(client)
    refused, _, _ = notes(client, "01/02/2023,repair,owner,USD,1,,")
    assert refused == {"property_currency": {"currency": "ILS", "rows": "7"}}


def test_the_costs_that_replace_the_typed_ones_are_compared_in_dollars(client: TestClient) -> None:
    abroad(client, costs=[{"amount": "500"}])
    paid = ("20/12/2022,purchase_costs,,ILS,4000,,", "01/02/2023,purchase_costs,,USD,30,,")

    def said() -> dict[str, Any]:
        _, warnings, imp = notes(client, *paid)
        assert client.delete(f"/api/imports/{imp}").status_code == 204
        return {k: v for k, v in warnings.items() if k.startswith("property_costs")}

    assert said() == {"property_costs_replaced_no_rate": {}}
    # As in the figures, one from before the purchase is at the purchase day's rate.
    rates(client, d2022_12_20="5", d2023_01_01="4")
    [params] = said().values()
    assert (D(params["amount"]), D(params["typed_amount"])) == (1030, 500)
    assert params["currency"] == "USD"
    imp = staged(upload(client, **{"h.csv": rows_file(*paid, covers=COVERS)})["h.csv"])
    assert commit(client, imp["id"]).status_code == 200
    assert said() == {}  # a saved row states them already


@pytest.mark.postgres
def test_a_refresh_with_new_rates_brings_the_note_up_to_date(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app's own refresh: the rates it stores mark the preview that lacked one, and the worker
    it starts recomputes it. Other waiting files keep theirs."""
    answer = [""]  # what the Bank of Israel says

    def get_page(url: str) -> str:
        return answer[0] if "boi" in url else EMPTY

    def fake(session: Any, _today: date, retry_failed: bool = False) -> RefreshReport:
        return refresh(session, date(2023, 1, 10), get_page, lambda *_: Quotes({}, "ILS"))

    monkeypatch.setattr("tik.api.routes.marketdata.refresh", fake)
    abroad(client, costs=[{"amount": "500"}])
    _, said, waiting = notes(client, "01/01/2023,purchase_costs,,ILS,4000,,")
    assert "property_costs_replaced_no_rate" in said
    _, said, _ = notes(client, "01/02/2023,rent,owner,USD,70,,")
    assert not any(code.startswith("property_costs") for code in said)
    previews_made()

    marked: list[set[int]] = []

    def look(*_: object) -> None:
        with database(client).sessions() as session:
            marked.append({i.id for i in session.query(Import) if i.preview_due is not None})

    with monkeypatch.context() as m:  # what is marked, before a worker takes it
        m.setattr("tik.api.import_queue.kick_if_work", look)
        answer[0] = boi()
        assert client.post("/api/marketdata/refresh").status_code == 202
        answer[0] = boi(("2023-01-01", "4"))
        assert client.post("/api/marketdata/refresh").status_code == 202
    assert marked == [set(), {waiting}]
    with database(client).sessions() as session:
        assert session.query(FxRate).count() == 1

    # Nothing new is stored now, but the worker starts for what is still due.
    assert client.post("/api/marketdata/refresh").status_code == 202
    previews_made()
    now = client.get(f"/api/imports/{waiting}").json()["preview"]
    said = {n["code"]: n["params"] for n in now["warnings"]}
    assert "property_costs_replaced_no_rate" not in said
    assert D(said["property_costs_replaced"]["amount"]) == 1000
