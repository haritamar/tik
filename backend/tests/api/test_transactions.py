"""The transactions list: search, the external filter, order, what each row counts as, and the
totals of every matching row."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tik.db.enums import CashModel, FxSource, PortfolioGroup, TransactionType
from tik.db.models import FxRate, Import, Portfolio, Transaction
from tik.reconcile.unreported import UNREPORTED_PARSER

from ..analytics.helpers import Book
from .test_routes import client, database, error

pytestmark = pytest.mark.postgres  # the page's search and order

__all__ = ["client"]  # the fixture, imported for pytest

T = TransactionType
DAY = date(2025, 5, 1)


def page(client: TestClient, **params: Any) -> dict[str, Any]:
    resp = client.get("/api/transactions", params=params)
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def kinds(client: TestClient, **params: Any) -> list[str]:
    return [t["type"] for t in page(client, **params)["items"]]


@pytest.fixture
def books(client: TestClient) -> Iterator[tuple[Book, Session]]:
    """An outside (bank) account and an inside (brokerage) one, with one security."""
    with database(client).sessions() as session:
        b = Book(session)
        b.broker = b.add_account("Broker")  # type: ignore[attr-defined]
        b.broker.cash_model = CashModel.INSIDE  # type: ignore[attr-defined]
        b.sec = b.security("1111111", {DAY: D("50")})  # type: ignore[attr-defined]
        session.commit()
        yield b, session


def row(b: Book, account: Any, kind: TransactionType, amount: str, **kw: Any) -> Transaction:
    b.add(account, kw.pop("sec", None), kw.pop("day", DAY), kind, kw.pop("quantity", None),
          amount, kw.pop("commission", "0"))  # fmt: skip
    t = b.session.query(Transaction).order_by(Transaction.id.desc()).first()
    assert t is not None
    for name, value in kw.items():
        setattr(t, name, value)
    b.session.flush()
    return t


def test_what_each_row_counts_as(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    broker, sec = b.broker, b.sec  # type: ignore[attr-defined]
    row(b, b.account, T.BUY, "-1000.5", sec=sec, quantity="20", commission="2.25",
        day=date(2025, 4, 1))  # fmt: skip
    row(b, b.account, T.SELL, "420", sec=sec, quantity="-8", day=date(2025, 4, 2))
    row(b, broker, T.CASH_DEPOSIT, "995", commission="5", day=date(2025, 4, 3))
    row(b, broker, T.BUY, "-500", sec=sec, quantity="10", commission="1", day=date(2025, 4, 4))
    row(b, broker, T.FEE_MGMT, "-7", day=date(2025, 4, 5))
    session.commit()

    body = page(client, order="asc")
    buy, sell, deposit, broker_buy, fee = body["items"]
    # Outside (Otsar): a buy is money in from the bank, a sale money out.
    assert (buy["direction"], buy["flow_ils"], buy["external"]) == ("in", "1000.5", True)
    assert (sell["direction"], sell["flow_ils"]) == ("out", "420")
    # Inside: the portfolio paid the deposit and its fee; a buy and a fee are internal.
    assert (deposit["direction"], deposit["flow_ils"]) == ("in", "1000")
    assert (broker_buy["direction"], broker_buy["flow_ils"], broker_buy["external"]) == (
        None, None, False)  # fmt: skip
    assert fee["direction"] is None and not fee["external"]
    assert buy["amount_in_ils"] == "-1000.5" and buy["file_name"] == "Bank"
    assert broker_buy["file_name"] == "Broker" and not buy["paired"]
    assert body["totals"] == {"into": "2000.5", "out_of": "420", "costs": "15.25", "unvalued": 0,
                              "approximate": 0}  # fmt: skip

    # Only money into or out of the portfolio, or only what's internal.
    assert kinds(client, external=True) == ["CASH_DEPOSIT", "SELL", "BUY"]
    assert kinds(client, external=False) == ["FEE_MGMT", "BUY"]
    # Totals cover every matching row, not just the page.
    small = page(client, page_size=1, external=True)
    assert len(small["items"]) == 1 and small["total"] == 3
    assert small["totals"]["into"] == "2000.5"


def test_a_row_tik_derived_names_no_file(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    t = row(b, b.broker, T.CASH_DEPOSIT, "70")  # type: ignore[attr-defined]
    imp = session.get(Import, t.import_id)
    assert imp is not None
    imp.parser_version = UNREPORTED_PARSER
    session.commit()
    (item,) = page(client)["items"]
    assert item["file_name"] is None


def test_search_finds_a_security_by_either_name(
    client: TestClient, books: tuple[Book, Session]
) -> None:
    """The report's abbreviation, and the names the UI shows (`tik.marketdata.names`)."""
    b, session = books
    sec, other = b.sec, b.security("2222222", {})  # type: ignore[attr-defined]
    sec.tase_number, sec.name = "1146356", "קסמ.תא125"
    row(b, b.account, T.BUY, "-100", sec=sec, quantity="2")
    row(b, b.account, T.SELL, "50", sec=other, quantity="-1")
    session.commit()
    assert kinds(client, q="קסמ.תא") == ["BUY"]
    assert kinds(client, q="ETF) ת״א 125") == ["BUY"]  # its Hebrew name, gershayim typed
    assert kinds(client, q="ksm etf (4a) ta-125") == ["BUY"]  # its English name
    assert kinds(client, q="S2222222") == ["SELL"]
    # One stored with an HTML entity, before importers decoded them, is found as it is shown.
    other.name = "R&amp;D FUND"
    session.commit()
    assert kinds(client, q="r&d fund") == ["SELL"]


def test_search(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    broker, sec = b.broker, b.sec  # type: ignore[attr-defined]
    sec.name, sec.symbol = 'מחקה ת"א 125', "TAX"
    row(b, b.account, T.BUY, "-100", sec=sec, quantity="2", raw_action="קניה רצף")
    row(b, broker, T.CASH_DEPOSIT, "100", raw_action="Deposit", raw_description="100% of it")
    row(b, broker, T.FEE_OTHER, "-1", raw_action="x", notes="Wire FEE")
    session.commit()

    assert kinds(client, q="רצף") == ["BUY"]
    assert kinds(client, q="ת״א") == ["BUY"]  # gershayim match a double quote
    assert kinds(client, q="tax") == ["BUY"]  # the security's symbol, any case
    assert kinds(client, q="1111111") == ["BUY"]  # its number
    sec.name = "מחקה ת\u05f4א 35"  # stored with gershayim: found by a plain double quote too
    session.commit()
    assert kinds(client, q='ת"א 35') == ["BUY"]
    sec.name = "מחקה  ת\u05f4א\u00a0 125"  # a double space and a non-breaking one, stored
    session.commit()
    assert kinds(client, q='ת"א 125') == ["BUY"]
    assert kinds(client, q="ת\u05f4א\u00a0\u00a0125") == ["BUY"]  # the same on the typed side
    assert kinds(client, q="deposit") == ["CASH_DEPOSIT"]
    assert kinds(client, q="0%") == ["CASH_DEPOSIT"]  # % is a character, not a wildcard
    assert kinds(client, q="wire fee") == ["FEE_OTHER"]
    assert kinds(client, q="broker") == ["FEE_OTHER", "CASH_DEPOSIT"]  # the account's name
    assert kinds(client, q="   ") == ["FEE_OTHER", "CASH_DEPOSIT", "BUY"]
    assert kinds(client, q="nothing like it") == []
    error(client.get("/api/transactions", params={"q": "x" * 201}), 422, "invalid_request")


def test_order(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    row(b, b.account, T.FEE_MGMT, "-1", day=date(2025, 1, 1))
    row(b, b.account, T.FEE_MGMT, "-2", day=date(2025, 1, 2))
    row(b, b.account, T.FEE_MGMT, "-3", day=date(2025, 1, 2))
    session.commit()
    newest = [t["amount_ccy"] for t in page(client)["items"]]
    oldest = [t["amount_ccy"] for t in page(client, order="asc")["items"]]
    assert newest == ["-3", "-2", "-1"] and oldest == ["-1", "-2", "-3"]
    error(client.get("/api/transactions", params={"order": "up"}), 422, "invalid_request")


def test_manual_and_corrected(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    row(b, b.account, T.FEE_OTHER, "-1", raw_action="manual: fee", day=date(2025, 1, 1))
    row(b, b.account, T.FEE_OTHER, "-2", raw_action="correction: fee", day=date(2025, 1, 2))
    session.commit()
    corrected, manual = page(client)["items"]
    assert (manual["manual"], manual["corrected"]) == (True, False)
    assert (corrected["manual"], corrected["corrected"]) == (True, True)


def test_foreign_rows(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    broker = b.broker  # type: ignore[attr-defined]
    row(b, broker, T.CASH_DEPOSIT, "100", currency="USD", day=date(2025, 3, 1))
    row(b, broker, T.CASH_DEPOSIT, "10", currency="EUR", amount_ils=D("40"), day=date(2025, 3, 2))
    session.add(FxRate(currency="USD", date=date(2025, 3, 1), source=FxSource.BOI,
                       rate_to_ils=D("3.6")))  # fmt: skip
    session.commit()
    eur, usd = page(client)["items"]
    assert (usd["amount_in_ils"], usd["flow_ils"]) == ("360.0", "360.0")
    # The report's own shekel figure is shown; with no euro rate stored, no flow is guessed.
    assert (eur["amount_in_ils"], eur["flow_ils"], eur["direction"]) == ("40", None, "in")
    assert page(client)["totals"] == {"into": "360.0", "out_of": "0", "costs": "0.0",
                                      "unvalued": 1, "approximate": 0}  # fmt: skip
    # A cost in a currency without a rate leaves the row out too.
    row(b, broker, T.BUY, "-5", currency="GBP", commission="1", day=date(2025, 3, 3))
    session.commit()
    assert page(client)["totals"]["unvalued"] == 2


def test_transfers(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    broker, sec = b.broker, b.sec  # type: ignore[attr-defined]
    # Out of the bank (its fee paid from checking) and into the broker, the same day.
    row(b, b.account, T.SECURITY_TRANSFER_OUT, "-25", sec=sec, quantity="-10", transfer_ref="p1")
    row(b, broker, T.SECURITY_TRANSFER_IN, "0", sec=sec, quantity="10", transfer_ref="p1")
    # One of a security with no price at all: its value isn't known (a day before a price is
    # held at that price, old#444).
    bare = b.security("1111112", {})
    row(b, broker, T.SECURITY_TRANSFER_IN, "0", sec=bare, quantity="3", day=date(2025, 1, 1))
    session.commit()

    body = page(client)
    into, out, lone = body["items"]
    assert (out["direction"], out["flow_ils"], out["paired"]) == ("out", "475", True)
    assert (into["direction"], into["flow_ils"], into["paired"]) == ("in", "500", True)
    assert (lone["direction"], lone["flow_ils"], lone["paired"]) == ("in", None, False)
    # Both sides shown: they cancel, and only the fee paid from checking is money in.
    assert body["totals"] == {"into": "25", "out_of": "0", "costs": "0", "unvalued": 1,
                              "approximate": 0}  # fmt: skip
    # One side alone counts at market value.
    alone = page(client, account_id=b.account.id)["totals"]
    assert (alone["into"], alone["out_of"]) == ("0", "475")


def test_cash_pairs(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    broker = b.broker  # type: ignore[attr-defined]
    other = b.add_account("Fund")
    other.cash_model = CashModel.INSIDE
    # 1,000 left the broker on Monday and 995 reached the fund on Tuesday, as the portfolio
    # confirmed.
    row(b, broker, T.CASH_WITHDRAWAL, "-1000", day=date(2025, 3, 3), transfer_ref="cash-1")
    row(b, other, T.CASH_DEPOSIT, "995", day=date(2025, 3, 4), transfer_ref="cash-1")
    row(b, other, T.CASH_DEPOSIT, "50", day=date(2025, 3, 5))  # a real deposit
    session.commit()

    body = page(client, order="asc")
    out, into, real = body["items"]
    assert (out["paired"], into["paired"], real["paired"]) == (True, True, False)
    assert (out["flow_ils"], into["flow_ils"]) == ("1000", "995")  # per account, still flows
    assert body["totals"]["into"] == "50" and body["totals"]["out_of"] == "0"  # the pair cancels
    alone = page(client, account_id=broker.id)
    assert alone["totals"]["out_of"] == "1000" and alone["items"][0]["paired"]  # badge stays
    # An unconfirmed pair is two flows.
    session.query(Transaction).update({Transaction.transfer_ref: None})
    session.commit()
    assert page(client)["totals"]["into"] == "1045" and page(client)["totals"]["out_of"] == "1000"


def test_a_pair_across_groups_crosses_from_one_group_to_the_other(
    client: TestClient, books: tuple[Book, Session]
) -> None:
    b, session = books
    broker = b.broker  # type: ignore[attr-defined]
    fund = b.add_account("Fund")
    fund.cash_model = CashModel.INSIDE
    row(b, broker, T.CASH_WITHDRAWAL, "-1000", day=date(2025, 3, 3), transfer_ref="cash-1")
    row(b, fund, T.CASH_DEPOSIT, "1000", day=date(2025, 3, 4), transfer_ref="cash-1")
    row(b, fund, T.CASH_DEPOSIT, "50", day=date(2025, 3, 5))  # not paired
    session.commit()
    # Same group (the default): nothing to add.
    assert [t["crosses_groups"] for t in page(client, order="asc")["items"]] == [None, None, None]
    fund.portfolio_group = PortfolioGroup.RETIREMENT
    broker.portfolio_group = PortfolioGroup.INVESTMENTS
    session.commit()
    out, into, real = page(client, order="asc")["items"]
    crossing = {"from_group": "investments", "to_group": "retirement"}
    assert (out["paired"], out["crosses_groups"]) == (True, crossing)
    assert (into["paired"], into["crosses_groups"]) == (True, crossing)  # same on both sides
    assert real["crosses_groups"] is None


def test_no_accounts(client: TestClient) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    body = page(client, external=True)
    assert body["items"] == [] and body["totals"]["unvalued"] == 0


def test_direction_at_an_outside_account(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    row(b, b.account, T.DIVIDEND, "30", day=date(2025, 1, 1))
    row(b, b.account, T.TAX_REFUND, "5", day=date(2025, 1, 2))
    row(b, b.account, T.TAX, "-2", day=date(2025, 1, 3))
    row(b, b.account, T.FEE_OTHER, "0", day=date(2025, 1, 4))  # external, but moves nothing
    session.commit()
    nothing, tax, refund, dividend = page(client)["items"]
    assert (dividend["direction"], refund["direction"], tax["direction"]) == ("out", "out", "in")
    assert nothing["external"] and (nothing["direction"], nothing["flow_ils"]) == (None, None)
    totals = page(client)["totals"]
    assert (totals["into"], totals["out_of"], totals["unvalued"]) == ("2", "35", 0)


def test_an_exchanges_fee_is_money_in_at_an_outside_account(
    client: TestClient, books: tuple[Book, Session]
) -> None:
    """As in returns: the giver's fee came from checking; the units themselves are no flow."""
    b, session = books
    broker, sec = b.broker, b.sec  # type: ignore[attr-defined]
    move = T.INTERNAL_TRANSFER
    row(b, b.account, move, "-3", sec=sec, quantity="-100", commission="3", day=date(2025, 1, 1))
    row(b, b.account, move, "0", sec=sec, quantity="10", day=date(2025, 1, 2))
    row(b, broker, move, "-4", sec=sec, quantity="-5", commission="4", day=date(2025, 1, 3))
    session.commit()
    body = page(client, order="asc")
    assert [(t["external"], t["direction"], t["flow_ils"]) for t in body["items"]] == [
        (True, "in", "3"), (False, None, None), (False, None, None)]  # fmt: skip
    totals = body["totals"]
    assert (totals["into"], totals["out_of"], totals["costs"]) == ("3", "0", "7")
    # The filter agrees with the rows.
    assert [t["value_date"] for t in page(client, external=True)["items"]] == ["2025-01-01"]
    assert len(page(client, external=False)["items"]) == 2


def test_approximate_rates_are_counted(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    broker = b.broker  # type: ignore[attr-defined]
    row(b, broker, T.CASH_DEPOSIT, "100", currency="USD", day=date(2025, 3, 1))
    row(b, broker, T.CASH_DEPOSIT, "50", day=date(2025, 3, 2))
    session.add(FxRate(currency="USD", date=date(2025, 3, 1), source=FxSource.YFINANCE,
                       rate_to_ils=D("3.5")))  # fmt: skip
    session.commit()
    totals = page(client)["totals"]
    assert (totals["into"], totals["approximate"], totals["unvalued"]) == ("400.0", 1, 0)


def test_another_portfolios_rows_stay_out(client: TestClient, books: tuple[Book, Session]) -> None:
    b, session = books
    sec = b.sec  # type: ignore[attr-defined]
    mine = b.portfolio
    row(b, b.account, T.SECURITY_TRANSFER_OUT, "0", sec=sec, quantity="-10", transfer_ref="p1",
        raw_action="shared words")  # fmt: skip
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    b.portfolio = other
    theirs = b.add_account("Theirs")
    b.portfolio = mine
    # The other side of "the same" transfer, and rows that would match every filter.
    row(b, theirs, T.SECURITY_TRANSFER_IN, "0", sec=sec, quantity="10", transfer_ref="p1",
        raw_action="shared words")  # fmt: skip
    row(b, theirs, T.BUY, "-999", sec=sec, quantity="1", raw_action="shared words")
    session.commit()
    client.headers["X-Tik-Portfolio"] = str(mine.id)

    body = page(client, q="shared", external=True)
    assert [t["type"] for t in body["items"]] == ["SECURITY_TRANSFER_OUT"]
    assert not body["items"][0]["paired"]  # its "other side" belongs to another portfolio
    assert body["totals"]["out_of"] == "500" and body["totals"]["into"] == "0"
    assert kinds(client, q="theirs") == []  # another portfolio's account name matches nothing


@pytest.fixture
def totals_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many times the totals were computed (the rows each time), with an empty cache."""
    from tik.api.routes import transactions

    transactions._totals_cache.clear()
    calls: list[int] = []
    real = transactions.totals

    def counting(rows: Any, accounts: Any, market: Any) -> Any:
        calls.append(len(rows))
        return real(rows, accounts, market)

    monkeypatch.setattr(transactions, "totals", counting)
    return calls


@pytest.mark.sqlite_only
def test_a_page_change_reuses_the_totals(
    client: TestClient, books: tuple[Book, Session], totals_calls: list[int]
) -> None:
    b, session = books
    for i in range(5):
        row(b, b.account, T.SELL, str(10 + i), day=date(2025, 2, 1 + i))
    session.commit()

    first = page(client, page_size=2)
    assert totals_calls == [5] and first["total"] == 5
    second = page(client, page_size=2, page=2)
    last = page(client, page_size=2, page=3, order="asc")  # the order is not part of the key
    assert totals_calls == [5]  # only the page's rows were read again
    assert second["totals"] == first["totals"] == last["totals"]
    assert (second["total"], last["total"]) == (5, 5)
    # The pages are the same rows in the same order as before.
    assert [t["amount_ccy"] for t in first["items"] + second["items"]] == ["14", "13", "12", "11"]
    assert [t["amount_ccy"] for t in last["items"]] == ["14"]
    # Another filter set has its own totals, kept as well.
    page(client, type="SELL")
    page(client, type="BUY")
    assert totals_calls == [5, 5, 0]
    page(client, type="SELL", page=2)
    assert totals_calls == [5, 5, 0]


@pytest.mark.sqlite_only
def test_a_cached_page_matches_the_slice_with_search_and_external(
    client: TestClient, books: tuple[Book, Session], totals_calls: list[int]
) -> None:
    b, session = books
    broker = b.broker  # type: ignore[attr-defined]
    for i in range(4):
        row(b, broker, T.CASH_DEPOSIT, str(100 + i), day=date(2025, 3, 1 + i), notes="wire")
        row(b, broker, T.FEE_OTHER, f"-{i + 1}", day=date(2025, 3, 1 + i), notes="wire fee")
    session.commit()

    for params in ({"q": "wire"}, {"external": "true"}, {"external": "false"}):
        everything = page(client, page_size=500, **params)
        calls = len(totals_calls)
        pages = [page(client, page_size=3, page=n, **params) for n in (1, 2, 3)]
        assert len(totals_calls) == calls  # the first page was a hit too: same filters
        assert [t["id"] for p in pages for t in p["items"]] == [
            t["id"] for t in everything["items"]
        ]
        assert all(p["totals"] == everything["totals"] for p in pages)
        assert all(p["total"] == everything["total"] for p in pages)


def test_a_write_gives_fresh_totals(
    client: TestClient, books: tuple[Book, Session], totals_calls: list[int]
) -> None:
    b, session = books
    row(b, b.account, T.SELL, "10")
    session.commit()
    assert page(client)["totals"]["out_of"] == "10"
    # A correction (a row added, another changed) and an account change, from any connection.
    row(b, b.account, T.SELL, "5")
    session.commit()
    assert page(client)["totals"]["out_of"] == "15"
    first = session.query(Transaction).order_by(Transaction.id).first()
    assert first is not None
    first.amount_ccy = D("1")
    session.commit()
    assert page(client)["totals"]["out_of"] == "6"
    b.account.cash_model = CashModel.INSIDE  # a sale is internal there: not money out
    session.commit()
    assert page(client)["totals"]["out_of"] == "0"
    assert totals_calls == [1, 2, 2, 2]


def test_a_market_data_change_gives_fresh_totals(
    client: TestClient, books: tuple[Book, Session], totals_calls: list[int]
) -> None:
    """Rates and prices live in the same database, so a refresh moves the data version."""
    b, session = books
    row(b, b.broker, T.CASH_DEPOSIT, "100", currency="USD", day=date(2025, 3, 1))  # type: ignore[attr-defined]
    session.commit()
    assert page(client)["totals"]["unvalued"] == 1
    session.add(FxRate(currency="USD", date=date(2025, 3, 1), source=FxSource.BOI,
                       rate_to_ils=D("3.6")))  # fmt: skip
    session.commit()
    body = page(client)["totals"]
    assert (body["into"], body["unvalued"]) == ("360.0", 0)
    session.query(FxRate).update({"rate_to_ils": D("4")})
    session.commit()
    assert page(client)["totals"]["into"] == "400"
    assert len(totals_calls) == 3


@pytest.mark.sqlite_only
def test_portfolios_do_not_share_totals(
    client: TestClient, books: tuple[Book, Session], totals_calls: list[int]
) -> None:
    b, session = books
    mine = b.portfolio
    row(b, b.account, T.SELL, "10")
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    b.portfolio = other
    theirs = b.add_account("Theirs")
    row(b, theirs, T.SELL, "700")
    session.commit()

    client.headers["X-Tik-Portfolio"] = str(mine.id)
    assert page(client)["totals"]["out_of"] == "10"
    client.headers["X-Tik-Portfolio"] = str(other.id)
    assert page(client)["totals"]["out_of"] == "700"  # the same filters, its own totals
    client.headers["X-Tik-Portfolio"] = str(mine.id)
    assert page(client)["totals"]["out_of"] == "10"
    assert totals_calls == [1, 1]  # and each is kept


@pytest.mark.sqlite_only
def test_the_totals_cache_is_bounded(
    client: TestClient, books: tuple[Book, Session], totals_calls: list[int]
) -> None:
    from tik.api.routes import transactions

    b, session = books
    row(b, b.account, T.SELL, "10")
    session.commit()
    for day in range(transactions.TOTALS_CACHE_SIZE + 5):
        page(client, to=date(2030, 1, 1) + timedelta(day))
    assert len(transactions._totals_cache) == transactions.TOTALS_CACHE_SIZE
    page(client, to=date(2030, 1, 1))  # the oldest was dropped
    assert len(totals_calls) == transactions.TOTALS_CACHE_SIZE + 6


def test_a_backend_without_a_data_version_is_not_cached(
    client: TestClient,
    books: tuple[Book, Session],
    totals_calls: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tik.api.routes import transactions

    monkeypatch.setattr(transactions, "version_of", lambda url, session=None: "static")
    b, session = books
    row(b, b.account, T.SELL, "10")
    session.commit()
    page(client)
    page(client)
    assert totals_calls == [1, 1] and not transactions._totals_cache
