"""The API's portfolios, accounts, securities and transactions routes, and its error shape."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.db.enums import (
    CurrencySource,
    PriceSource,
    PriceUnit,
    SecurityKind,
    SplitSource,
    TransactionType,
)
from tik.db.models import Portfolio, Price, Security, SecuritySplit
from tik.db.session import Database

from ..analytics.helpers import Book

pytestmark = pytest.mark.postgres  # one pass through the main routes


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def database(client: TestClient) -> Database:
    client.get("/api/portfolios")  # opens (and migrates) the database
    db: Database = client.app.state.database  # type: ignore[attr-defined]
    return db


@pytest.fixture
def book(client: TestClient) -> Iterator[tuple[Book, Session]]:
    """A portfolio ("Portfolio", the only one) with a bank account holding one security."""
    with database(client).sessions() as session:
        b = Book(session)
        sec = b.security("1111111", {date(2025, 1, 31): D("101.5")})
        b.add(b.account, sec, date(2025, 1, 10), TransactionType.BUY, "10", "-1000.5", "2.25")
        b.add(b.account, None, date(2025, 2, 1), TransactionType.FEE_MGMT, None, "-3")
        b.add(b.account, sec, date(2025, 3, 5), TransactionType.SELL, "4", "420")
        session.commit()
        yield b, session


def error(resp: object, status: int, code: str) -> None:
    assert resp.status_code == status, resp.text  # type: ignore[attr-defined]
    body = resp.json()  # type: ignore[attr-defined]
    assert body["code"] == code and isinstance(body["message"], str), body
    assert isinstance(body["details"], dict)


def test_portfolios(client: TestClient) -> None:
    error(client.get("/api/accounts"), 409, "no_portfolio")
    resp = client.post("/api/portfolios", json={"name": "  Dana  "})
    assert resp.status_code == 201
    assert resp.json() == {"id": 1, "name": "Dana", "locale": "he", "role": "manage",
                           "is_demo": False}  # fmt: skip
    error(client.post("/api/portfolios", json={"name": "Dana"}), 409, "portfolio_exists")
    error(client.post("/api/portfolios", json={"name": "  "}), 422, "invalid_request")
    client.post("/api/portfolios", json={"name": "Noa", "locale": "en"})
    assert [o["name"] for o in client.get("/api/portfolios").json()] == ["Dana", "Noa"]
    # Two portfolios: routes need the header.
    error(client.get("/api/accounts"), 400, "portfolio_required")
    error(client.get("/api/accounts", headers={"X-Tik-Portfolio": "9"}), 404, "portfolio_not_found")
    assert client.get("/api/accounts", headers={"X-Tik-Portfolio": "2"}).json() == []


def test_error_shape(client: TestClient) -> None:
    error(client.get("/api/nope"), 404, "not_found")
    resp = client.post("/api/portfolios", json={"locale": "fr"})
    error(resp, 422, "invalid_request")
    fields = {e["loc"][-1] for e in resp.json()["details"]["errors"]}
    assert fields == {"name", "locale"}
    assert all("input" not in e for e in resp.json()["details"]["errors"])


def test_accounts(client: TestClient) -> None:
    portfolio = {"X-Tik-Portfolio": "1"}
    client.post("/api/portfolios", json={"name": "Dana"})
    client.post("/api/portfolios", json={"name": "Noa"})
    resp = client.post("/api/accounts", headers=portfolio,
                       json={"institution": "kraken", "display_name": "Coins"})  # fmt: skip
    assert resp.status_code == 201
    coins = resp.json()
    assert coins | {"id": 0} == {
        "id": 0, "institution": "kraken", "external_account_no": None, "display_name": "Coins",
        "account_kind": "crypto", "is_ira": False, "cash_model": "inside", "base_currency": "USD",
        "group": "investments", "group_is_default": True, "cadence": "on_fetch",
        "cadence_is_default": True,
        "fetchable": False, "auto_save_fetches": True, "has_transactions": False,
    }  # fmt: skip
    coins_url = f"/api/accounts/{coins['id']}"
    off = client.patch(coins_url, headers=portfolio, json={"auto_save_fetches": False}).json()
    assert off["auto_save_fetches"] is False
    renamed = client.patch(coins_url, headers=portfolio, json={"display_name": "Coins"}).json()
    assert renamed["auto_save_fetches"] is False  # only what was sent changes
    on = client.patch(coins_url, headers=portfolio, json={"auto_save_fetches": None}).json()
    assert on["auto_save_fetches"] is True  # the default
    spark = {"institution": "spark", "display_name": "IRA"}
    error(client.post("/api/accounts", headers=portfolio, json=spark), 422, "account_kind_required")
    wrong = {"institution": "kraken", "display_name": "X", "account_kind": "gemel"}
    error(client.post("/api/accounts", headers=portfolio, json=wrong), 422, "account_kind_fixed")
    same = wrong | {"account_kind": "crypto"}
    assert client.post("/api/accounts", headers=portfolio, json=same).status_code == 201
    gemel = spark | {"account_kind": "gemel", "external_account_no": " 77 "}
    ira = client.post("/api/accounts", headers=portfolio, json=gemel).json()
    assert ira["group"] == "retirement" and ira["external_account_no"] == "77"
    assert ira["auto_save_fetches"] is None  # tik doesn't fetch Spark's reports
    switch = client.patch(
        f"/api/accounts/{ira['id']}",
        headers=portfolio,
        json={"auto_save_fetches": False, "display_name": "No"},
    )
    error(switch, 422, "not_fetched")
    listed = client.get("/api/accounts", headers=portfolio).json()
    assert "No" not in [a["display_name"] for a in listed]  # nothing of it is kept
    # The number is taken within the portfolio; another portfolio's answers as if it were free.
    study = spark | {"account_kind": "hishtalmut", "external_account_no": "77"}
    resp = client.post("/api/accounts", headers=portfolio, json=study)
    error(resp, 409, "account_number_taken")
    assert (
        client.post("/api/accounts", headers={"X-Tik-Portfolio": "2"}, json=study).status_code
        == 201
    )

    url = f"/api/accounts/{ira['id']}"
    moved = client.patch(url, headers=portfolio, json={"portfolio_group": "investments"}).json()
    assert moved["group"] == "investments" and not moved["group_is_default"]
    renamed = client.patch(url, headers=portfolio, json={"display_name": " Long term "}).json()
    assert renamed["display_name"] == "Long term" and renamed["group"] == "investments"
    back = client.patch(url, headers=portfolio, json={"portfolio_group": None}).json()
    assert back["group"] == "retirement" and back["group_is_default"]
    assert back["cadence"] == "monthly" and back["cadence_is_default"]  # Spark: monthly
    quarterly = client.patch(url, headers=portfolio, json={"report_cadence": "quarterly"}).json()
    assert quarterly["cadence"] == "quarterly" and not quarterly["cadence_is_default"]
    assert quarterly["group"] == "retirement"  # untouched
    yearly = client.patch(url, headers=portfolio, json={"report_cadence": "yearly"}).json()
    assert yearly["cadence"] == "yearly" and not yearly["cadence_is_default"]
    detected = client.patch(url, headers=portfolio, json={"report_cadence": None}).json()
    assert detected["cadence"] == "monthly" and detected["cadence_is_default"]
    error(client.patch(url, headers=portfolio, json={"report_cadence": "weekly"}), 422,
          "invalid_request")  # fmt: skip
    error(client.patch(url, headers=portfolio, json={"display_name": None}), 422, "name_required")
    error(client.patch(url, headers=portfolio, json={"display_name": ""}), 422, "invalid_request")
    # Another portfolio's account doesn't exist for them.
    error(client.patch(url, headers={"X-Tik-Portfolio": "2"}, json={}), 404, "account_not_found")
    listed = client.get("/api/accounts", headers=portfolio).json()
    assert [a["display_name"] for a in listed] == ["Coins", "X", "Long term"]
    assert listed[0]["id"] == coins["id"]
    theirs = client.get("/api/accounts", headers={"X-Tik-Portfolio": "2"}).json()
    assert [a["external_account_no"] for a in theirs] == ["77"]  # their own, made above
    assert ira["id"] not in [a["id"] for a in theirs]


def test_securities(
    client: TestClient, book: tuple[Book, Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    b, session = book
    other = Security(tase_number="2222222", name="Someone else's", currency="ILS",
                     price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
    session.add(other)
    session.commit()
    [listed] = client.get("/api/securities").json()
    assert listed == {
        "id": listed["id"], "name": "S1111111",
        "display_names": {"he": "S1111111", "en": "S1111111"},
        "tase_number": "1111111", "isin": None,
        "symbol": None, "kind": "etf", "currency": "ILS", "currency_source": None,
        "price_unit": "major",
        "ticker": "FUNDER", "ticker_origin": "default", "no_ticker": False,
        "unit_changed": False,
        "last_price_date": "2025-01-31", "last_price_sources": ["manual"],
        "last_price": "101.5", "last_price_unit": "major", "last_price_currency": "ILS",
        "abroad_prices": None, "checked": [], "overruled_currencies": [],
    }  # fmt: skip
    url = f"/api/securities/{listed['id']}"
    client.patch(url, json={"ticker": "IS-FF201.TA"})
    # Days priced from the same fund's listing abroad are named, quietly: where, and which days.
    for day in ("2024-12-02", "2024-12-20"):
        session.add(Price(security_id=listed["id"], date=date.fromisoformat(day),
                          source=PriceSource.OTHER_LISTING, close=D(100), currency="ILS",
                          unit=PriceUnit.MAJOR))  # fmt: skip
    session.commit()
    patched = client.patch(url, json={"ticker": "IS-FF201.TA"}).json()  # the same: they stay
    assert patched["abroad_prices"] == {"first": "2024-12-02", "last": "2024-12-20",
                                        "place": "london"}  # fmt: skip
    # A later release no longer knows the listing: the days stay, without a place.
    with monkeypatch.context() as m:
        m.setattr("tik.api.routes.securities.other_listings", dict)
        unknown = client.patch(url, json={"ticker": "IS-FF201.TA"}).json()
    assert unknown["abroad_prices"]["place"] is None
    # Another ticker: they were converted for the earlier one.
    assert client.patch(url, json={"ticker": "OTHER.TA"}).json()["abroad_prices"] is None
    client.patch(url, json={"ticker": None})
    set_ = client.patch(url, json={"ticker": "TLV:IS.FF201"}).json()
    assert (set_["ticker"], set_["ticker_origin"]) == ("IS-FF201.TA", "set")
    error(client.patch(url, json={"ticker": "not a ticker"}), 422, "bad_ticker")
    cleared = client.patch(url, json={"ticker": None}).json()
    assert (cleared["ticker"], cleared["ticker_origin"]) == ("FUNDER", "default")
    error(client.patch(f"/api/securities/{other.id}", json={"ticker": "X"}), 404,
          "security_not_found")  # fmt: skip

    resp = client.post(f"{url}/prices", json={"date": "2025-02-28", "close": "102.125"})
    assert resp.status_code == 201
    assert resp.json() == {"security_id": listed["id"], "date": "2025-02-28", "close": "102.125",
                           "currency": "ILS", "unit": "major", "source": "manual"}  # fmt: skip
    # 103 agorot is ₪1.03, against ₪101.5 stored: the wrong unit, most likely. Asked first.
    agorot = {"date": "2025-02-28", "close": "103", "unit": "agorot"}
    mismatch = client.post(f"{url}/prices", json=agorot)
    error(mismatch, 422, "unit_mismatch")
    assert mismatch.json()["details"] == {
        "nearest_date": "2025-01-31", "nearest_close": "101.5", "nearest_unit": "major",
        "nearest_currency": "ILS", "agorot": True,
    }  # fmt: skip
    assert "agorot or shekels" in mismatch.json()["message"]
    again = client.post(f"{url}/prices", json=agorot | {"confirm": True})
    assert again.json()["close"] == "103" and again.json()["unit"] == "agorot"
    listed_again = client.get("/api/securities").json()[0]
    assert (listed_again["last_price"], listed_again["last_price_unit"]) == ("103", "agorot")
    error(client.post(f"{url}/prices", json={"date": "2999-01-01", "close": "1"}), 422,
          "future_date")  # fmt: skip
    error(client.post(f"{url}/prices", json={"date": "1960-01-01", "close": "1"}), 422,
          "bad_date")  # fmt: skip
    stored = session.get(Price, (listed["id"], date(2025, 2, 28), PriceSource.MANUAL))
    session.refresh(stored)
    assert stored is not None and stored.close == D(103)
    assert client.get("/api/securities").json()[0]["last_price_date"] == "2025-02-28"
    for bad in ("1e3", "abc", 102.5, "1.5.5"):
        error(client.post(f"{url}/prices", json={"date": "2025-02-28", "close": bad}), 422,
              "invalid_request")  # fmt: skip
    for bad in ("0", "-1", "1.0000000000001"):
        error(client.post(f"{url}/prices", json={"date": "2025-02-28", "close": bad}), 422,
              "bad_price")  # fmt: skip
    del b


def test_price_needs_a_currency(client: TestClient, book: tuple[Book, Session]) -> None:
    b, session = book
    sec = b.security("3333333", {})
    sec.currency = None
    b.add(b.account, sec, date(2025, 4, 1), TransactionType.BUY, "1", "-5")
    session.commit()
    resp = client.post(
        f"/api/securities/{sec.id}/prices", json={"date": "2025-04-01", "close": "5"}
    )
    error(resp, 422, "bad_price")


def test_a_split_that_loses_the_race_retries_then_conflicts(
    client: TestClient, book: tuple[Book, Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import IntegrityError

    from tik.api.routes import securities as routes
    from tik.marketdata.edit import set_manual_split

    [listed] = client.get("/api/securities").json()
    url = f"/api/securities/{listed['id']}/splits"
    body = {"date": "2025-01-15", "ratio": "4"}
    calls = {"n": 0}

    def lose_once(*args: object, **kwargs: object) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise IntegrityError("insert", {}, Exception("duplicate"))
        set_manual_split(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(routes, "set_manual_split", lose_once)
    ok = client.post(url, json=body)
    assert ok.status_code == 201 and ok.json()["ratio"] == "4" and calls["n"] == 2

    def always_lose(*args: object, **kwargs: object) -> None:
        raise IntegrityError("insert", {}, Exception("duplicate"))

    monkeypatch.setattr(routes, "set_manual_split", always_lose)
    error(client.post(url, json=body), 409, "split_conflict")


def test_manual_splits(client: TestClient, book: tuple[Book, Session]) -> None:
    b, session = book
    [listed] = client.get("/api/securities").json()
    url = f"/api/securities/{listed['id']}/splits"
    assert client.get(url).json() == []
    made = client.post(url, json={"date": "2025-01-15", "ratio": "100"})
    assert made.status_code == 201
    assert made.json() == {"security_id": listed["id"], "date": "2025-01-15", "ratio": "100",
                           "source": "manual"}  # fmt: skip
    client.post(url, json={"date": "2025-01-15", "ratio": "0.1"})  # replaces it
    session.add(SecuritySplit(security_id=listed["id"], date=date(2024, 6, 1), ratio=D(2),
                              source=SplitSource.YFINANCE))  # fmt: skip
    session.commit()
    assert [(x["date"], x["ratio"], x["source"]) for x in client.get(url).json()] == [
        ("2024-06-01", "2", "yfinance"),
        ("2025-01-15", "0.1", "manual"),
    ]
    for bad in ("0", "1", "-2", "1.0000000000001"):
        error(client.post(url, json={"date": "2025-01-15", "ratio": bad}), 422, "bad_split")
    error(client.post(url, json={"date": "2999-01-01", "ratio": "2"}), 422, "future_date")
    error(client.post(url, json={"date": "1960-01-01", "ratio": "2"}), 422, "bad_date")
    error(client.post(url, json={"date": "2025-01-15", "ratio": "x"}), 422, "invalid_request")
    # Where Yahoo lists a split, it stays: the same ratio is fine, another is refused.
    ok = client.post(url, json={"date": "2024-06-01", "ratio": "2"})
    assert ok.status_code == 201 and ok.json()["source"] == "yfinance"
    error(client.post(url, json={"date": "2024-06-01", "ratio": "3"}), 422, "split_listed")
    # Yahoo's isn't removable here; one recorded by hand is, once.
    error(client.delete(f"{url}/2024-06-01"), 404, "split_not_found")
    assert client.delete(f"{url}/2025-01-15").status_code == 204
    error(client.delete(f"{url}/2025-01-15"), 404, "split_not_found")
    other = Security(tase_number="2222222", name="Someone else's", currency="ILS",
                     price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
    session.add(other)
    session.commit()
    error(client.get(f"/api/securities/{other.id}/splits"), 404, "security_not_found")
    new = {"date": "2025-01-15", "ratio": "2"}
    error(client.post(f"/api/securities/{other.id}/splits", json=new), 404, "security_not_found")
    del b


def test_no_manual_splits_for_coins_or_cash(client: TestClient, book: tuple[Book, Session]) -> None:
    b, session = book
    coin = b.security("BTC", {})
    coin.kind, coin.price_unit = SecurityKind.CRYPTO, PriceUnit.CRYPTO
    b.add(b.account, coin, date(2025, 4, 1), TransactionType.BUY, "1", "-5")
    session.commit()
    resp = client.post(
        f"/api/securities/{coin.id}/splits", json={"date": "2025-01-15", "ratio": "2"}
    )
    error(resp, 422, "split_not_supported")


def test_two_requests_for_one_split_day_are_not_a_server_error(
    client: TestClient, book: tuple[Book, Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes import securities

    b, _ = book
    [listed] = client.get("/api/securities").json()
    url = f"/api/securities/{listed['id']}/splits"
    real = securities.set_manual_split
    calls: list[int] = []

    def racing(sess: Session, security: Security, day: date, ratio: D) -> None:
        real(sess, security, day, ratio)
        if not calls:  # the other request commits its row before ours is written
            with database(client).sessions() as other:
                other.add(SecuritySplit(security_id=security.id, date=day, ratio=D(5),
                                        source=SplitSource.MANUAL))  # fmt: skip
                other.commit()
        calls.append(1)

    monkeypatch.setattr(securities, "set_manual_split", racing)
    done = client.post(url, json={"date": "2025-01-15", "ratio": "7"})
    assert done.status_code == 201 and done.json()["ratio"] == "7"  # looked again, then replaced
    del b


def test_transactions(client: TestClient, book: tuple[Book, Session]) -> None:
    b, session = book
    page = client.get("/api/transactions").json()
    assert page["total"] == 3 and (page["page"], page["page_size"]) == (1, 100)
    assert [t["type"] for t in page["items"]] == ["SELL", "FEE_MGMT", "BUY"]  # newest first
    buy = page["items"][2]
    assert buy["amount_ccy"] == "-1000.5" and buy["commission"] == "2.25"
    assert buy["quantity"] == "10" and buy["tax_il"] == "0" and buy["price"] is None
    assert buy["external"] and not buy["manual"]  # cash outside: a buy is a flow

    def ids(**params: object) -> list[str]:
        resp = client.get("/api/transactions", params=params)  # type: ignore[arg-type]
        assert resp.status_code == 200, resp.text
        return [t["type"] for t in resp.json()["items"]]

    assert ids(type=["BUY", "SELL"]) == ["SELL", "BUY"]
    assert ids(**{"from": "2025-02-01", "to": "2025-02-01"}) == ["FEE_MGMT"]
    assert ids(security_id=buy["security_id"]) == ["SELL", "BUY"]
    assert ids(account_id=b.account.id, page=2, page_size=2) == ["BUY"]
    error(client.get("/api/transactions", params={"from": "2025-03-01", "to": "2025-02-01"}),
          422, "bad_range")  # fmt: skip
    error(client.get("/api/transactions", params={"page_size": 501}), 422, "invalid_request")
    error(client.get("/api/transactions", params={"page": 10**18}), 422, "invalid_request")
    error(client.get("/api/transactions", params={"type": "NOPE"}), 422, "invalid_request")

    # Another portfolio sees neither the account nor its rows.
    other = client.post("/api/portfolios", json={"name": "Noa"}).json()
    noa = {"X-Tik-Portfolio": str(other["id"])}
    assert client.get("/api/transactions", headers=noa).json()["total"] == 0
    error(client.get("/api/transactions", headers=noa, params={"account_id": b.account.id}),
          404, "account_not_found")  # fmt: skip
    assert client.get("/api/securities", headers=noa).json() == []
    del session


def test_manual_rows_are_flagged(client: TestClient, book: tuple[Book, Session]) -> None:
    from tik.db.models import Transaction

    b, session = book
    row = session.query(Transaction).filter(Transaction.type == TransactionType.FEE_MGMT).one()
    row.raw_action = "manual: fee"
    session.commit()
    fee = client.get("/api/transactions", params={"type": "FEE_MGMT"}).json()["items"][0]
    assert fee["manual"] and fee["external"]
    del b


def test_read_only_refuses_changes(client: TestClient) -> None:
    db = database(client)
    client.app.state.database = dataclasses.replace(db, read_only=True)  # type: ignore[attr-defined]
    error(client.post("/api/portfolios", json={"name": "Dana"}), 409, "read_only")
    assert client.get("/api/portfolios").status_code == 200


def test_money_is_a_string_in_the_schema() -> None:
    schema = create_app().openapi()["components"]["schemas"]
    assert schema["TransactionOut"]["properties"]["amount_ccy"]["type"] == "string"
    assert schema["PriceIn"]["properties"]["close"]["type"] == "string"


def test_the_currency_can_be_picked_and_corrected_until_a_report_states_it(
    client: TestClient, book: tuple[Book, Session]
) -> None:
    b, session = book
    foreign = Security(tase_number="4444444", name="Global Fund", currency=None,
                       price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
    session.add(foreign)
    session.flush()
    b.add(b.account, foreign, date(2025, 4, 1), TransactionType.BUY, "1", "-5")
    session.commit()
    url = f"/api/securities/{foreign.id}"
    listed = {s["id"]: s for s in client.get("/api/securities").json()}
    assert listed[foreign.id]["currency"] is None
    error(client.patch(url, json={"currency": "XYZ"}), 422, "bad_currency")
    done = client.patch(url, json={"currency": " usd "})
    assert done.status_code == 200 and done.json()["currency"] == "USD"
    assert done.json()["currency_source"] == "manual"
    # The portfolio's own pick can be corrected: nothing but their word set it.
    corrected = client.patch(url, json={"currency": "EUR"}).json()
    assert (corrected["currency"], corrected["currency_source"]) == ("EUR", "manual")
    assert client.patch(url, json={"currency": "USD"}).json()["currency"] == "USD"
    # Once a report states it, only another report changes it.
    foreign.currency_source = CurrencySource.REPORT
    session.commit()
    error(client.patch(url, json={"currency": "EUR"}), 409, "currency_known")
    same = client.patch(url, json={"currency": "USD"}).json()  # no change, still the report's
    assert (same["currency"], same["currency_source"]) == ("USD", "report")
    # The ticker alone leaves the currency; the currency alone leaves the ticker.
    assert client.patch(url, json={"ticker": "VT"}).json()["currency"] == "USD"
    assert client.patch(url, json={"currency": "USD"}).json()["ticker"] == "VT"
    # Another portfolio's security isn't theirs to change.
    other = Security(tase_number="5555555", name="Not held", currency=None,
                     price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
    session.add(other)
    session.commit()
    error(client.patch(f"/api/securities/{other.id}", json={"currency": "USD"}), 404,
          "security_not_found")  # fmt: skip


def test_a_ticker_whose_unit_changed_is_reset(
    client: TestClient, book: tuple[Book, Session]
) -> None:
    """Sending what is set (nothing, here: FUNDER is its default) drops the fetched prices only."""
    _, session = book
    [listed] = client.get("/api/securities").json()
    url = f"/api/securities/{listed['id']}"
    session.add(Price(security_id=listed["id"], date=date(2025, 1, 2), source=PriceSource.FUNDER,
                      close=D(100), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    session.commit()

    def fetched() -> int:
        session.expire_all()
        return len(session.scalars(select(Price).where(Price.source == PriceSource.FUNDER)).all())

    assert client.patch(url, json={"ticker": None}).json()["unit_changed"] is False
    assert fetched() == 1
    security = session.get_one(Security, listed["id"])
    # Another ticker's closes, from before the default changed: nothing to reset in this one.
    security.unit_changed, security.priced_ticker = True, "OLD.TA"
    session.commit()
    assert client.get("/api/securities").json()[0]["unit_changed"] is False
    assert client.patch(url, json={"ticker": None}).json()["unit_changed"] is False
    assert fetched() == 1
    security.priced_ticker = "FUNDER"
    session.commit()
    assert client.get("/api/securities").json()[0]["unit_changed"] is True
    reset = client.patch(url, json={"ticker": None}).json()
    assert (reset["unit_changed"], reset["ticker_origin"]) == (False, "default")
    assert fetched() == 0 and reset["last_price_sources"] == ["manual"]


def test_funder_needs_a_security_number(client: TestClient, book: tuple[Book, Session]) -> None:
    b, session = book
    sec = b.security("3333333", {})
    sec.tase_number, sec.symbol = None, "ABC"
    b.add(b.account, sec, date(2025, 4, 1), TransactionType.BUY, "1", "-5")
    session.commit()
    error(client.patch(f"/api/securities/{sec.id}", json={"ticker": "funder"}), 422, "bad_ticker")


def test_unexpected_errors_keep_the_shape(
    book: tuple[Book, Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_args: object) -> bool:
        raise RuntimeError("bug")

    monkeypatch.setattr("tik.api.routes.transactions.is_external", boom)
    with TestClient(create_app(), raise_server_exceptions=False) as c:
        error(c.get("/api/transactions"), 500, "internal_error")


def test_abroad_prices_show_only_the_portfolios_own_days(
    client: TestClient, book: tuple[Book, Session]
) -> None:
    """Prices are shared and reach back as far as the earliest portfolio's holding: another
    portfolio's earlier start must not show in this portfolio's answer, and a portfolio without the
    security sees nothing."""
    b, session = book
    sec = session.query(Security).filter_by(tase_number="1111111").one()
    mine = b.portfolio.id
    for day in ("2019-07-01", "2024-12-02", "2024-12-20"):
        session.add(Price(security_id=sec.id, date=date.fromisoformat(day),
                          source=PriceSource.OTHER_LISTING, close=D(100), currency="ILS",
                          unit=PriceUnit.MAJOR))  # fmt: skip
    # Another portfolio held it from 2019 (a rather earlier start than mine).
    theirs = Portfolio(name="Earlier")
    session.add(theirs)
    session.flush()
    b.portfolio = theirs
    account = b.add_account("Theirs")
    b.add(account, sec, date(2019, 6, 1), TransactionType.BUY, "1", "-100")
    nobody = Portfolio(name="Nobody")
    session.add(nobody)
    session.commit()
    theirs_id, nobody_id = theirs.id, nobody.id

    def found(portfolio: int) -> object:
        resp = client.get("/api/securities", headers={"X-Tik-Portfolio": str(portfolio)}).json()
        return [s["abroad_prices"] for s in resp]

    assert found(mine) == [{"first": "2024-12-02", "last": "2024-12-20", "place": None}]
    assert found(theirs_id) == [{"first": "2019-07-01", "last": "2024-12-20", "place": None}]
    assert found(nobody_id) == []
