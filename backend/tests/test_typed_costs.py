"""The costs of buying a property typed in its form, one row per payment (#396): stored apart from
the transactions, counted through the ones tik derives from them, kept by a rebuild and replaced
by a file's. Invented values."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from tik.api.main import create_app
from tik.cli import main
from tik.db.enums import CostKind, PropertyItem
from tik.db.models import Import, Property, PropertyRow, Transaction
from tik.reconcile.typed_rows import TYPED_ACTION, TYPED_PARSER, adopt_old_costs

from .api.test_imports import commit, staged, upload
from .api.test_properties import add, get
from .api.test_routes import database, error
from .test_property_rows import get_rows, rows_file, save, value

pytestmark = pytest.mark.stored_figures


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


def typed(client: TestClient, home: int) -> list[tuple[str, str, Any]]:
    """The property's rows on Transactions that were typed: their day, amount and kind."""
    return [(r["value_date"], r["amount_ccy"], r["cost_kind"])
            for r in get_rows(client, account_id=str(home), order="asc") if r["typed"]]  # fmt: skip


THREE = [
    {"amount": "10000", "kind": "lawyer"},  # on the purchase day
    {"amount": "20000", "date": "2023-07-02", "kind": "agent"},  # 183 of 365 days are left
    {"amount": "30000", "date": "2024-01-01", "kind": "purchase_tax"},
]


@pytest.mark.postgres
def test_costs_on_three_days_count_each_on_its_own_day(client: TestClient) -> None:
    home = add(client, costs=THREE)
    assert [(c["amount"], c["date"], c["kind"]) for c in home["costs"]] == [
        ("10000", None, "lawyer"), ("20000", "2023-07-02", "agent"),
        ("30000", "2024-01-01", "purchase_tax"),
    ]  # fmt: skip
    account = home["account_id"]
    value(client, account, "2023-12-31", "1100000")
    value(client, account, "2024-12-31", "1100000")
    found = figures(client, account)
    year, second, *_ = found["periods"]
    # 2023: D = 1,000,000 + 10,000 + 20,000 x 183 / 365; V1 - V0 - deposits = 1,100,000 - 1,030,000.
    assert (year["put_in"], year["change"]) == ("1030000.00", "70000.00")
    assert year["capital"] == pytest.approx(70000 / (1010000 + 20000 * 183 / 365))
    # 2024: the purchase tax, paid on its first day, is all of D's deposits and adds no value.
    assert (second["put_in"], second["change"]) == ("30000", "-30000.00")
    assert second["capital"] == pytest.approx(-30000 / 1130000)
    assert (found["purchase_costs"], found["costs_in_rows"]) == ("60000", False)
    assert typed(client, account) == [
        ("2023-01-01", "10000", "lawyer"), ("2023-07-02", "20000", "agent"),
        ("2024-01-01", "30000", "purchase_tax"),
    ]  # fmt: skip

    # The same rows from a file give the same figures, the XIRR too.
    other = add(client, name="Filed")["account_id"]
    value(client, other, "2023-12-31", "1100000")
    value(client, other, "2024-12-31", "1100000")
    save(client, "01/01/2023,purchase_costs,owner,ILS,10000,lawyer,",
         "02/07/2023,purchase_costs,owner,ILS,20000,agent,",
         "01/01/2024,purchase_costs,owner,ILS,30000,tax,", home="Filed")  # fmt: skip
    filed = figures(client, other)
    assert filed["periods"] == found["periods"] and filed["xirr"] == found["xirr"]
    assert found["xirr"]["rate"] == pytest.approx(
        {r["account_id"]: r["mwr"] for r in get(client, "returns")["all_time"]}[account]["rate"]
    )


def test_one_undated_cost_counts_on_the_purchase_day_as_before(client: TestClient) -> None:
    """As the single sum did: on the purchase day, also once that day is corrected."""
    home = add(client, costs=[{"amount": "50000"}])["account_id"]
    assert typed(client, home) == [("2023-01-01", "50000", None)]
    year = figures(client, home)["periods"][0]
    assert year["put_in"] == "1050000.00"
    url = f"/api/properties/{home}"
    moved = client.patch(url, json={"first_value": first("2022-03-01")})
    assert moved.status_code == 200, moved.text
    assert typed(client, home) == [("2022-03-01", "50000", None)]
    assert figures(client, home)["periods"][0]["put_in"] == "1050000.00"


def test_the_form_corrects_and_deletes_costs(client: TestClient) -> None:
    home = add(client, costs=THREE)["account_id"]
    url = f"/api/properties/{home}"
    fewer = [{"amount": "12000", "date": "2023-02-01", "kind": "other"}, THREE[2]]
    changed = client.patch(url, json={"costs": fewer})
    assert changed.status_code == 200, changed.text
    assert [(c["amount"], c["date"]) for c in changed.json()["costs"]] == [
        ("12000", "2023-02-01"), ("30000", "2024-01-01")]  # fmt: skip
    assert typed(client, home) == [("2023-02-01", "12000", "other"),
                                   ("2024-01-01", "30000", "purchase_tax")]  # fmt: skip
    # Left out, they stay as they are; [] removes them, with their transactions.
    assert len(client.patch(url, json={"name": "Flat"}).json()["costs"]) == 2
    assert client.patch(url, json={"costs": []}).json()["costs"] == []
    assert typed(client, home) == []
    with database(client).sessions() as session:
        assert session.scalar(select(func.count()).select_from(Import)) == 0


def test_a_cost_must_fit_the_purchase(client: TestClient) -> None:
    home = add(client, costs=[THREE[1]])["account_id"]
    url = f"/api/properties/{home}"

    def costs(*given: dict[str, str]) -> Any:
        return client.patch(url, json={"costs": list(given)})

    error(costs({"amount": "5", "date": "2022-12-31"}), 422, "cost_before_purchase")
    error(costs({"amount": "5", "date": "2999-01-01"}), 422, "future_date")
    error(costs({"amount": "0"}), 422, "bad_costs")
    error(costs({"amount": "5", "kind": "tip"}), 422, "invalid_request")
    error(costs(*[{"amount": "1"}] * 51), 422, "invalid_request")
    # The purchase day can't pass a dated cost, unless the cost moves with it in the same request.
    error(client.patch(url, json={"first_value": first("2023-08-01")}), 409, "rows_before")
    both = {"first_value": first("2023-08-01"), "costs": [{"amount": "5", "date": "2023-08-02"}]}
    assert client.patch(url, json=both).status_code == 200
    assert typed(client, home) == [("2023-08-02", "5", None)]
    # A start that is no purchase has none.
    known = client.patch(url, json={"first_value": first("2023-08-01", kind="known_value")})
    assert known.status_code == 200, known.text
    assert known.json()["costs"] == [] and typed(client, home) == []
    error(costs({"amount": "5"}), 422, "costs_without_purchase")


def test_a_rebuild_keeps_what_was_typed(client: TestClient) -> None:
    home = add(client, costs=THREE)["account_id"]
    save(client, "02/01/2023,rent,owner,ILS,100,,")
    shown = ("value_date", "amount_ccy", "typed", "cost_kind", "property_item", "external")
    before = [{k: r[k] for k in shown} for r in get_rows(client)]
    found = figures(client, home)
    assert main(["rebuild", "--yes"]) == 0
    assert [{k: r[k] for k in shown} for r in get_rows(client)] == before
    assert figures(client, home) == found
    assert len(client.get("/api/imports").json()) == 1  # the file; the typed rows have none


def test_a_files_costs_count_instead_and_nothing_twice(client: TestClient) -> None:
    home = add(client, costs=THREE)["account_id"]
    data = rows_file("01/01/2023,purchase_costs,owner,ILS,8000,lawyer,")
    imp = staged(upload(client, **{"h.csv": data})["h.csv"])
    # The typed rows aren't the file's to replace: nothing of them is removed by it.
    assert imp["preview"]["diff"]["removed"] == 0
    [note] = [n for n in imp["preview"]["warnings"] if n["code"] == "property_costs_replaced"]
    assert D(note["params"]["typed_amount"]) == 60000
    assert commit(client, imp["id"]).status_code == 200
    rows = get_rows(client, account_id=str(home))
    assert [(r["amount_ccy"], r["typed"]) for r in rows] == [("8000", False)]
    found = figures(client, home)
    assert (found["purchase_costs"], found["costs_in_rows"]) == ("8000", True)
    [listed] = client.get("/api/properties").json()
    assert len(listed["costs"]) == 3  # kept, not counted
    # Read again, the file's rows are still there: the typed ones stay out.
    assert main(["rebuild", "--yes"]) == 0
    assert [r["typed"] for r in get_rows(client, account_id=str(home))] == [False]


def test_transactions_list_them_as_typed_with_their_kind(client: TestClient) -> None:
    home = add(client, costs=THREE)["account_id"]
    rows = get_rows(client, property_item="purchase_costs", order="asc")
    assert [(r["typed"], r["file_name"], r["external"], r["direction"]) for r in rows] == [
        (True, None, True, "in")] * 3  # fmt: skip
    assert rows[0]["account_id"] == home and rows[0]["property_item"] == "purchase_costs"
    assert get_rows(client, q="nothing like it") == []


def test_they_go_with_the_property(client: TestClient) -> None:
    home = add(client, costs=THREE)
    url = f"/api/properties/{home['account_id']}"
    [listed] = client.get("/api/properties").json()
    asked = listed["rows"]
    assert asked == 0  # no file's: the question doesn't count them
    gone = client.delete(f"{url}?rows={asked}")
    assert gone.status_code == 204, gone.text
    with database(client).sessions() as session:
        for table in (PropertyRow, Transaction, Import):
            assert session.scalar(select(func.count()).select_from(table)) == 0


def test_a_sum_typed_before_the_rows_becomes_one(client: TestClient) -> None:
    """`tik migrate` moves it, on every run: once, and again after a rollback typed one."""
    home = add(client)["account_id"]
    known = add(client, name="Known", first_value=first(kind="known_value"))["account_id"]
    before = figures(client, add(client, name="Typed", costs=[{"amount": "50000"}])["account_id"])
    with database(client).sessions() as session:
        for account, amount in ((home, D(50000)), (known, D(7))):
            session.get_one(Property, account).purchase_costs = amount
        session.commit()
        assert adopt_old_costs(session) == 1
        session.commit()
        assert adopt_old_costs(session) == 0
        assert session.get_one(Property, home).purchase_costs is None
        assert session.get_one(Property, known).purchase_costs is None
        [row] = session.scalars(select(PropertyRow).where(PropertyRow.account_id == home)).all()
        assert (row.account_id, row.item, row.date, row.amount) == (
            home, PropertyItem.PURCHASE_COSTS, None, 50000)  # fmt: skip
        imports = session.scalars(select(Import.parser_version).distinct()).all()
        assert imports == [TYPED_PARSER]
    after = figures(client, home)
    assert (after["periods"], after["xirr"]) == (before["periods"], before["xirr"])
    assert typed(client, home) == [("2023-01-01", "50000", None)]
    assert typed(client, known) == []
    # A rollback's sum replaces what was typed since.
    client.patch(f"/api/properties/{home}", json={"costs": THREE})
    with database(client).sessions() as session:
        session.get_one(Property, home).purchase_costs = D(9)
        session.commit()
        assert adopt_old_costs(session) == 1
        session.commit()
        rows = session.scalars(select(PropertyRow).where(PropertyRow.account_id == home)).all()
        assert [(r.amount, r.date, r.kind) for r in rows] == [(9, None, None)]
        assert session.scalars(
            select(Transaction.amount_ccy).where(
                Transaction.account_id == home, Transaction.raw_action == TYPED_ACTION
            )
        ).all() == [9]


def test_the_form_keeps_a_kind_it_was_given(client: TestClient) -> None:
    home = add(client, costs=[{"amount": "1", "kind": "index_linkage"}])
    assert home["costs"][0]["kind"] == CostKind.INDEX_LINKAGE.value


def test_typed_days_hold_back_nothing_while_a_file_states_the_costs(client: TestClient) -> None:
    """They count in nothing then, and the form doesn't show them."""
    home = add(client, costs=[{"amount": "5", "date": "2023-02-01"}])["account_id"]
    save(client, "01/05/2023,purchase_costs,owner,ILS,8000,lawyer,")
    moved = client.patch(f"/api/properties/{home}", json={"first_value": first("2023-03-01")})
    assert moved.status_code == 200, moved.text


MOVED = [{"amount": "5", "date": "2023-02-01", "kind": "lawyer"},
         {"amount": "7", "date": "2023-03-01"}]  # fmt: skip


def without_the_costs(client: TestClient) -> None:
    """The file's period read again, with no costs of buying in it."""
    imp = staged(upload(client, **{"h.csv": rows_file("02/05/2023,rent,owner,ILS,100,,")})["h.csv"])
    assert commit(client, imp["id"], confirm_removals=True).status_code == 200


def test_a_cost_the_purchase_moved_past_counts_on_the_purchase_day(client: TestClient) -> None:
    """Once the file no longer states the costs, too: before the purchase it would count in
    nothing and hold back every value (#399)."""
    home = add(client, costs=MOVED)["account_id"]
    url = f"/api/properties/{home}"
    save(client, "01/05/2023,purchase_costs,owner,ILS,8000,lawyer,")
    moved = client.patch(url, json={"first_value": first("2023-03-01")})
    assert moved.status_code == 200, moved.text
    assert [(c["amount"], c["date"]) for c in moved.json()["costs"]] == [
        ("5", None), ("7", "2023-03-01")]  # fmt: skip
    assert typed(client, home) == []  # the file's still count instead
    without_the_costs(client)
    assert typed(client, home) == [("2023-03-01", "5", "lawyer"), ("2023-03-01", "7", None)]
    assert figures(client, home)["purchase_costs"] == "12"
    value(client, home, "2024-01-01", "1100000")
    # Now they count, so the one that has a day holds the purchase back again.
    error(client.patch(url, json={"first_value": first("2023-04-01")}), 409, "rows_before")
    # Moved back, the purchase leaves the first its own day again.
    assert client.patch(url, json={"first_value": first("2023-01-01")}).status_code == 200
    assert typed(client, home) == [("2023-02-01", "5", "lawyer"), ("2023-03-01", "7", None)]


def test_a_mistaken_purchase_day_loses_no_typed_day(client: TestClient) -> None:
    """Moved past them and back while a file states the costs, with a rebuild between."""
    home = add(client, costs=MOVED)["account_id"]
    url = f"/api/properties/{home}"
    save(client, "01/05/2023,purchase_costs,owner,ILS,8000,lawyer,")
    assert client.patch(url, json={"first_value": first("2023-04-01")}).status_code == 200
    assert main(["rebuild", "--yes"]) == 0
    assert typed(client, home) == []
    back = client.patch(url, json={"first_value": first("2023-01-01")})
    assert [c["date"] for c in back.json()["costs"]] == ["2023-02-01", "2023-03-01"]
    without_the_costs(client)
    assert typed(client, home) == [("2023-02-01", "5", "lawyer"), ("2023-03-01", "7", None)]


def test_typed_rows_change_under_the_portfolios_lock(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Their transactions are deleted and made again: two writers at once would double them."""
    import tik.properties

    held: list[int] = []
    real = tik.properties.lock_portfolio
    monkeypatch.setattr(
        tik.properties, "lock_portfolio", lambda s, p: (held.append(p.id), real(s, p))
    )
    home = add(client, costs=THREE)["account_id"]
    assert held
    held.clear()
    client.patch(f"/api/properties/{home}", json={"costs": []})
    assert held
    held.clear()
    value(client, home, "2024-01-01", "1100000")
    assert held


def test_a_payment_of_the_price_counts_in_nothing_yet(client: TestClient) -> None:
    """The release that adds the item reads a payment the next one writes, after a rollback, and
    counts the whole price on the purchase day as before (#397): no rent, no money put in, no flow,
    no cash held by a manager."""
    account = add(client)["account_id"]
    value(client, account, "2023-12-31", "1100000")
    before = figures(client, account)
    with database(client).sessions() as session:
        imp = Import(portfolio_id=1, account_id=account, institution="manual", file_name="t",
                     file_sha256="t", raw_path="", imported_at=datetime.now(UTC),
                     status="committed")  # fmt: skip
        session.add(imp)
        session.flush()
        session.add(Transaction(account_id=account, import_id=imp.id, fingerprint="p",
                                value_date=date(2023, 6, 1), type="CASH_DEPOSIT", raw_action="p",
                                currency="ILS", amount_ccy=D(400000), commission=D(0),
                                custody_fee=D(0), tax_il=D(0), tax_foreign=D(0), raw_json={},
                                property_item=PropertyItem.PURCHASE_PAYMENT))  # fmt: skip
        session.commit()
    after = figures(client, account)
    assert (after["periods"], after["xirr"], after["held"]) == (
        before["periods"], before["xirr"], before["held"],
    )  # fmt: skip
    assert after["periods"][0]["put_in"] == "1000000.00"
