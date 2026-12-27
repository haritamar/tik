"""A property's rent and costs (#28): the manual file, what it asks and refuses, and the figures,
worked out by hand. Everything here is invented."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date
from decimal import Decimal as D
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from tik import access
from tik.api.import_queue import refresh_due
from tik.api.main import create_app
from tik.cli import main
from tik.config import get_settings
from tik.db.enums import FxSource, Institution, PropertyItem, TransactionType
from tik.db.models import FxRate, Import, Portfolio, Transaction
from tik.importers.base import ParsedTransaction, ParseError, ReportFile
from tik.importers.detect import detect, parse_file
from tik.importers.manual import PROPERTY_ACTIONS, PROPERTY_TEMPLATE, ManualHistory
from tik.ingest.raw_store import RawStore, raw_store

from .api.test_imports import commit, staged, upload
from .api.test_properties import add, get
from .api.test_routes import database, error

T, P = TransactionType, PropertyItem
YEARS = "01/01/2023,31/12/2024"


def rows_file(*rows: str, home: str = "Home", covers: str = YEARS, head: str = "") -> bytes:
    lines = ["tik manual history,1", f"property,{home}", f"covers,{covers}", *head.split("\n"), "",
             "date,action,through,currency,amount,source,note", *rows]  # fmt: skip
    return ("\n".join(lines) + "\n").encode("utf-8-sig")


def parsed(*rows: str, **kw: str) -> list[ParsedTransaction]:
    return parse_file(ReportFile("home.csv", rows_file(*rows, **kw)), []).transactions


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def save(client: TestClient, *rows: str, **kw: str) -> dict[str, Any]:
    imp = staged(upload(client, **{"home.csv": rows_file(*rows, **kw)})["home.csv"])
    assert imp["preview"]["ready"], imp["preview"]
    done = commit(client, imp["id"])
    assert done.status_code == 200, done.text
    return imp


def value(client: TestClient, home: int, day: str, amount: str) -> None:
    body = {"date": day, "amount": amount, "kind": "appraisal"}
    made = client.post(f"/api/properties/{home}/values", json=body)
    assert made.status_code == 201, made.text


# --- the file --------------------------------------------------------------------------------


def test_the_template_parses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "flat.csv"
    assert main(["manual-template", "--property", str(path)]) == 0
    file = ReportFile("t.csv", path.read_bytes())
    assert file.data == PROPERTY_TEMPLATE.encode("utf-8-sig")
    assert isinstance(detect(file), ManualHistory)
    result = parse_file(file, [])
    assert (result.institution, result.account_name) == (
        Institution.MANUAL, "the property's name in tik")  # fmt: skip
    assert (result.period_from, result.period_to) == (date(2026, 1, 1), date(2026, 3, 31))
    assert len(result.transactions) == 6


@pytest.mark.parametrize(
    ("row", "kind", "amount", "direct"),
    [
        ("rent,owner", T.DIVIDEND, 100, True),
        ("rent,manager", T.DIVIDEND, 100, False),
        ("management_fee,manager", T.FEE_MGMT, -100, False),
        ("repair,owner", T.FEE_OTHER, -100, True),
        ("insurance,owner", T.FEE_OTHER, -100, True),
        ("property_tax,manager", T.FEE_OTHER, -100, False),
        ("income_tax,owner", T.TAX, -100, True),
        ("income_tax,manager", T.TAX, -100, False),
        ("income_tax_refund,owner", T.TAX_REFUND, 100, True),
        ("income_tax_refund,manager", T.TAX_REFUND, 100, False),
        ("accounting,owner", T.FEE_OTHER, -100, True),
        ("other_cost,owner", T.FEE_OTHER, -100, True),
        ("improvement,owner", T.CASH_DEPOSIT, 100, False),
        ("improvement,manager", T.INTERNAL_TRANSFER, -100, False),
        ("purchase_costs,", T.CASH_DEPOSIT, 100, False),
        ("withdrawal,", T.CASH_WITHDRAWAL, -100, False),
        ("deposit,manager", T.CASH_DEPOSIT, 100, False),
    ],
)
def test_every_action(row: str, kind: TransactionType, amount: int, direct: bool) -> None:
    [t] = parsed(f"02/01/2023,{row},ILS,100,bill,a note")
    action = row.split(",")[0]
    assert (t.type, t.amount_ccy, t.amount_ils, t.outside_cash) == (kind, amount, amount, direct)
    assert (t.property_item, t.raw_action) == (PropertyItem(action), f"manual: {action}")
    assert t.raw_description == "a note · bill"


def test_every_kind_of_row_can_be_written() -> None:
    """But a mortgage's payments, which come from the bank's statement."""
    assert set(PROPERTY_ACTIONS) == set(PropertyItem) - {PropertyItem.MORTGAGE_PAYMENT}


@pytest.mark.parametrize(
    ("row", "said"),
    [
        ("02/01/2023,rent,,ILS,100,,", "'through' must say"),
        ("02/01/2023,repair,bank,ILS,100,,", "'through' must say"),
        ("02/01/2023,improvement,,ILS,100,,", "'through' must say"),
        ("02/01/2023,income_tax,,ILS,100,,", "'through' must say"),
        ("02/01/2023,income_tax_refund,,ILS,100,,", "'through' must say"),
        ("02/01/2023,income_tax,owner,ILS,-100,,", "must be positive"),
        ("02/01/2023,withdrawal,owner,ILS,100,,", "only goes through the manager"),
        ("02/01/2023,withdrawal,bank,ILS,100,,", "'through' must say"),
        ("02/01/2023,purchase_costs,manager,ILS,100,,", "only goes through the owner"),
        ("02/01/2023,buy,owner,ILS,100,,", "unknown action 'buy' for a property"),
        ("02/01/2023,rent,owner,ILS,,,", "a rent row needs an amount"),
        ("02/01/2023,rent,owner,ILS,-5,,", "row"),
        ("02/01/2023,rent,owner,XX,5,,", "3-letter code"),
        (",rent,owner,ILS,5,,", "no date"),
        ("02/01/2025,rent,owner,ILS,5,,", "outside the 'covers' dates"),
        (",,,,,,", "no movements"),
    ],
)
def test_a_row_that_cannot_be_read_says_why(row: str, said: str) -> None:
    with pytest.raises(ParseError, match=said):
        parsed(row)


@pytest.mark.parametrize(
    ("head", "said"),
    [
        ("kind,correction", "no official reports to correct"),
        ("institution,otsar", "not both"),
    ],
)
def test_a_propertys_file_is_no_other_accounts(head: str, said: str) -> None:
    with pytest.raises(ParseError, match=said):
        parsed("02/01/2023,rent,owner,ILS,100,,", head=head)


def test_the_header_must_name_the_property_and_its_columns() -> None:
    row = "02/01/2023,rent,owner,ILS,100,,"
    with pytest.raises(ParseError, match="must give the property's name"):
        parsed(row, home="")
    data = rows_file(row)
    with pytest.raises(ParseError, match=r"missing column\(s\): through"):
        parse_file(ReportFile("h.csv", data.replace(b",through,", b",note2,")), [])
    data = data.replace(b",source,note", b",price,note").replace(b"100,,", b"100,7,")
    with pytest.raises(ParseError, match="a property's row has no price"):
        parse_file(ReportFile("h.csv", data), [])


# --- which property, and what the preview checks ---------------------------------------------


def test_a_file_finds_its_property_or_asks(client: TestClient) -> None:
    row = "02/01/2024,rent,owner,ILS,100,,"
    [none] = upload(client, **{"a.csv": rows_file(row)}).values()
    assert none["error"]["code"] == "property_not_added"
    home = add(client, name="Home")["account_id"]
    other = add(client, name="Other")["account_id"]
    found = staged(upload(client, **{"b.csv": rows_file(row, home="  HOME ")})["b.csv"])
    assert found["account_id"] == home and found["preview"]["ready"]

    asked = staged(upload(client, **{"c.csv": rows_file(row, home="Flat")})["c.csv"])
    q = asked["preview"]["account_question"]
    assert (q["decision"], q["may_create"], q["needs_kind"]) == ("choose", False, False)
    assert {c["account_id"] for c in q["candidates"]} == {home, other}
    url = f"/api/imports/{asked['id']}"
    refused = client.patch(url, json={"new_account": {"display_name": "Flat"}})
    error(refused, 409, "property_not_added")
    chosen = client.patch(url, json={"account_id": other})
    assert chosen.status_code == 200 and chosen.json()["preview"]["ready"]


def test_a_file_is_never_taken_for_another_property(client: TestClient) -> None:
    """Two flats can have the same rent on the same days: only the name says which one it is."""
    rents = [f"01/{month:02}/2023,rent,manager,ILS,4000,," for month in range(1, 7)]
    flat = add(client, name="Flat A")["account_id"]
    other = add(client, name="Flat B")["account_id"]
    save(client, *rents, home="Flat A")
    misspelled = rows_file(*rents, "02/06/2023,improvement,owner,ILS,50000,,", home="Flat-B")
    asked = staged(upload(client, **{"b.csv": misspelled})["b.csv"])
    assert asked["account_id"] is None and not asked["preview"]["ready"]
    assert asked["preview"]["account_question"]["decision"] == "choose"

    renamed = client.patch(f"/api/accounts/{other}", json={"display_name": "Flat A"})
    assert renamed.status_code == 200
    asked = staged(upload(client, **{"c.csv": rows_file(rents[0], home="Flat A")})["c.csv"])
    assert asked["account_id"] is None
    assert {c["account_id"] for c in asked["preview"]["account_question"]["candidates"]} == {
        flat, other}  # fmt: skip


def test_a_file_that_waits_for_a_deleted_property_asks_again(client: TestClient) -> None:
    home = add(client)["account_id"]
    other = add(client, name="Other")["account_id"]
    row = "02/01/2023,rent,owner,ILS,100,,"
    gone = staged(upload(client, **{"a.csv": rows_file(row)})["a.csv"])
    assert client.delete(f"/api/imports/{gone['id']}").status_code == 204
    waits = staged(upload(client, **{"b.csv": rows_file(row, row)})["b.csv"])
    assert waits["account_id"] == home
    deleted = client.delete(f"/api/properties/{home}")
    assert deleted.status_code == 204, deleted.text
    [left] = client.get("/api/imports/pending").json()["imports"]
    assert left["account_id"] is None
    chosen = client.patch(f"/api/imports/{waits['id']}", json={"account_id": other})
    assert chosen.json()["preview"]["ready"]
    assert commit(client, waits["id"]).status_code == 200


def raw_files() -> list[str]:
    return raw_store(get_settings()).list()


@pytest.mark.postgres
def test_a_property_is_deleted_with_its_rows_and_files(client: TestClient) -> None:
    home = add(client)["account_id"]
    kept = add(client, name="Other")["account_id"]
    save(client, "02/01/2023,rent,owner,ILS,60000,,", home="Other")
    others = raw_files()
    before = (get_rows(client), get(client, "returns", end="2024-12-31", account_id=str(kept)))
    save(client, "02/01/2023,rent,manager,ILS,100,,", covers="01/01/2023,31/12/2023")
    save(client, "02/01/2024,repair,manager,ILS,30,,", covers="01/01/2024,31/12/2024")
    dropped = rows_file("03/01/2024,rent,owner,ILS,1,,")
    dropped_id = staged(upload(client, **{"d.csv": dropped})["d.csv"])["id"]
    assert client.delete(f"/api/imports/{dropped_id}").status_code == 204
    assert len(raw_files()) == len(others) + 3

    url = f"/api/properties/{home}"
    error(client.delete(url), 409, "has_rows")
    other = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    theirs = client.delete(f"{url}?rows=2", headers={"X-Tik-Portfolio": str(other)})
    error(theirs, 404, "property_not_found")
    client.headers["X-Tik-Portfolio"] = "1"
    assert len(raw_files()) == len(others) + 3
    gone = client.delete(f"{url}?rows=2")
    assert gone.status_code == 204, gone.text

    assert [p["account_id"] for p in client.get("/api/properties").json()] == [kept]
    after = (get_rows(client), get(client, "returns", end="2024-12-31", account_id=str(kept)))
    assert after == before
    assert raw_files() == others
    assert len(client.get("/api/imports").json()) == 1
    assert main(["rebuild", "--yes"]) == 0
    assert len(get_rows(client)) == 1


@pytest.mark.sqlite_only
def test_a_backup_is_taken_before_recorded_rows_are_deleted(client: TestClient) -> None:
    backups = get_settings().backups_dir
    assert client.delete(f"/api/properties/{add(client)['account_id']}").status_code == 204
    assert list(backups.glob("tik-delete-*.db")) == []  # nothing was recorded
    typed = add(client, costs=[{"amount": "5"}])["account_id"]
    assert client.delete(f"/api/properties/{typed}").status_code == 204
    assert list(backups.glob("tik-delete-*.db")) == []  # typed in the form: no file was saved
    home = add(client)["account_id"]
    save(client, "02/01/2023,rent,owner,ILS,100,,")
    assert client.delete(f"/api/properties/{home}?rows=1").status_code == 204
    [backup] = backups.glob("tik-delete-*.db")
    with closing(sqlite3.connect(backup)) as old:
        assert old.execute("select count(*) from transactions").fetchone() == (1,)


def test_a_raw_file_that_cannot_be_deleted_keeps_no_other(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    home = add(client)["account_id"]
    save(client, "02/01/2023,rent,owner,ILS,1,,", covers="01/01/2023,31/12/2023")
    save(client, "02/01/2024,rent,owner,ILS,2,,", covers="01/01/2024,31/12/2024")
    stuck, _ = raw_files()
    real = RawStore.delete

    def failing(store: RawStore, key: str) -> None:
        if key == stuck:
            raise OSError("busy")
        real(store, key)

    monkeypatch.setattr(RawStore, "delete", failing)
    assert client.delete(f"/api/properties/{home}?rows=2").status_code == 204
    assert raw_files() == [stuck]
    assert "raw file (OSError)" in caplog.text


def test_rows_saved_while_the_deletion_waited_are_counted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = add(client)["account_id"]
    real = access.lock_portfolio

    def saved_first(session: Session, portfolio: Portfolio) -> None:
        monkeypatch.setattr("tik.api.routes.properties.lock_portfolio", real)
        session.rollback()  # the request only waits here: it holds nothing yet
        save(client, "02/01/2023,rent,owner,ILS,100,,")
        real(session, portfolio)

    monkeypatch.setattr("tik.api.routes.properties.lock_portfolio", saved_first)
    error(client.delete(f"/api/properties/{home}"), 409, "has_rows")
    assert len(get_rows(client)) == 1


def test_a_file_another_portfolio_has_too_is_kept(client: TestClient) -> None:
    home = add(client)["account_id"]
    row = "02/01/2023,rent,owner,ILS,100,,"
    save(client, row)
    noa = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    client.headers["X-Tik-Portfolio"] = str(noa)
    add(client)
    save(client, row)
    del client.headers["X-Tik-Portfolio"]
    [shared] = raw_files()
    dana = {"X-Tik-Portfolio": "1"}
    assert client.delete(f"/api/properties/{home}?rows=1", headers=dana).status_code == 204
    assert raw_files() == [shared]


@pytest.mark.parametrize("moved_first", [False, True])
def test_a_file_waiting_to_be_read_again_outlives_the_one_it_refreshed(
    client: TestClient, moved_first: bool
) -> None:
    """A saved file that tik now reads differently, uploaded again: with the property gone it can
    still be saved, on another, whether it was moved there before or after."""
    home = add(client)["account_id"]
    row = "02/01/2023,rent,owner,ILS,100,,"
    first = save(client, row)
    with database(client).sessions() as session:
        session.execute(update(Transaction).values(amount_ccy=D(90), amount_ils=D(90)))
        session.commit()
    again = staged(upload(client, **{"home.csv": rows_file(row)})["home.csv"])
    with database(client).sessions() as session:
        waiting = session.get_one(Import, again["id"]).summary_json or {}
        assert waiting["refreshes"] == first["id"]
    other = add(client, name="Other")["account_id"]
    move = partial(client.patch, f"/api/imports/{again['id']}", json={"account_id": other})
    if moved_first:
        assert move().status_code == 200
    assert client.delete(f"/api/properties/{home}?rows=1").status_code == 204
    if not moved_first:
        assert move().status_code == 200
    done = commit(client, again["id"])
    assert done.status_code == 200, done.text
    assert [r["account_id"] for r in get_rows(client)] == [other]


def test_the_preview_shows_a_row_that_now_goes_another_way(client: TestClient) -> None:
    """The same rent, straight to the owner instead of through the manager: another flow."""
    home = add(client, first_value=BOUGHT)["account_id"]
    value(client, home, "2024-12-31", "1150000")
    save(client, "01/01/2024,rent,manager,ILS,60000,,")
    held = rate(client)  # still with the manager at the end
    data = rows_file("01/01/2024,rent,owner,ILS,60000,,")
    imp = staged(upload(client, **{"again.csv": data})["again.csv"])
    assert imp["preview"]["diff"]["changed"] == 1
    [row] = imp["preview"]["diff"]["changed_rows"]
    assert (row["old"]["outside_cash"], row["new"]["outside_cash"]) == (False, True)
    assert row["old"] | {"outside_cash": True} == row["new"]  # nothing else tells them apart
    assert commit(client, imp["id"], confirm_removals=True).status_code == 200
    # 1,000,000 x (1 + r)^2 = 60,000 x (1 + r) + 1,150,000, against 1,210,000 at the end: 10%.
    assert held == pytest.approx(0.1, abs=1e-6)
    paid = rate(client)
    assert 1000000 * (1 + paid) ** 2 == pytest.approx(60000 * (1 + paid) + 1150000, abs=1)


def test_the_preview_refuses_rows_that_would_not_count(client: TestClient) -> None:
    add(client)
    rows = ("02/01/2022,rent,owner,ILS,100,,", "02/01/2023,rent,owner,USD,100,,")
    data = rows_file(*rows, covers="01/01/2022,31/12/2023")
    imp = staged(upload(client, **{"home.csv": data})["home.csv"])
    codes = {n["code"]: n["params"] for n in imp["preview"]["conflicts"]}
    assert codes["property_rows_early"] == {"start": "2023-01-01", "rows": "7"}
    assert codes["property_currency"] == {"currency": "ILS", "rows": "8"}
    assert commit(client, imp["id"]).status_code == 409


def test_a_payout_of_more_than_came_in_is_said(client: TestClient) -> None:
    add(client)
    save(client, "02/01/2023,rent,manager,ILS,100,,", covers="01/01/2023,31/12/2023")
    data = rows_file("02/01/2024,withdrawal,manager,ILS,130,,", "03/01/2024,repair,owner,ILS,9,,",
                     covers="01/01/2024,31/12/2024")  # fmt: skip
    imp = staged(upload(client, **{"home.csv": data})["home.csv"])
    [owed] = [n for n in imp["preview"]["warnings"] if n["code"] == "property_cash_negative"]
    assert (owed["params"]["day"], D(owed["params"]["amount"])) == ("2024-01-02", 30)
    assert imp["preview"]["ready"]


def test_costs_that_replace_the_typed_ones_are_said(client: TestClient) -> None:
    """Only while the typed ones count: not once a saved row states the costs."""

    def said(*rows: str, home: str = "Home", covers: str = YEARS) -> list[dict[str, Any]]:
        data = rows_file(*rows, home=home, covers=covers)
        imp = staged(upload(client, **{f"{home}.csv": data})[f"{home}.csv"])
        assert client.delete(f"/api/imports/{imp['id']}").status_code == 204
        return [n for n in imp["preview"]["warnings"] if n["code"] == "property_costs_replaced"]

    add(client, first_value=BOUGHT, costs=[{"amount": "50000"}])
    add(client, name="Untyped", first_value=BOUGHT)
    lawyer = "01/01/2023,purchase_costs,owner,ILS,8000,lawyer,"
    agent = "02/01/2023,purchase_costs,owner,ILS,1500.50,agent,"
    [note] = said(lawyer, agent)
    params = note["params"]
    assert (D(params["amount"]), D(params["typed_amount"])) == (D("9500.50"), 50000)
    assert params["currency"] == "ILS"
    assert "9,500.50 ILS" in note["text"] and "50,000.00 ILS" in note["text"]
    assert said("01/02/2023,rent,owner,ILS,100,,") == []
    assert said(lawyer, home="Untyped") == []
    assert said(lawyer.replace("ILS", "USD")) == []  # can't be saved, which a conflict says

    save(client, lawyer, covers="01/01/2023,01/01/2023")
    assert said(agent, covers="02/01/2023,31/12/2023") == []


def test_a_waiting_file_follows_the_typed_costs(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The worker would recompute the previews in the background: here the test does, in its turn.
    monkeypatch.setattr("tik.api.routes.properties.kick_if_work", lambda *_a: None)
    home = add(client, first_value=BOUGHT)["account_id"]
    data = rows_file("01/01/2023,purchase_costs,owner,ILS,8000,lawyer,")
    waits = staged(upload(client, **{"h.csv": data})["h.csv"])["id"]

    def typed() -> list[D]:
        skipped: set[int] = set()
        while refresh_due(database(client), get_settings(), skipped):
            pass
        assert not skipped
        warnings = client.get(f"/api/imports/{waits}").json()["preview"]["warnings"]
        return [D(n["params"]["typed_amount"]) for n in warnings
                if n["code"] == "property_costs_replaced"]  # fmt: skip

    assert typed() == []
    for costs, said in (("50000", [D(50000)]), ("60000", [D(60000)]), (None, [])):
        changed = client.patch(
            f"/api/properties/{home}", json={"costs": [] if costs is None else [{"amount": costs}]}
        )
        assert changed.status_code == 200, changed.text
        assert typed() == said


def test_a_file_again_replaces_its_period(client: TestClient) -> None:
    home = add(client)["account_id"]
    rows = ("02/01/2023,rent,owner,ILS,100,,", "02/02/2023,rent,owner,ILS,100,,")
    save(client, *rows)
    data = rows_file(rows[0], "02/02/2023,rent,owner,ILS,110,,", "03/03/2023,repair,owner,ILS,7,,")
    again = staged(upload(client, **{"h.csv": data})["h.csv"])
    assert commit(client, again["id"], confirm_removals=True).status_code == 200
    listed = get_rows(client, account_id=str(home))
    assert sorted(D(r["amount_ccy"]) for r in listed) == [-7, 100, 110]


def test_a_rebuild_reads_the_files_again(client: TestClient) -> None:
    add(client)
    save(client, "02/01/2023,rent,owner,ILS,100,,", "02/02/2023,improvement,manager,ILS,30,,")
    shown = ("property_item", "type", "amount_ccy", "external", "account_id", "raw_description")
    before = [{k: r[k] for k in shown} for r in get_rows(client)]
    assert main(["rebuild", "--yes"]) == 0
    assert [{k: r[k] for k in shown} for r in get_rows(client)] == before != []


def test_a_property_cannot_start_after_its_rows(client: TestClient) -> None:
    home = add(client)
    url = f"/api/properties/{home['account_id']}/values"
    value(client, home["account_id"], "2023-06-01", "1000000")
    save(client, "02/02/2023,rent,owner,ILS,100,,")
    first = f"{url}/{home['values'][0]['id']}"
    late = {"date": "2023-03-01", "amount": "1000000", "kind": "purchase"}
    error(client.put(first, json=late), 409, "rows_before")
    error(client.delete(first), 409, "rows_before")
    assert client.put(first, json=late | {"date": "2023-02-02"}).status_code == 200


# --- the figures -----------------------------------------------------------------------------

BOUGHT = {"date": "2023-01-01", "amount": "1000000", "kind": "purchase"}


def rate(client: TestClient, **params: str) -> float:
    found = get(client, "returns", end="2024-12-31", **params)
    [row] = found["all_time"]
    return float(row["mwr"]["rate"])


def test_rent_and_costs_paid_directly_make_the_return(client: TestClient) -> None:
    """1,000,000 and 50,000 of costs go in; 365 days later 100,000 of rent less a 40,000 repair
    come out; after 365 more it is worth 1,204,500. At 10% a year:
    1,050,000 x 1.21 = 1,270,500 = 60,000 x 1.1 + 1,204,500."""
    home = add(client, first_value=BOUGHT)["account_id"]
    value(client, home, "2024-12-31", "1204500")
    save(
        client,
        "01/01/2023,purchase_costs,owner,ILS,50000,lawyer,",
        "01/01/2024,rent,owner,ILS,100000,,",
        "01/01/2024,repair,owner,ILS,40000,,",
    )
    assert rate(client) == pytest.approx(0.1, abs=1e-6)
    summary = get(client, "summary", end="2024-12-31")["total"]
    assert summary["value"] == "1204500.00"
    assert summary["nominal"]["rate"] == pytest.approx(0.1, abs=1e-6)


def test_rent_a_manager_holds_counts_until_it_is_paid_out(client: TestClient) -> None:
    """In: 1,000,000, 40,000 of costs and 10,000 sent to the manager. The manager collects 100,000,
    keeps 8,000, pays 60,000 out after 365 days and holds 42,000 at the end, beside a property
    worth 1,162,500: the same flows and end as above, so 10% a year."""
    home = add(client, first_value=BOUGHT)["account_id"]
    value(client, home, "2024-12-31", "1162500")
    save(
        client,
        "01/01/2023,purchase_costs,,ILS,40000,,",
        "01/01/2023,deposit,,ILS,10000,,",
        "01/07/2023,rent,manager,ILS,100000,,",
        "01/07/2023,management_fee,manager,ILS,8000,,",
        "01/01/2024,withdrawal,,ILS,60000,,",
    )
    assert rate(client) == pytest.approx(0.1, abs=1e-6)
    for day, held in (("2023-06-30", 10000), ("2023-12-31", 102000), ("2024-01-01", 42000)):
        found = get(client, "allocation", day=day)
        assert D(found["total"]) == 1000000 + held
        assert {h["is_property"]: D(h["value"]) for h in found["holdings"]} == {
            True: 1000000, False: held}  # fmt: skip
        assert {c["key"]: D(c["value"]) for c in found["by_class"]} == {
            "real_estate": 1000000, "cash": held}  # fmt: skip


def test_an_improvement_raises_the_value_by_what_it_cost(client: TestClient) -> None:
    """Nothing is gained by it, whoever paid: the owner's own money is put in, a manager's was
    already counted."""
    home = add(client, first_value=BOUGHT)["account_id"]
    save(
        client,
        "01/02/2023,deposit,,ILS,30000,,",
        "01/06/2023,improvement,owner,ILS,20000,,",
        "01/09/2023,improvement,manager,ILS,12000,,",
    )
    for day, total, worth in (("2023-05-31", 1030000, 1000000), ("2023-06-01", 1050000, 1020000),
                              ("2023-09-01", 1050000, 1032000)):  # fmt: skip
        found = get(client, "allocation", day=day)
        assert D(found["total"]) == total
        assert [D(h["value"]) for h in found["holdings"] if h["is_property"]] == [worth]
    assert rate(client) == pytest.approx(0, abs=1e-6)
    year = get(client, "summary", end="2023-12-31")["total"]["this_year"]
    assert (D(year["deposits"]), D(year["gain"])) == (1050000, 0)
    [own] = client.get("/api/properties").json()
    assert own["account_id"] == home and D(own["estimate"]["value"]) == 1032000
    [cost] = get(client, "costs", end="2023-12-31")["totals"]
    assert D(cost["total"]) == 0 and cost["property_costs_by_item"] == []


def test_the_return_before_costs_adds_them_back(client: TestClient) -> None:
    """100,000 of rent instead of 60,000: 1,050,000 x 1.21 = 100,000 x 1.1 + 1,160,500. The costs of
    buying are no running cost, so they stay."""
    home = add(client, first_value=BOUGHT)["account_id"]
    value(client, home, "2024-12-31", "1160500")
    save(
        client,
        "01/01/2023,purchase_costs,owner,ILS,50000,,",
        "01/01/2024,rent,owner,ILS,100000,,",
        "01/01/2024,insurance,owner,ILS,40000,,",
    )
    assert rate(client) < 0.09
    assert rate(client, view="gross_of_fees") == pytest.approx(0.1, abs=1e-6)


def test_a_manager_who_is_owed_lowers_the_value(client: TestClient) -> None:
    add(client, first_value=BOUGHT)
    save(client, "01/06/2023,repair,manager,ILS,3000,,")
    found = get(client, "allocation", day="2023-12-31")
    assert D(found["total"]) == 997000
    assert sorted(D(h["value"]) for h in found["holdings"]) == [-3000, 1000000]
    year = get(client, "summary", end="2023-12-31")["total"]["this_year"]
    assert (D(year["deposits"]), D(year["gain"])) == (1000000, -3000)


def test_a_home_lived_in_has_costs_and_no_return(client: TestClient) -> None:
    add(client, occupancy="lived_in", first_value=BOUGHT)
    save(client, "01/06/2023,insurance,owner,ILS,900,,")
    summary = get(client, "summary", end="2023-12-31")["total"]
    assert D(summary["value"]) == 1000000 and summary["nominal"]["rate"] is None
    [cost] = get(client, "costs", end="2023-12-31")["totals"]
    assert D(cost["property_costs"]) == 900


def test_a_property_abroad_counts_at_each_days_rate(client: TestClient) -> None:
    """200,000 dollars at 3.5; 10,000 of rent at 3.6 held by the manager until it is paid out at
    3.8; 200,000 and the 2,000 still held at 4."""
    with database(client).sessions() as session:
        for day, at in (("2023-01-01", "3.5"), ("2023-06-01", "3.6"), ("2023-12-01", "3.8"),
                        ("2023-12-31", "4")):  # fmt: skip
            session.add(FxRate(date=date.fromisoformat(day), currency="USD", rate_to_ils=D(at),
                               source=FxSource.BOI))  # fmt: skip
        session.commit()
    add(client, country="US", first_value=BOUGHT | {"amount": "200000"})
    save(client, "01/06/2023,rent,manager,USD,10000,,", "01/12/2023,withdrawal,,USD,8000,,")
    total = get(client, "summary", end="2023-12-31")["total"]
    assert D(total["value"]) == 202000 * 4
    year = total["this_year"]
    assert D(year["deposits"]) == 200000 * D("3.5") - 8000 * D("3.8")
    assert D(year["gain"]) == D(total["value"]) - D(year["deposits"])


def test_costs_by_what_they_were(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    add(client, first_value=BOUGHT)
    save(
        client,
        "01/01/2023,purchase_costs,owner,ILS,50000,,",
        "01/01/2023,rent,manager,ILS,4000,,",
        "01/01/2023,management_fee,manager,ILS,320,,",
        "01/02/2023,management_fee,manager,ILS,330,,",
        "01/03/2023,insurance,owner,ILS,900,,",
        "01/03/2024,property_tax,owner,ILS,70,,",
        "01/04/2024,improvement,owner,ILS,9000,,",
    )
    found = get(client, "costs", end="2024-12-31")
    years = {t["year"]: t for t in found["totals"]}
    said = {y: {c["item"]: D(c["amount"]) for c in t["property_costs_by_item"]}
            for y, t in years.items()}  # fmt: skip
    assert said == {2023: {"management_fee": 650, "insurance": 900}, 2024: {"property_tax": 70}}
    for year, total in ((2023, 1550), (2024, 70)):
        assert D(years[year]["property_costs"]) == D(years[year]["total"]) == total
        assert D(years[year]["account_fees"]) == 0
    assert main(["report", "--portfolio", "Dana", "--costs", "--end", "31/12/2024"]) == 0
    assert "property costs 1,550.00 (management fee 650.00, insurance 900.00)" in (
        capsys.readouterr().out
    )


# --- the transactions page -------------------------------------------------------------------


def get_rows(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    found = client.get("/api/transactions", params=params)
    assert found.status_code == 200, found.text
    rows: list[dict[str, Any]] = found.json()["items"]
    return rows


@pytest.mark.postgres
def test_the_rows_are_listed_by_what_they_are(client: TestClient) -> None:
    assert add(client)["account_id"] and client.get("/api/accounts").json()[0][
        "has_transactions"] is False  # fmt: skip
    save(
        client,
        "01/02/2023,rent,owner,ILS,4000,,",
        "02/02/2023,rent,manager,ILS,500,,",
        "03/02/2023,repair,owner,ILS,70,,",
        "04/02/2023,management_fee,manager,ILS,40,,",
        "05/02/2023,withdrawal,,ILS,460,,",
    )
    assert client.get("/api/accounts").json()[0]["has_transactions"] is True
    assert {r["property_item"] for r in get_rows(client)} == {
        "rent", "repair", "management_fee", "withdrawal"}  # fmt: skip
    assert get_rows(client, type="DIVIDEND") == []  # rent is no dividend
    assert len(get_rows(client, property_item="rent")) == 2
    assert len(get_rows(client, property_item=["rent", "repair"])) == 3
    # What crossed the boundary: straight to or from the owner, and the payout.
    crossed = {D(r["amount_ccy"]) for r in get_rows(client, external="true")}
    assert crossed == {4000, -70, -460}
