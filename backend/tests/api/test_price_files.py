"""A Maya price file through the Data page's upload: preview, commit by key, the checks, and the
Data Health suggestion."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.config import get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    CurrencySource,
    ImportStatus,
    Institution,
    PriceSource,
    PriceUnit,
    SecurityKind,
    TransactionType,
)
from tik.db.models import Account, ErrorLog, HoldingsSnapshot, Import, Price, PriceFile, Security
from tik.db.session import sqlite_path
from tik.ingest.raw_store import raw_store, sha256_hex
from tik.marketdata import maya

from ..analytics.helpers import Book
from ..synthetic import make_synthetic as ms
from .test_routes import database, error
from .uploads import settled

pytestmark = pytest.mark.stored_figures  # checked on Postgres (old#541, old#557)

FILE = ms.maya_prices_csv()


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def hold(session: Session, portfolio_id: int, sec: Security, price: str | None = None,
         as_of: date = date(2024, 1, 1)) -> None:  # fmt: skip
    """The portfolio holds the security: a holdings report row in an account of theirs."""
    account = Account(portfolio_id=portfolio_id, institution=Institution.SPARK, display_name="A",
                      account_kind=AccountKind.HISHTALMUT, cash_model=CashModel.INSIDE,
                      base_currency="ILS")  # fmt: skip
    session.add(account)
    session.flush()
    imp = Import(portfolio_id=portfolio_id, account_id=account.id, file_name="x",
                 file_sha256=f"{portfolio_id}{as_of:%Y%m%d}" + "0" * 55, raw_path="x",
                 imported_at=datetime(2025, 1, 1, tzinfo=UTC),
                 status=ImportStatus.COMMITTED)  # fmt: skip
    session.add(imp)
    session.flush()
    session.add(HoldingsSnapshot(account_id=account.id, import_id=imp.id, as_of=as_of,
                                 security_id=sec.id, quantity=D(1),
                                 price=None if price is None else D(price)))  # fmt: skip
    session.flush()


def add_fund(client: TestClient, portfolio_id: int = 1) -> int:
    """A fund the portfolio (the first, Dana) holds."""
    with database(client).sessions() as session:
        sec = Security(tase_number=ms.MAYA_FUND, name="Maya fund", currency="ILS",
                       price_unit=PriceUnit.AGOROT, kind=SecurityKind.MUTUAL_FUND)  # fmt: skip
        session.add(sec)
        session.flush()
        hold(session, portfolio_id, sec)
        session.commit()
        return sec.id


def upload(client: TestClient, data: bytes = FILE, name: str = "prices.csv",
           portfolio: int | None = None) -> dict[str, Any]:  # fmt: skip
    headers = {"X-Tik-Portfolio": str(portfolio)} if portfolio else {}
    resp = client.post("/api/imports", files=[("files", (name, data))], headers=headers)
    assert resp.status_code == 201, resp.text
    (result,) = resp.json()
    assert isinstance(result, dict)
    return result


def stored_days(client: TestClient, sec_id: int) -> int:
    with database(client).sessions() as session:
        return len(session.scalars(select(Price).where(
            Price.security_id == sec_id, Price.source == PriceSource.MAYA_FILE)).all())  # fmt: skip


@pytest.mark.postgres
def test_upload_previews_and_commit_stores(client: TestClient) -> None:
    sec_id = add_fund(client)
    result = upload(client)
    assert result["kind"] == "prices" and result["staged"] is None and result["error"] is None
    p = result["prices"]
    assert p["key"] == sha256_hex(FILE) and p["security_id"] == sec_id
    assert (p["name"], p["tase_number"], p["first"], p["last"]) == (
        "Maya fund",
        ms.MAYA_FUND,
        "2024-03-01",
        "2024-03-14",
    )
    assert (p["rows"], p["new_days"], p["already_stored"], p["agreeing_days"]) == (10, 10, 0, 0)
    assert p["mismatches"] == 0 and p["first_mismatch"] is None
    assert stored_days(client, sec_id) == 0  # a preview writes no prices
    committed = client.post(f"/api/imports/prices/{p['key']}/commit")
    assert committed.status_code == 200 and committed.json()["new_days"] == 10
    assert committed.json()["estimated_replaced"] == 0 and committed.json()["estimated_left"] == 0
    assert stored_days(client, sec_id) == 10
    if sqlite_path(get_settings().db_url) is not None:  # only a SQLite file is backed up
        backups = list(get_settings().backups_dir.glob("tik-maya-*.db"))
        assert len(backups) == 1  # taken before the days were stored
    with database(client).sessions() as session:
        (ledger,) = session.scalars(select(PriceFile)).all()
        assert (ledger.sha256, ledger.portfolio_id, ledger.security_id) == (p["key"], 1, sec_id)
    again = upload(client)["prices"]  # the same file: nothing new
    assert (again["new_days"], again["already_stored"]) == (0, 10)
    assert client.post(f"/api/imports/prices/{p['key']}/commit").json()["new_days"] == 0
    assert stored_days(client, sec_id) == 10


def test_a_fee_that_is_not_a_number_warns_and_keeps_the_prices(client: TestClient) -> None:
    sec_id = add_fund(client)
    bad = FILE.replace(b",0.25,", b",abc,", 1)
    assert bad != FILE
    p = upload(client, bad)["prices"]
    (warning,) = p["warnings"]
    assert warning["code"] == "price_file_fees_skipped"
    assert warning["params"]["security_id"] == sec_id and warning["params"]["line"] >= 2
    committed = client.post(f"/api/imports/prices/{p['key']}/commit").json()
    assert committed["new_days"] == 10 and committed["warnings"][0]["code"] == warning["code"]
    assert stored_days(client, sec_id) == 10
    assert upload(client)["prices"]["warnings"] == []


def test_uploading_the_same_price_file_again_restores_a_missing_raw_copy(
    client: TestClient,
) -> None:
    add_fund(client)
    key = upload(client)["prices"]["key"]
    client.post(f"/api/imports/prices/{key}/commit")
    copy = get_settings().raw_store / f"{key}{maya.RAW_SUFFIX}"
    copy.unlink()
    assert upload(client)["prices"]["key"] == key
    assert copy.read_bytes() == FILE


def test_a_report_in_the_same_upload_is_unaffected(client: TestClient) -> None:
    add_fund(client)
    resp = client.post("/api/imports", files=[("files", ("junk.csv", b"a,b\n1,2\n")),
                                              ("files", ("prices.csv", FILE))])  # fmt: skip
    junk, prices = settled(client, resp.json()).values()
    assert junk["kind"] == "report" and junk["error"]["code"] == "unrecognized_file"
    assert prices["kind"] == "prices" and prices["prices"]["rows"] == 10


def test_unusable_files_say_why(client: TestClient) -> None:
    unknown = upload(client)  # no fund with the number yet
    assert unknown["kind"] == "prices" and unknown["prices"] is None
    assert unknown["error"]["code"] == "maya_unknown_fund"
    add_fund(client)
    broken = upload(client, FILE.replace(b"14.03.2024", b"99.03.2024"))
    assert broken["error"]["code"] == "maya_invalid" and "bad date" in broken["error"]["message"]
    assert broken["error"]["details"] == {"reason": "date", "line": 2}  # newest day first


def test_a_mismatch_is_shown_and_refused(client: TestClient) -> None:
    sec_id = add_fund(client)
    with database(client).sessions() as session:
        session.add(Price(security_id=sec_id, date=date(2024, 3, 4), source=PriceSource.FUNDER,
                          close=D("5000"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
        session.commit()
    p = upload(client)["prices"]
    assert p["mismatches"] == 1
    assert p["first_mismatch"] == {"day": "2024-03-04", "file_price": "10001.37",
                                   "stored_price": "5000", "stored_unit": "agorot",
                                   "source": "funder"}  # fmt: skip
    error(client.post(f"/api/imports/prices/{p['key']}/commit"), 404, "price_file_not_found")
    assert stored_days(client, sec_id) == 0


def test_commit_checks_again_and_needs_a_known_key(client: TestClient) -> None:
    sec_id = add_fund(client)
    key = upload(client)["prices"]["key"]
    with database(client).sessions() as session:  # a price arrives between preview and commit
        session.add(Price(security_id=sec_id, date=date(2024, 3, 4), source=PriceSource.YFINANCE,
                          close=D("5000"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
        session.commit()
    error(client.post(f"/api/imports/prices/{key}/commit"), 409, "price_file_refused")
    assert stored_days(client, sec_id) == 0
    error(client.post("/api/imports/prices/nope/commit"), 404, "price_file_not_found")
    error(client.post(f"/api/imports/prices/{'0' * 64}/commit"), 404, "price_file_not_found")


def test_data_health_suggests_the_fund_and_the_upload_ends_it() -> None:
    with TestClient(create_app()) as client:
        check_data_health(client)


def check_data_health(client: TestClient) -> None:
    client.get("/api/portfolios")  # opens the database; the book's portfolio is the only one
    with database(client).sessions() as session:
        book = Book(session)
        sec = Security(tase_number=ms.MAYA_FUND, name="Maya fund", currency="ILS",
                       price_unit=PriceUnit.AGOROT, kind=SecurityKind.MUTUAL_FUND)  # fmt: skip
        session.add(sec)
        session.flush()
        for day, close in ((date(2024, 1, 5), "10000"), (date(2024, 6, 5), "11000")):
            session.add(Price(security_id=sec.id, date=day, source=PriceSource.FUNDER,
                              close=D(close), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
        book.add(book.account, sec, date(2024, 1, 10), TransactionType.BUY, "10", "-1000")
        book.add(book.account, sec, date(2024, 3, 20), TransactionType.SELL, "-10", "1050")
        session.commit()
        sec_id = sec.id
    (gap,) = client.get("/api/health/prices").json()
    assert gap == {"security_id": sec_id, "name": "Maya fund", "tase_number": ms.MAYA_FUND,
                   "days": 65, "first": "2024-01-16", "last": "2024-03-20",
                   "range_start": "2024-01-09", "range_end": "2024-03-27",
                   "site": "maya",
                   "url": maya.maya_history_url(ms.MAYA_FUND, date(2024, 1, 9),
                                                date(2024, 3, 27)),
                   "money_market": False, "missing": 0, "missing_first": None,
                   "missing_last": None, "cuts": []}  # fmt: skip
    days = [date.fromordinal(date(2024, 1, 9).toordinal() + i) for i in range(75)]
    data = ms.maya_prices_csv(prices={d: D("10100") + i for i, d in enumerate(days)})
    key = upload(client, data)["prices"]["key"]
    assert client.post(f"/api/imports/prices/{key}/commit").status_code == 200
    assert client.get("/api/health/prices").json() == []


def test_a_fund_only_another_portfolio_holds_is_unknown_and_private(client: TestClient) -> None:
    client.post("/api/portfolios", json={"name": "Noa"})
    sec_id = add_fund(client, portfolio_id=2)  # held by Noa only
    with database(client).sessions() as session:  # Noa's own report price disagrees
        hold(session, 2, session.get_one(Security, sec_id), "5", date(2024, 3, 5))
        session.commit()
    dana = upload(client, portfolio=1)
    assert dana["prices"] is None and dana["error"]["code"] == "maya_unknown_fund"
    nobody = upload(client, ms.maya_prices_csv(fund="1234567"), portfolio=1)
    assert nobody["error"]["code"] == "maya_unknown_fund"
    assert nobody["error"]["details"] == dana["error"]["details"]
    assert dana["error"]["message"].replace("7654321", "N") == nobody["error"]["message"].replace(
        "1234567", "N"
    )
    # Noa sees her own report's price in the mismatch and can't save the file.
    mine = upload(client, portfolio=2)["prices"]
    assert mine["mismatches"] == 1 and mine["first_mismatch"]["source"] == "holdings_report"
    # Dana learns nothing from the key, and can't store prices for a fund she doesn't hold.
    ok = ms.maya_prices_csv(prices={d: D("10000") for d in ms.MAYA_DAYS if d != date(2024, 3, 5)})
    key = upload(client, ok, portfolio=2)["prices"]["key"]
    other = client.post(f"/api/imports/prices/{key}/commit", headers={"X-Tik-Portfolio": "1"})
    error(other, 404, "price_file_not_found")
    assert stored_days(client, sec_id) == 0
    assert (
        client.post(
            f"/api/imports/prices/{key}/commit", headers={"X-Tik-Portfolio": "2"}
        ).status_code
        == 200
    )
    # Once Dana holds it too, she sees none of Noa's report prices.
    with database(client).sessions() as session:
        hold(session, 1, session.get_one(Security, sec_id))
        session.commit()
    seen = upload(client, ok, portfolio=1)["prices"]  # Noa's file, now stored: nothing disagrees
    assert (seen["mismatches"], seen["already_stored"]) == (0, 9)


def test_an_assumed_currency_is_named_and_correcting_it_lets_the_file_in(
    client: TestClient,
) -> None:
    sec_id = add_fund(client)
    key = upload(client)["prices"]["key"]

    def in_dollars(source: CurrencySource | None) -> None:
        with database(client).sessions() as session:
            sec = session.get_one(Security, sec_id)
            sec.currency, sec.currency_source = "USD", source
            session.commit()

    in_dollars(CurrencySource.REPORT)
    assert upload(client)["error"]["code"] == "maya_unknown_fund"
    in_dollars(None)
    details = {"reason": "assumed_currency", "security_id": sec_id, "name": "Maya fund",
               "currency": "USD"}  # fmt: skip
    found = upload(client)["error"]
    assert (found["code"], found["details"]) == ("maya_assumed_currency", details)
    refused = client.post(f"/api/imports/prices/{key}/commit")  # assumed since the preview
    error(refused, 409, "price_file_refused")
    assert refused.json()["details"] == details
    with database(client).sessions() as session:  # something to correct, not a failure
        assert session.scalars(select(ErrorLog)).all() == []
    # Another portfolio isn't told of it.
    client.post("/api/portfolios", json={"name": "Noa"})
    assert upload(client, portfolio=2)["error"]["code"] == "maya_unknown_fund"
    fixed = client.patch(
        f"/api/securities/{sec_id}", json={"currency": "ILS"}, headers={"X-Tik-Portfolio": "1"}
    )
    assert fixed.status_code == 200, fixed.text
    assert upload(client, portfolio=1)["prices"]["security_id"] == sec_id


def test_the_preview_is_the_same_whatever_an_earlier_holder_stored(client: TestClient) -> None:
    client.post("/api/portfolios", json={"name": "Noa"})
    sec_id = add_fund(client)  # Dana holds it since 01/01/2024
    with database(client).sessions() as session:  # Noa needs the file's days from 08/03 on
        hold(session, 2, session.get_one(Security, sec_id), as_of=date(2024, 3, 18))
        session.commit()
    before = upload(client, portfolio=2)
    assert (before["prices"]["rows"], before["prices"]["new_days"]) == (10, 5)
    with database(client).sessions() as session:
        for day, close in ((date(2024, 3, 1), "10000"), (date(2024, 3, 4), "5000")):
            session.add(Price(security_id=sec_id, date=day, source=PriceSource.FUNDER,
                              close=D(close), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
        session.commit()
    assert upload(client, portfolio=2) == before
    # Saving checks the whole file, and says which day disagrees.
    resp = client.post(f"/api/imports/prices/{before['prices']['key']}/commit",
                       headers={"X-Tik-Portfolio": "2"})  # fmt: skip
    error(resp, 409, "price_file_refused")
    assert resp.json()["details"] == {"reason": "mismatch", "count": 1, "day": "2024-03-04",
                                      "file": "10001.37", "stored": "5000",
                                      "source": "funder"}  # fmt: skip
    assert stored_days(client, sec_id) == 0


def test_an_unreadable_upload_is_an_error_not_a_crash(client: TestClient) -> None:
    add_fund(client)
    huge = ms.MAYA_HEADER + "\r\n" + "x" * 200_000 + "\r\n"
    result = upload(client, huge.encode("utf-8-sig"))
    assert result["error"]["code"] == "maya_invalid"
    assert result["error"]["details"] == {"reason": "unreadable"}


@pytest.mark.postgres
def test_saving_twice_at_once_stores_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sec_id = add_fund(client)
    key = upload(client)["prices"]["key"]
    real = maya.commit
    calls = []

    def racing(*args: Any, **kw: Any) -> Any:
        found = real(*args, **kw)
        calls.append(1)
        if len(calls) == 1:  # the other request stored the same days first
            raise IntegrityError("insert", {}, Exception("UNIQUE constraint failed: prices"))
        return found

    monkeypatch.setattr("tik.api.routes.imports.maya.commit", racing)
    resp = client.post(f"/api/imports/prices/{key}/commit")
    assert resp.status_code == 200 and len(calls) == 2
    assert stored_days(client, sec_id) == 10

    def always(*args: Any, **kw: Any) -> Any:
        raise IntegrityError("insert", {}, Exception("UNIQUE constraint failed: prices"))

    monkeypatch.setattr("tik.api.routes.imports.maya.commit", always)
    error(client.post(f"/api/imports/prices/{key}/commit"), 409, "price_file_conflict")


def test_saving_says_how_many_estimated_days_it_replaced_and_how_many_remain() -> None:
    with TestClient(create_app()) as client:
        client.get("/api/portfolios")
        with database(client).sessions() as session:
            book = Book(session)
            sec = Security(tase_number=ms.MAYA_FUND, name="Maya fund", currency="ILS",
                           price_unit=PriceUnit.AGOROT, kind=SecurityKind.MUTUAL_FUND)  # fmt: skip
            session.add(sec)
            session.flush()
            for day, close in ((date(2024, 1, 5), "10000"), (date(2024, 6, 5), "11000")):
                session.add(
                    Price(security_id=sec.id, date=day, source=PriceSource.FUNDER,
                          close=D(close), currency="ILS", unit=PriceUnit.AGOROT)
                )  # fmt: skip
            book.add(book.account, sec, date(2024, 1, 10), TransactionType.BUY, "10", "-1000")
            book.add(book.account, sec, date(2024, 3, 20), TransactionType.SELL, "-10", "1050")
            session.commit()
        # Exact prices for 1 March to 20 March only: 16/01 to 29/02 stays estimated.
        start = date(2024, 3, 1)
        part = {date.fromordinal(start.toordinal() + i): D("10100") + i for i in range(20)}
        key = upload(client, ms.maya_prices_csv(prices=part))["prices"]["key"]
        done = client.post(f"/api/imports/prices/{key}/commit").json()
        assert (done["new_days"], done["estimated_replaced"], done["estimated_left"]) == (
            20,
            20,
            45,
        )
        (gap,) = client.get("/api/health/prices").json()
        assert (gap["first"], gap["last"], gap["days"]) == ("2024-01-16", "2024-02-29", 45)


# --- a bond's file from TASE's site (#37) --------------------------------------------------------


BOND_FILE = ms.tase_history_csv()


def add_bond(client: TestClient, number: str = ms.TASE_BOND, name: str = "Bond",
             price: str | None = None, portfolio_id: int = 1) -> int:  # fmt: skip
    """A bond the portfolio holds, by a report of 7 March with `price`."""
    with database(client).sessions() as session:
        sec = Security(tase_number=number, name=name, currency="ILS",
                       price_unit=PriceUnit.AGOROT, kind=SecurityKind.BOND)  # fmt: skip
        session.add(sec)
        session.flush()
        hold(session, portfolio_id, sec, price, date(2024, 3, 7))
        session.commit()
        return sec.id


def bond_days(client: TestClient) -> dict[int, int]:
    with database(client).sessions() as session:
        rows = session.scalars(select(Price).where(Price.source == PriceSource.TASE_FILE))
        return dict(Counter(p.security_id for p in rows))


@pytest.mark.postgres
def test_a_bonds_file_is_told_by_its_reports_price(client: TestClient) -> None:
    add_bond(client, "1199974", "Another", "98.5")
    sec_id = add_bond(client, price="101.70")  # the file has 101.7048 that day
    result = upload(client, BOND_FILE)
    assert result["kind"] == "prices" and result["price_choice"] is None
    p = result["prices"]
    assert (p["security_id"], p["source"], p["title"]) == (sec_id, "tase_file", ms.TASE_BOND_NAME)
    assert (p["rows"], p["new_days"], p["agreeing_days"], p["warnings"]) == (10, 10, 1, [])
    done = client.post(f"/api/imports/prices/{p['key']}/commit")
    assert done.status_code == 200 and bond_days(client) == {sec_id: 10}
    assert upload(client, BOND_FILE)["prices"]["already_stored"] == 10


def test_a_file_tik_cant_place_is_asked_about(client: TestClient) -> None:
    first, second = add_bond(client), add_bond(client, "1199974", "Another")
    result = upload(client, BOND_FILE)
    assert result["prices"] is None and result["error"] is None
    choice = result["price_choice"]
    assert (choice["title"], choice["rows"]) == (ms.TASE_BOND_NAME, 10)
    assert [s["security_id"] for s in choice["securities"]] == [first, second]
    at = f"/api/imports/prices/{choice['key']}"
    refused = client.post(f"{at}/commit")
    error(refused, 409, "price_file_refused")
    assert refused.json()["details"]["reason"] == "which_security"
    error(client.get(at), 409, "price_file_refused")
    error(client.get(at, params={"security_id": 999}), 404, "price_file_not_found")
    error(client.post(f"{at}/commit", params={"security_id": 999}), 404, "price_file_not_found")
    shown = client.get(at, params={"security_id": second}).json()
    assert (shown["security_id"], shown["new_days"]) == (second, 10)
    assert [w["code"] for w in shown["warnings"]] == ["price_file_unchecked"]
    assert bond_days(client) == {}
    done = client.post(f"{at}/commit", params={"security_id": second})
    assert done.status_code == 200 and bond_days(client) == {second: 10}
    # The same file again is that bond's; it can't be saved for the other one too.
    assert upload(client, BOND_FILE)["prices"]["security_id"] == second
    other = client.post(f"{at}/commit", params={"security_id": first})
    error(other, 409, "price_file_refused")
    assert other.json()["details"]["reason"] == "other_security"


def test_a_file_tik_placed_can_be_another_bonds(client: TestClient) -> None:
    named = add_bond(client, name=ms.TASE_BOND_NAME, price="98.5")
    refused = upload(client, BOND_FILE)["prices"]  # by its name, though its report disagrees
    assert refused["mismatches"] == 1 and refused["possible_securities"] == []
    other = add_bond(client, "1199974", "Another")
    p = upload(client, BOND_FILE)["prices"]
    assert (p["security_id"], p["mismatches"]) == (named, 1)
    assert p["possible_securities"] == [
        {"security_id": other, "name": "Another", "tase_number": "1199974"}
    ]
    at = f"/api/imports/prices/{p['key']}"  # kept, so that it can be saved for the other one
    shown = client.get(at, params={"security_id": other}).json()
    assert (shown["security_id"], shown["possible_securities"]) == (other, [])
    done = client.post(f"{at}/commit", params={"security_id": other})
    assert done.status_code == 200 and bond_days(client) == {other: 10}


@pytest.mark.postgres
def test_an_admin_takes_back_a_saved_file(client: TestClient) -> None:
    wrong = add_bond(client, name=ms.TASE_BOND_NAME)
    right = add_bond(client, "1199974", "Another")
    p = upload(client, BOND_FILE)["prices"]
    assert (p["security_id"], len(p["possible_securities"])) == (wrong, 2)
    assert client.get("/api/imports/prices").json() == []
    at = f"/api/imports/prices/{p['key']}"
    error(client.delete(at), 404, "price_file_not_found")  # not saved yet
    assert client.post(f"{at}/commit").status_code == 200
    (saved,) = client.get("/api/imports/prices").json()
    assert saved.pop("saved_at") and saved == {
        "key": p["key"], "security_id": wrong, "name": ms.TASE_BOND_NAME,
        "tase_number": ms.TASE_BOND,
    }  # fmt: skip
    client.post("/api/portfolios", json={"name": "Second"})
    second = {"X-Tik-Portfolio": "2"}
    assert client.get("/api/imports/prices", headers=second).json() == []
    error(client.delete(at, headers=second), 404, "price_file_not_found")
    first = {"X-Tik-Portfolio": "1"}
    assert client.delete(at, headers=first).status_code == 204
    assert bond_days(client) == {} and client.get("/api/imports/prices", headers=first).json() == []
    done = client.post(f"{at}/commit", params={"security_id": right}, headers=first)
    assert done.status_code == 200 and bond_days(client) == {right: 10}


def test_a_saved_file_that_cant_be_read_isnt_taken_back(client: TestClient) -> None:
    sec_id = add_bond(client, name=ms.TASE_BOND_NAME)
    at = f"/api/imports/prices/{upload(client, BOND_FILE)['prices']['key']}"
    client.post(f"{at}/commit")
    raw_store(get_settings()).delete(sha256_hex(BOND_FILE) + ".csv")
    error(client.delete(at), 409, "price_file_unreadable")
    assert bond_days(client) == {sec_id: 10}


def test_bond_files_that_cant_be_used_say_why(client: TestClient) -> None:
    add_fund(client)
    no_bond = upload(client, BOND_FILE)["error"]
    assert no_bond["code"] == "tase_no_bond"
    add_bond(client, price="98.5")
    wrong = upload(client, BOND_FILE)["prices"]
    assert wrong["mismatches"] == 1 and wrong["first_mismatch"]["source"] == "holdings_report"
    error(client.post(f"/api/imports/prices/{wrong['key']}/commit"), 404, "price_file_not_found")
    broken = upload(client, BOND_FILE.replace(b"14/03/2024,", b"99/03/2024,"))["error"]
    assert (broken["code"], broken["details"]) == ("tase_invalid", {"reason": "date", "line": 4})
    with database(client).sessions() as session:
        assert len(session.scalars(select(ErrorLog)).all()) == 1  # only the one tik can't read


def test_another_kind_of_file_has_no_price_preview(client: TestClient) -> None:
    raw_store(get_settings()).put(b"a report", ".csv")
    error(client.get(f"/api/imports/prices/{sha256_hex(b'a report')}"), 404, "price_file_not_found")
    error(client.get("/api/imports/prices/abc"), 404, "price_file_not_found")


def test_a_bond_only_another_portfolio_holds_is_private(client: TestClient) -> None:
    client.post("/api/portfolios", json={"name": "Second"})
    sec_id = add_bond(client, price="101.70", portfolio_id=2)
    assert upload(client, BOND_FILE, portfolio=1)["error"]["code"] == "tase_no_bond"
    add_bond(client, "1199974", "Another")
    key = upload(client, BOND_FILE, portfolio=1)["price_choice"]["key"]
    named = client.get(
        f"/api/imports/prices/{key}", params={"security_id": sec_id},
        headers={"X-Tik-Portfolio": "1"},
    )  # fmt: skip
    error(named, 404, "price_file_not_found")


def test_data_health_suggests_a_bonds_file_from_tases_site() -> None:
    with TestClient(create_app()) as client:
        client.get("/api/portfolios")
        with database(client).sessions() as session:
            book = Book(session)
            sec = Security(tase_number=ms.TASE_BOND, name=ms.TASE_BOND_NAME, currency="ILS",
                           price_unit=PriceUnit.AGOROT, kind=SecurityKind.BOND)  # fmt: skip
            session.add(sec)
            session.flush()
            book.add(book.account, sec, date(2024, 2, 1), TransactionType.BUY, "1000", "-1010")
            book.add(book.account, sec, date(2024, 3, 14), TransactionType.SELL, "-1000", "1020")
            session.commit()
        (gap,) = client.get("/api/health/prices").json()
        assert (gap["site"], gap["range_start"], gap["range_end"]) == (
            "tase", "2024-01-25", "2024-03-21")  # fmt: skip
        assert gap["url"] == (
            "https://market.tase.co.il/he/market_data/security/1199982/historical_data/eod"
            "?pType=8&oId=01199982&dFrom=2024-01-25&dTo=2024-03-21"
        )
        days = [date(2024, 1, 28) + timedelta(days=n) for n in range(47)]
        data = ms.tase_history_csv(prices={d: D("101") for d in days if d.weekday() < 4})
        p = upload(client, data)["prices"]  # by its name
        assert [w["code"] for w in p["warnings"]] == ["price_file_unchecked"]
        done = client.post(f"/api/imports/prices/{p['key']}/commit").json()
        assert done["estimated_replaced"] == gap["days"] and done["estimated_left"] == 0
        assert client.get("/api/health/prices").json() == []
