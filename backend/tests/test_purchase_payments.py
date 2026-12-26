"""A property's price paid in several payments (#397): what is still to pay is owed to the
seller, the owner's money goes in on each payment's day, and a payment the mortgage paid is the
day its loan was paid out. Worked out by hand; every value is invented."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik.api.main import create_app
from tik.cli import main

from .api.test_imports import commit, staged, upload
from .api.test_properties import add, get
from .api.test_routes import error
from .test_mortgage_figures import statement
from .test_property_rows import BOUGHT, get_rows, rate, rows_file, save, value

pytestmark = pytest.mark.stored_figures


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def paid(day: str, amount: str, by: str = "owner") -> dict[str, str]:
    return {"date": day, "amount": amount, "paid_by": by}


def equity(client: TestClient, day: str) -> D:
    return D(get(client, "allocation", day=day)["total"])


def listed(client: TestClient) -> Any:
    [found] = client.get("/api/properties").json()
    return found


def by_definition(flows: list[tuple[date, int]], r: float) -> float:
    start = flows[0][0]
    return sum(a / (1 + r) ** ((d - start).days / 365) for d, a in flows)


THREE = [paid("2023-01-01", "200000"), paid("2023-07-02", "300000"), paid("2024-01-01", "500000")]


@pytest.mark.postgres
def test_a_price_paid_by_the_owner_on_three_days(client: TestClient) -> None:
    """1,000,000 signed on 01/01/2023 and paid 200,000, 300,000 and 500,000. Until each payment
    the rest is owed to the seller; the XIRR has each on its day; the yearly table doesn't move."""
    home = add(client, first_value=BOUGHT, payments=THREE)["account_id"]
    value(client, home, "2024-12-31", "1100000")
    assert [(e["date"], e["amount"], e["paid_by"]) for e in listed(client)["payments"]] == [
        ("2023-01-01", "200000", "owner"), ("2023-07-02", "300000", "owner"),
        ("2024-01-01", "500000", "owner"),
    ]  # fmt: skip
    assert [equity(client, d) for d in ("2023-01-01", "2023-07-01", "2023-07-02", "2023-12-31",
                                        "2024-01-01", "2024-12-31")] == [
        200000, 200000, 500000, 500000, 1000000, 1100000]  # fmt: skip
    [own] = get(client, "allocation", day="2023-07-02")["properties"]
    assert (D(own["owed"]), D(own["owed_to_seller"]), D(own["equity"])) == (500000, 500000, 500000)
    holdings = get(client, "allocation", day="2023-07-02")["holdings"]
    assert {(h["is_mortgage"], h["is_owed_to_seller"], D(h["value"])) for h in holdings} == {
        (False, False, D(1000000)), (True, True, D(-500000))}  # fmt: skip
    r = rate(client)
    flows = [(date(2023, 1, 1), -200000), (date(2023, 7, 2), -300000),
             (date(2024, 1, 1), -500000), (date(2024, 12, 31), 1100000)]  # fmt: skip
    assert by_definition(flows, r) == pytest.approx(0, abs=1)
    whole = add(client, name="Whole", first_value=BOUGHT)["account_id"]
    value(client, whole, "2024-12-31", "1100000")
    figures = {p["account_id"]: p for p in get(client, "properties")["properties"]}
    assert figures[home]["periods"] == figures[whole]["periods"]  # as if bought outright
    assert figures[home]["xirr"]["rate"] > figures[whole]["xirr"]["rate"]
    assert (D(figures[home]["owed_ils"]), D(figures[home]["to_seller_ils"])) == (0, 0)


def test_payments_short_of_the_price_leave_the_rest_owed(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT, payments=THREE[:2])["account_id"]
    assert D(listed(client)["to_pay"]) == 500000
    assert equity(client, "2024-12-31") == 500000  # never filled in by a guess
    figures = get(client, "properties")["properties"][0]
    assert (D(figures["owed_ils"]), D(figures["to_seller_ils"])) == (500000, 500000)
    assert add(client, name="Outright", first_value=BOUGHT)["to_pay"] is None
    assert home


@pytest.mark.parametrize(
    ("payments", "code"),
    [
        ([paid("1985-12-31", "1000")], "too_early"),
        ([paid("2023-01-01", "600000"), paid("2023-02-01", "400001")], "payments_above_price"),
        ([paid("2099-01-01", "1000")], "future_date"),
        ([paid("2023-01-01", "0")], "bad_payment"),
    ],
)
def test_a_payment_must_fit_the_price(
    client: TestClient, payments: list[dict[str, str]], code: str
) -> None:
    made = client.post("/api/properties", json={
        "name": "Home", "country": "IL", "occupancy": "rented", "first_value": BOUGHT,
        "payments": payments,
    })  # fmt: skip
    error(made, 422, code)
    if code == "payments_above_price":
        assert "index linkage" in made.json()["message"]


def test_the_price_and_its_day_hold_their_payments(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT, payments=THREE)["account_id"]
    url = f"/api/properties/{home}"
    lower = client.patch(url, json={"first_value": {**BOUGHT, "amount": "900000"}})
    error(lower, 422, "payments_above_price")
    moved = client.patch(url, json={"first_value": {**BOUGHT, "amount": "900000"},
                                    "payments": THREE[:2]})  # fmt: skip
    assert moved.status_code == 200, moved.text
    known = {"date": "2023-01-01", "amount": "1000000", "kind": "known_value"}
    none = client.post("/api/properties", json={
        "name": "Known", "country": "IL", "occupancy": "rented", "first_value": known,
        "payments": THREE[:1],
    })  # fmt: skip
    error(none, 422, "payments_without_purchase")
    gone = client.patch(url, json={"payments": []})
    assert gone.status_code == 200 and gone.json()["payments"] == []
    assert equity(client, "2023-01-01") == 900000  # all of it on the purchase day, as before


MORTGAGED = [paid("2023-02-01", "100000"), paid("2023-03-01", "300000"),
             paid("2023-06-01", "600000", "mortgage")]  # fmt: skip


def two_statements(client: TestClient, home: int, lent: int = 600000) -> None:
    statement(client, home, 2023, str(lent - 10000), {"2023-07-15": "15000"},
              principal="10000", interest="5000")  # fmt: skip
    statement(client, home, 2024, str(lent - 20000), {"2024-07-15": "15000"},
              principal="10000", interest="5000")  # fmt: skip


@pytest.mark.postgres
def test_a_price_paid_with_a_mortgage(client: TestClient) -> None:
    """The mortgage paid 600,000 on 01/06/2023: its loan was paid out that day, so the equity
    doesn't move, and the owner put in only their own 400,000 and the loan's payments."""
    home = add(client, first_value=BOUGHT, payments=MORTGAGED, has_mortgage=True)["account_id"]
    # Before its statement is in, it counts as if there were no loan: the owner paid it all.
    assert equity(client, "2023-06-01") == 1000000
    two_statements(client, home)
    assert [equity(client, d) for d in ("2023-01-15", "2023-02-01", "2023-03-01", "2023-05-31",
                                        "2023-06-01", "2023-07-15", "2024-12-31")] == [
        0, 100000, 400000, 400000, 400000, 410000, 420000]  # fmt: skip
    [own] = get(client, "allocation", day="2023-06-01")["properties"]
    assert (D(own["owed"]), D(own["owed_to_seller"]), own["loan_gap"]) == (600000, 0, None)
    [own] = get(client, "allocation", day="2023-05-31")["properties"]
    assert (D(own["owed"]), D(own["owed_to_seller"])) == (600000, 600000)
    r = rate(client)
    flows = [(date(2023, 2, 1), -100000), (date(2023, 3, 1), -300000),
             (date(2023, 7, 15), -15000), (date(2024, 7, 15), -15000),
             (date(2024, 12, 31), 420000)]  # fmt: skip
    assert by_definition(flows, r) == pytest.approx(0, abs=1)
    rows = get_rows(client, property_item="purchase_payment", order="asc")
    assert [(r["value_date"], r["paid_by"], r["external"], r["typed"]) for r in rows] == [
        ("2023-02-01", "owner", True, True), ("2023-03-01", "owner", True, True),
        ("2023-06-01", "mortgage", False, True),
    ]  # fmt: skip
    outside = get_rows(client, property_item="purchase_payment", external="false")
    assert [r["value_date"] for r in outside] == ["2023-06-01"]


def test_a_loan_that_disagrees_with_its_payment_is_asked_about(client: TestClient) -> None:
    """The statement lent 650,000 for the purchase, the payment says 600,000: the page asks, and
    meanwhile the 50,000 more went to the owner on the payment's day, keeping the bank's balance."""
    home = add(client, first_value=BOUGHT, payments=MORTGAGED, has_mortgage=True)["account_id"]
    two_statements(client, home, lent=650000)
    assert D(listed(client)["estimate"]["loan_gap"]) == 50000
    assert (equity(client, "2023-05-31"), equity(client, "2023-06-01")) == (400000, 350000)
    r = rate(client)
    flows = [(date(2023, 2, 1), -100000), (date(2023, 3, 1), -300000),
             (date(2023, 6, 1), 50000), (date(2023, 7, 15), -15000),
             (date(2024, 7, 15), -15000), (date(2024, 12, 31), 370000)]  # fmt: skip
    assert by_definition(flows, r) == pytest.approx(0, abs=1)


def test_a_loan_no_payment_names_is_asked_about_too(client: TestClient) -> None:
    owner = [paid("2023-01-01", "400000"), paid("2023-01-01", "600000")]
    home = add(client, first_value=BOUGHT, payments=owner, has_mortgage=True)["account_id"]
    statement(client, home, 2023, "590000", {"2023-02-15": "15000"},
              principal="10000", interest="5000")  # fmt: skip
    assert D(listed(client)["estimate"]["loan_gap"]) == 600000


def test_a_manual_file_pays_the_price_and_replaces_the_typed_payments(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT, payments=THREE)["account_id"]
    save(client, "01/01/2023,purchase_payment,owner,ILS,400000,,",
         "01/06/2023,purchase_payment,mortgage,ILS,600000,,")  # fmt: skip
    rows = get_rows(client, property_item="purchase_payment", order="asc")
    assert [(r["value_date"], r["paid_by"], r["typed"]) for r in rows] == [
        ("2023-01-01", "owner", False), ("2023-06-01", "mortgage", False)]  # fmt: skip
    assert len(listed(client)["payments"]) == 3  # kept, and counting again without the file's
    # No statement yet: the mortgage's payment counts as the owner's, as if there were no loan.
    assert equity(client, "2023-06-01") == 1000000
    assert home


def test_typed_payments_fit_the_purchase_when_a_file_stops_stating_them(client: TestClient) -> None:
    """Meanwhile they count in nothing, so the purchase day may move past one, which then counts
    on that day; the price still can't go below what they come to."""
    home = add(client, first_value=BOUGHT, payments=THREE)["account_id"]
    url = f"/api/properties/{home}"
    save(client, "01/05/2023,purchase_payment,owner,ILS,400000,,")
    later = {**BOUGHT, "date": "2023-03-01"}
    error(client.patch(url, json={"first_value": {**later, "amount": "900000"}}), 422,
          "typed_payments_above_price")  # fmt: skip
    moved = client.patch(url, json={"first_value": later})
    assert moved.status_code == 200, moved.text
    without = rows_file("02/05/2023,rent,owner,ILS,100,,")  # its period again, with no payment
    imp = staged(upload(client, **{"h.csv": without})["h.csv"])
    assert commit(client, imp["id"], confirm_removals=True).status_code == 200
    assert [p["date"] for p in listed(client)["payments"]] == [
        "2023-01-01", "2023-07-02", "2024-01-01"]  # fmt: skip
    assert [equity(client, d) for d in ("2023-03-01", "2023-07-02", "2024-01-01")] == [
        200000, 500000, 1000000]  # fmt: skip
    value(client, home, "2024-12-31", "1100000")  # nothing holds a later value back
    # Moved back, the purchase leaves the first its own day again.
    assert client.patch(url, json={"first_value": BOUGHT}).status_code == 200
    assert equity(client, "2023-01-01") == 200000


def test_the_form_knows_the_days_a_file_says_it_was_paid_for(client: TestClient) -> None:
    """It asks about those long before a purchase day it moves (#461): the payments' and the costs',
    not the typed ones, which it shows, nor any other row."""
    costs = [{"amount": "7", "date": "2022-11-01"}]
    home = add(client, first_value=BOUGHT, payments=THREE, costs=costs)["account_id"]
    assert listed(client)["paid_days_in_rows"] == []
    save(client, "01/06/2023,purchase_payment,mortgage,ILS,600000,,",
         "01/01/2023,purchase_payment,owner,ILS,300000,,",
         "01/01/2023,purchase_costs,owner,ILS,8000,lawyer,",
         "01/02/2023,purchase_costs,owner,ILS,9000,agent,",
         "01/03/2023,rent,owner,ILS,100,,")  # fmt: skip
    days = ["2023-01-01", "2023-02-01", "2023-06-01"]
    assert listed(client)["paid_days_in_rows"] == days
    # They are the days they were paid, also once a later purchase has them count on its own.
    later = client.patch(f"/api/properties/{home}",
                         json={"first_value": {**BOUGHT, "date": "2023-03-01"}})  # fmt: skip
    assert later.status_code == 200, later.text
    assert later.json()["paid_days_in_rows"] == days


@pytest.mark.parametrize("fixed", [[paid("2023-01-01", "900000")], []])
def test_a_price_is_corrected_with_the_typed_payments_a_file_replaced(
    client: TestClient, fixed: list[dict[str, str]]
) -> None:
    """The price and one typed payment had 100,000 of index linkage in them; the file's payments
    don't. The price is refused until the typed one is corrected or removed in the same save."""
    home = add(client, first_value=BOUGHT, payments=[paid("2023-01-01", "1000000")])["account_id"]
    save(client, "01/01/2023,purchase_payment,owner,ILS,400000,,",
         "01/06/2023,purchase_payment,owner,ILS,500000,,")  # fmt: skip
    url = f"/api/properties/{home}"
    lower = {"first_value": {**BOUGHT, "amount": "900000"}}
    error(client.patch(url, json=lower), 422, "typed_payments_above_price")
    still = client.patch(url, json={**lower, "payments": [paid("2023-01-01", "900001")]})
    error(still, 422, "payments_above_price")
    assert listed(client)["values"][0]["amount"] == "1000000"  # all or nothing
    done = client.patch(url, json={**lower, "payments": fixed})
    assert done.status_code == 200, done.text
    assert [p["amount"] for p in done.json()["payments"]] == [p["amount"] for p in fixed]
    # The file's still count, and only they.
    assert [equity(client, d) for d in ("2023-01-01", "2023-06-01")] == [400000, 900000]
    # Below what the file states, the typed ones aren't what refuses it.
    under = {"first_value": {**BOUGHT, "amount": "800000"}, "payments": []}
    error(client.patch(url, json=under), 422, "payments_above_price")


@pytest.mark.postgres
def test_a_rebuild_keeps_typed_payments_the_purchase_moved_past(client: TestClient) -> None:
    """The purchase day moved past the owner's payment and the mortgage's while a file stated the
    payments. Once it doesn't, both count on the purchase day, before and after a rebuild, and the
    loan its statements show was paid out then; moved back, each has its own day again."""
    payments = [paid("2023-01-01", "400000"), paid("2023-02-01", "600000", "mortgage")]
    home = add(client, first_value=BOUGHT, payments=payments, has_mortgage=True)["account_id"]
    url = f"/api/properties/{home}"
    save(client, "01/05/2023,purchase_payment,owner,ILS,400000,,")
    moved = client.patch(url, json={"first_value": {**BOUGHT, "date": "2023-03-01"}})
    assert moved.status_code == 200, moved.text
    without = rows_file("02/05/2023,rent,owner,ILS,100,,")
    imp = staged(upload(client, **{"h.csv": without})["h.csv"])
    assert commit(client, imp["id"], confirm_removals=True).status_code == 200

    def found() -> Any:
        rows = get_rows(client, property_item="purchase_payment", order="asc")
        return [(r["counts_on"] or r["value_date"], r["amount_ccy"], r["paid_by"], r["external"])
                for r in rows]  # fmt: skip

    on_day = [("2023-03-01", "400000", "owner", True), ("2023-03-01", "600000", "mortgage", False)]
    assert found() == on_day
    assert main(["rebuild", "--yes"]) == 0
    assert found() == on_day
    two_statements(client, home)
    days = ("2023-03-01", "2023-07-15", "2024-12-31")
    assert [equity(client, d) for d in days] == [400000, 410000, 420000]
    assert listed(client)["estimate"]["loan_gap"] is None
    assert client.patch(url, json={"first_value": BOUGHT}).status_code == 200
    assert [r[0] for r in found()] == ["2023-01-01", "2023-02-01"]


def test_a_file_that_pays_more_than_the_price_is_refused(client: TestClient) -> None:
    add(client, first_value=BOUGHT)
    imp = staged(upload(client, **{"home.csv": rows_file(
        "01/01/2023,purchase_payment,owner,ILS,1000001,,")})["home.csv"])  # fmt: skip
    assert not imp["preview"]["ready"]
    codes = [n["code"] for n in imp["preview"]["conflicts"]]
    assert "property_payments_above_price" in codes


def test_payments_of_an_earlier_file_count_in_the_price(client: TestClient) -> None:
    """Those a file replaces, of its own period, don't; nor do the typed ones, which it is said to
    replace."""
    typed = [paid("2023-01-01", "50000")]
    add(client, first_value=BOUGHT, payments=typed)

    def preview(day: str, amount: str, covers: str) -> Any:
        rows = rows_file(f"{day},purchase_payment,owner,ILS,{amount},,", covers=covers)
        return staged(upload(client, **{"home.csv": rows})["home.csv"])

    first = preview("01/01/2023", "600000", "01/01/2023,31/01/2023")
    [note] = first["preview"]["warnings"]
    assert note["code"] == "property_payments_replaced"
    assert (D(note["params"]["amount"]), D(note["params"]["typed_amount"])) == (600000, 50000)
    assert commit(client, first["id"]).status_code == 200
    other = preview("01/06/2023", "600000", "01/06/2023,30/06/2023")["preview"]
    assert [n["code"] for n in other["conflicts"]] == ["property_payments_with_saved_above_price"]
    again = preview("01/01/2023", "700000", "01/01/2023,31/01/2023")["preview"]
    assert again["conflicts"] == [] and again["warnings"] == []


def test_a_file_row_paid_by_someone_else_is_refused(client: TestClient) -> None:
    add(client, first_value=BOUGHT)
    found = upload(client, **{"home.csv": rows_file(
        "01/01/2023,purchase_payment,manager,ILS,1000,,")})["home.csv"]  # fmt: skip
    assert found["error"]["code"] == "parse_error"
    assert "paid by the owner ('owner') or the mortgage" in found["error"]["message"]


def test_the_command_line_says_what_is_owed_to_the_seller(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    home = add(client, first_value=BOUGHT, payments=MORTGAGED[:2], has_mortgage=True)["account_id"]
    assert main(["property", "--portfolio", "Dana", "list"]) == 0
    out = capsys.readouterr().out
    assert "before mortgage" in out and "600,000 ILS of the price still to pay the seller" in out
    two_statements(client, home)
    assert main(["property", "--portfolio", "Dana", "list"]) == 0
    out = capsys.readouterr().out
    assert "580,000 ILS owed on its mortgage" in out
    assert "lent 600,000 ILS more for the purchase" in out


def test_a_gap_on_the_purchase_day_counts_once(client: TestClient) -> None:
    """The mortgage's 600,000 paid on the signing day, and its statement lent 650,000: the owner
    put in 400,000 and got 50,000 back that day, so the first day's money in is 350,000."""
    on_day = [paid("2023-01-01", "400000"), paid("2023-01-01", "600000", "mortgage")]
    home = add(client, first_value=BOUGHT, payments=on_day, has_mortgage=True)["account_id"]
    two_statements(client, home, lent=650000)
    assert D(listed(client)["estimate"]["loan_gap"]) == 50000
    assert D(listed(client)["estimate"]["loan_lent"]) == 650000
    assert equity(client, "2023-01-01") == 350000
    r = rate(client)
    flows = [(date(2023, 1, 1), -350000), (date(2023, 7, 15), -15000),
             (date(2024, 7, 15), -15000), (date(2024, 12, 31), 370000)]  # fmt: skip
    assert by_definition(flows, r) == pytest.approx(0, abs=1)


def test_a_files_payments_count_in_nothing_without_a_purchase(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    value(client, home, "2024-12-31", "1100000")
    save(client, "01/01/2023,purchase_payment,owner,ILS,400000,,",
         "01/06/2023,purchase_payment,owner,ILS,600000,,")  # fmt: skip
    assert listed(client)["payments_in_rows"] is True
    # A file's payments hold the price too.
    lower = client.patch(
        f"/api/properties/{home}", json={"first_value": {**BOUGHT, "amount": "900000"}}
    )
    error(lower, 422, "payments_above_price")
    known = {"date": "2023-01-01", "amount": "1000000", "kind": "known_value"}
    moved = client.patch(f"/api/properties/{home}", json={"first_value": known})
    assert moved.status_code == 200, moved.text
    whole = add(client, name="Known", first_value=known)["account_id"]
    value(client, whole, "2024-12-31", "1100000")
    rows = get(client, "returns", end="2024-12-31")["all_time"]
    found = {r["account_id"]: r["mwr"]["rate"] for r in rows if r.get("account_id")}
    assert found[home] == pytest.approx(found[whole])


def test_statements_that_dont_reach_the_purchase_ask_nothing(client: TestClient) -> None:
    old = {"date": "2015-01-01", "amount": "1000000", "kind": "purchase"}
    payments = [paid("2015-01-01", "400000"), paid("2015-01-01", "600000", "mortgage")]
    home = add(client, first_value=old, payments=payments, has_mortgage=True)["account_id"]
    statement(client, home, 2023, "500000", {f"2023-{m:02}-15": "1500" for m in range(1, 13)},
              principal="12000", interest="6000")  # fmt: skip
    assert listed(client)["estimate"]["loan_gap"] is None


def test_a_payment_the_later_statements_dont_show_is_asked_about(client: TestClient) -> None:
    """Statements from 2023 show a loan already running; the mortgage's payment in 2024 is not
    in them: asked about, and meanwhile the owner's money, so no gain appears on its day."""
    old = {"date": "2020-01-01", "amount": "1000000", "kind": "purchase"}
    payments = [paid("2020-01-01", "400000"), paid("2024-03-01", "600000", "mortgage")]
    home = add(client, first_value=old, payments=payments, has_mortgage=True)["account_id"]
    for year, balance in ((2023, "600000"), (2024, "590000")):
        statement(client, home, year, balance, {f"{year}-{m:02}-15": "1500" for m in range(1, 13)},
                  principal="10000", interest="8000")  # fmt: skip
    assert D(listed(client)["estimate"]["loan_gap"]) == -600000
    # The equity rises on its day by the money taken as the owner's, not by a gain.
    rise = equity(client, "2024-03-01") - equity(client, "2024-02-29")
    year = get(client, "summary", end="2024-12-31")["total"]["this_year"]
    assert rise == 600000
    # Money in: the payment and the loan's 18,000 of payments; the year's loss is its interest.
    assert (D(year["deposits"]), D(year["gain"])) == (618000, -8000)
