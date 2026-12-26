"""A fund's figures and basis in the drawer, the manual entry (save, clear, validation), and the
Data question for held funds with no fee figure."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.db.enums import KindSource, PriceUnit, SecurityKind, TransactionType
from tik.db.models import Account, FundMetadata, Portfolio, Security
from tik.marketdata import catalog as ticker_catalog
from tik.marketdata import fund_catalog
from tik.marketdata.fund_catalog import FundEntry
from tik.marketdata.kinds import reclassify_all
from tik.reconcile.kind_questions import KindClosedError, answer_kind

from ..analytics.helpers import Book
from .test_routes import database, error


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> dict[str, FundEntry]:
    entries: dict[str, FundEntry] = {}
    monkeypatch.setattr(fund_catalog, "lookup", lambda n: entries.get(n.lstrip("0")))
    monkeypatch.setattr(fund_catalog, "as_of", lambda: {"mutual_fund": date(2026, 11, 20),
                                                        "etf": date(2026, 11, 21)})  # fmt: skip
    return entries


def book_of(session: Session) -> Book:
    """The one portfolio's book, made on first use."""
    if session.scalar(select(Portfolio.id).limit(1)) is None:
        return Book(session)
    book = Book.__new__(Book)
    book.session = session
    book.portfolio = session.scalars(select(Portfolio)).one()
    book.account = session.scalars(select(Account)).one()
    return book


def add(client: TestClient, number: str, kind: SecurityKind, held: bool = True,
        currency: str = "ILS") -> int:  # fmt: skip
    """A security the (only) portfolio holds now, or sold again."""
    with database(client).sessions() as session:
        book = book_of(session)
        sec = Security(tase_number=number, name=f"Fund {number}", currency=currency,
                       price_unit=PriceUnit.MAJOR, kind=kind)  # fmt: skip
        session.add(sec)
        session.flush()
        book.add(book.account, sec, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
        if not held:
            book.add(book.account, sec, date(2025, 2, 10), TransactionType.SELL, "-10", "1100")
        session.commit()
        return sec.id


def put(client: TestClient, sid: int, **body: Any) -> Any:
    return client.put(f"/api/securities/{sid}/fund", json=body)


def test_a_money_market_fund_shows_its_default_as_estimated(
    client: TestClient, catalog: dict[str, FundEntry]
) -> None:
    sid = add(client, "500", SecurityKind.MONEY_MARKET)
    out = client.get(f"/api/securities/{sid}/fund").json()
    assert out["equity"] == {"pct": "0", "basis": "kind_default", "estimated": True,
                             "as_of": None, "detail": None}  # fmt: skip
    # Nothing has these: unknown, never 0.
    assert out["fee"] is None and out["fx"] is None and out["bonds"] is None
    assert out["manual"] is None


def test_figures_carry_their_basis(client: TestClient, catalog: dict[str, FundEntry]) -> None:
    sid = add(client, "600", SecurityKind.ETF)
    catalog["600"] = FundEntry(number="600", kind="etf", management_fee=D("0.2"), share_band="3",
                               fx_band="B")  # fmt: skip
    out = client.get(f"/api/securities/{sid}/fund").json()
    assert out["fee"] | {"as_of": None} == {"pct": "0.2", "basis": "tase_list", "estimated": False,
                                            "as_of": None, "detail": None}  # fmt: skip
    assert (out["equity"]["pct"], out["equity"]["basis"], out["equity"]["estimated"]) == (
        "40", "band", True)  # fmt: skip
    assert (out["fx"]["pct"], out["fx"]["basis"], out["fx"]["detail"]) == ("20", "band", "B")


def test_saving_a_manual_entry_changes_the_figures_and_clearing_restores_them(
    client: TestClient, catalog: dict[str, FundEntry]
) -> None:
    sid = add(client, "600", SecurityKind.ETF)
    catalog["600"] = FundEntry(number="600", kind="etf", management_fee=D("0.2"), share_band="3")
    resp = put(
        client,
        sid,
        fee_pct="0.85",
        equity_exposure_pct="100.5",
        fx_exposure_pct="90",
        source_url="https://example.com/factsheet",
        as_of="2026-10-01",
    )
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["fee"] == {"pct": "0.85", "basis": "manual", "estimated": False,
                          "as_of": "2026-10-01", "detail": None}  # fmt: skip
    assert out["equity"]["pct"] == "100.5" and out["equity"]["basis"] == "manual"
    assert out["manual"] == {"fee_pct": "0.85", "equity_exposure_pct": "100.5",
                             "fx_exposure_pct": "90", "bond_exposure_pct": None,
                             "source_url": "https://example.com/factsheet",
                             "as_of": "2026-10-01"}  # fmt: skip
    with database(client).sessions() as session:
        row = session.get(FundMetadata, sid)
        assert row is not None and row.is_manual and row.mgmt_fee_pct is None
        assert row.ter_pct == D("0.85")
    assert client.get(f"/api/securities/{sid}/fund").json() == out
    cleared = client.delete(f"/api/securities/{sid}/fund")
    assert cleared.status_code == 200
    assert cleared.json()["manual"] is None
    assert cleared.json()["fee"]["basis"] == "tase_list"
    assert cleared.json()["equity"]["basis"] == "band"
    assert client.delete(f"/api/securities/{sid}/fund").status_code == 200  # nothing left: fine
    with database(client).sessions() as session:
        assert session.get(FundMetadata, sid) is None


def test_a_blank_field_is_no_figure_and_zero_is_a_figure(
    client: TestClient, catalog: dict[str, FundEntry]
) -> None:
    sid = add(client, "700", SecurityKind.MUTUAL_FUND)
    out = put(client, sid, fee_pct="0", equity_exposure_pct="", fx_exposure_pct=None).json()
    assert out["fee"]["pct"] == "0" and out["fee"]["basis"] == "manual"
    assert out["equity"] is None and out["fx"] is None
    assert out["manual"]["equity_exposure_pct"] is None
    with database(client).sessions() as session:
        row = session.get(FundMetadata, sid)
        assert row is not None and row.equity_exposure_pct is None and row.ter_pct == D(0)
    # A new save replaces the whole entry: the fee typed before is gone with a blank.
    out = put(client, sid, equity_exposure_pct="0").json()
    assert out["fee"] is None
    assert out["equity"]["pct"] == "0" and out["equity"]["basis"] == "manual"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"fee_pct": "-0.1"}, "bad_fee"),
        ({"fee_pct": "10.01"}, "bad_fee"),
        ({"fee_pct": "abc"}, "invalid_request"),
        ({"fee_pct": "1e2"}, "invalid_request"),
        ({"fee_pct": "NaN"}, "invalid_request"),
        ({"fee_pct": "0.1234567"}, "bad_fee"),
        ({"fee_pct": 0.5}, "invalid_request"),  # a JSON number may be a float
        ({"equity_exposure_pct": "300.5"}, "bad_exposure"),
        ({"fx_exposure_pct": "-301"}, "bad_exposure"),
        ({"bond_exposure_pct": "300.0000001"}, "bad_exposure"),
        ({"bond_exposure_pct": "-300.5"}, "bad_exposure"),
        ({"bond_exposure_pct": "70.1234567"}, "bad_exposure"),
        ({"bond_exposure_pct": "1e2"}, "invalid_request"),
        ({"bond_exposure_pct": 70}, "invalid_request"),
        ({"bond_exposure_pct": "", "source_url": "https://example.com"}, "empty_entry"),
        ({"fee_pct": "1", "source_url": "ftp://example.com"}, "bad_url"),
        ({"fee_pct": "1", "source_url": "javascript:alert(1)"}, "bad_url"),
        ({"fee_pct": "1", "source_url": "https://"}, "bad_url"),
        ({"fee_pct": "1", "as_of": "2999-01-01"}, "future_date"),
        ({"source_url": "https://example.com"}, "empty_entry"),
        ({}, "empty_entry"),
    ],
)
def test_bad_entries_are_refused_and_change_nothing(client: TestClient, body: dict[str, Any],
                                                    code: str) -> None:  # fmt: skip
    sid = add(client, "800", SecurityKind.ETF)
    error(put(client, sid, **body), 422, code)
    with database(client).sessions() as session:
        assert session.get(FundMetadata, sid) is None


def test_leverage_and_boundaries_are_allowed(client: TestClient) -> None:
    sid = add(client, "800", SecurityKind.ETF)
    out = put(client, sid, fee_pct="10", equity_exposure_pct="-300", fx_exposure_pct="300").json()
    assert (out["fee"]["pct"], out["equity"]["pct"], out["fx"]["pct"]) == ("10", "-300", "300")


def test_a_manual_bond_figure_is_saved_shown_and_cleared(client: TestClient) -> None:
    """#280: a bond figure alone is an entry; blank is no figure (NULL, never 0); 0 is a figure;
    the bounds are the equity figure's; a clear takes it away with the rest."""
    sid = add(client, "900", SecurityKind.MUTUAL_FUND)
    out = put(client, sid, bond_exposure_pct="70").json()
    assert out["bonds"] == {"pct": "70", "basis": "manual", "estimated": False, "as_of": None,
                            "detail": None}  # fmt: skip
    assert out["manual"]["bond_exposure_pct"] == "70" and out["equity"] is None
    out = put(client, sid, equity_exposure_pct="30", bond_exposure_pct="  ").json()
    assert out["bonds"] is None and out["manual"]["bond_exposure_pct"] is None
    with database(client).sessions() as session:
        row = session.get(FundMetadata, sid)
        assert row is not None and row.bond_exposure_pct is None
    out = put(client, sid, bond_exposure_pct="0").json()
    assert out["bonds"]["pct"] == "0" and out["bonds"]["basis"] == "manual"
    for edge in ("-300", "300", "12.123456"):
        assert put(client, sid, bond_exposure_pct=edge).json()["bonds"]["pct"] == edge
    assert client.delete(f"/api/securities/{sid}/fund").json()["bonds"] is None
    with database(client).sessions() as session:
        assert session.get(FundMetadata, sid) is None


def test_only_funds_have_details_and_unknown_securities_are_not_found(client: TestClient) -> None:
    stock = add(client, "900", SecurityKind.STOCK)
    for resp in (client.get(f"/api/securities/{stock}/fund"), put(client, stock, fee_pct="1"),
                 client.delete(f"/api/securities/{stock}/fund")):  # fmt: skip
        error(resp, 422, "not_a_fund")
    error(client.get("/api/securities/999/fund"), 404, "security_not_found")


def test_a_manual_row_not_marked_manual_is_not_shown_or_cleared(client: TestClient) -> None:
    sid = add(client, "950", SecurityKind.ETF)
    with database(client).sessions() as session:
        session.add(FundMetadata(security_id=sid, ter_pct=D("1"), is_manual=False))
        session.commit()
    assert client.get(f"/api/securities/{sid}/fund").json()["fee"] is None
    client.delete(f"/api/securities/{sid}/fund")
    with database(client).sessions() as session:
        assert session.get(FundMetadata, sid) is not None
    assert put(client, sid, fee_pct="2").json()["fee"]["pct"] == "2"
    with database(client).sessions() as session:
        row = session.get(FundMetadata, sid)
        assert row is not None and row.is_manual


def test_the_fee_question_is_for_held_funds_without_any_fee(
    client: TestClient, catalog: dict[str, FundEntry]
) -> None:
    mutual = add(client, "1234567", SecurityKind.MUTUAL_FUND)
    etf = add(client, "600", SecurityKind.ETF)
    listed = add(client, "601", SecurityKind.ETF)
    add(client, "602", SecurityKind.ETF, held=False)  # sold again: no question
    add(client, "603", SecurityKind.STOCK)  # not a fund
    add(client, "604", SecurityKind.BOND)  # a bond has no management fee
    catalog["601"] = FundEntry(number="601", kind="etf", management_fee=D("0.3"))  # has a fee
    catalog["600"] = FundEntry(number="600", kind="etf")  # listed on TASE, no fee
    catalog["1234567"] = FundEntry(number="1234567", kind="mutual_fund")  # on Maya, no fee
    found = client.get("/api/health/funds").json()
    assert [q["security_id"] for q in found] == [mutual, etf]
    assert found[0] == {
        "security_id": mutual, "name": "Fund 1234567", "tase_number": "1234567",
        "note": {"code": "fund_no_fee", "text": "No fee figure for Fund 1234567",
                 "params": {"security_id": mutual, "security_name": "Fund 1234567"}},
        "ask_ticker": False,
        "tase_url": None,  # mutual funds: Maya only
        "maya_url": "https://maya.tase.co.il/he/funds/mutual-funds/1234567",
        "yahoo_ticker": None,
        "yahoo_url": None,
    }  # fmt: skip
    assert found[1]["maya_url"] is None  # an ETF isn't on Maya's fund pages
    assert found[1]["tase_url"] == (
        "https://market.tase.co.il/he/market_data/security/00000600/major_data"
    )
    # A manual fee answers the question; clearing it asks again. A fee elsewhere never asked.
    put(client, etf, fee_pct="0.4")
    put(client, mutual, equity_exposure_pct="50")  # an exposure is not a fee
    assert [q["security_id"] for q in client.get("/api/health/funds").json()] == [mutual]
    client.delete(f"/api/securities/{etf}/fund")
    assert [q["security_id"] for q in client.get("/api/health/funds").json()] == [mutual, etf]
    assert listed not in [q["security_id"] for q in client.get("/api/health/funds").json()]


def test_a_foreign_mutual_fund_gets_no_maya_link(
    client: TestClient, catalog: dict[str, FundEntry]
) -> None:
    """Its number is the broker's own (old#567): neither Maya's page nor TASE's."""
    # TASE's fund list has the number too: only the currency keeps the links off.
    catalog["12345678"] = FundEntry(number="12345678", kind="mutual_fund")
    usd = add(client, "12345678", SecurityKind.MUTUAL_FUND, currency="USD")
    [q] = [q for q in client.get("/api/health/funds").json() if q["security_id"] == usd]
    assert q["maya_url"] is None and q["tase_url"] is None


def test_a_foreign_fund_without_a_ticker_is_asked_its_ticker_not_its_fee(
    client: TestClient, catalog: dict[str, FundEntry]
) -> None:
    usd = add(client, "12345678", SecurityKind.ETF, currency="USD")
    sold = add(client, "22345678", SecurityKind.ETF, held=False, currency="USD")
    shekel = add(client, "600", SecurityKind.ETF)
    catalog["600"] = FundEntry(number="600", kind="etf")
    with_ticker = add(client, "32345678", SecurityKind.ETF, currency="USD")
    with database(client).sessions() as session:
        session.get(Security, with_ticker).found_ticker = "VOO"  # type: ignore[union-attr]
        session.commit()
    found = client.get("/api/health/funds").json()
    assert [q["security_id"] for q in found] == [usd, sold, with_ticker, shekel]
    by_id = {q["security_id"]: q for q in found}
    assert by_id[usd]["ask_ticker"] is True and by_id[usd]["tase_url"] is None
    assert by_id[usd]["note"] == {
        "code": "fund_no_ticker", "text": "What is Fund 12345678's ticker?",
        "params": {"security_id": usd, "security_name": "Fund 12345678"},
    }  # fmt: skip
    assert by_id[sold]["ask_ticker"] is True  # once held counts
    assert by_id[with_ticker]["ask_ticker"] is False  # has a ticker: only the fee is missing
    assert by_id[with_ticker]["tase_url"] is None  # the bank's number, not TASE's (old#573)
    assert by_id[with_ticker]["yahoo_ticker"] == "VOO"
    assert by_id[with_ticker]["yahoo_url"] == "https://finance.yahoo.com/quote/VOO/"
    assert by_id[usd]["yahoo_url"] is None  # no ticker: no link at all
    assert by_id[shekel]["ask_ticker"] is False and by_id[shekel]["tase_url"] is not None
    # Setting the ticker answers it; the fee question stays for a fund that has no fee.
    put(client, usd, fee_pct="0.3")
    assert client.patch(f"/api/securities/{usd}", json={"ticker": "VOO"}).status_code == 200
    assert usd not in [q["security_id"] for q in client.get("/api/health/funds").json()]


def asked(client: TestClient) -> dict[int, bool]:
    """The Fund fees rows: security id -> whether it is the ticker question."""
    return {q["security_id"]: q["ask_ticker"] for q in client.get("/api/health/funds").json()}


def test_a_fee_entered_by_hand_settles_the_ticker_question_of_a_fund_no_longer_held(
    client: TestClient,
) -> None:
    held = add(client, "12345678", SecurityKind.ETF, currency="USD")
    sold = add(client, "22345678", SecurityKind.ETF, held=False, currency="USD")
    assert asked(client) == {held: True, sold: True}
    put(client, sold, fee_pct="0.2")
    put(client, held, fee_pct="0.2")
    # The sold one needed only its fee; the held one still needs a ticker for its prices.
    assert asked(client) == {held: True}
    # An entry with no fee figure settles nothing, nor does a cleared one.
    put(client, sold, equity_exposure_pct="60")
    assert asked(client) == {held: True, sold: True}
    put(client, sold, fee_pct="0.2")
    assert client.delete(f"/api/securities/{sold}/fund").status_code == 200
    assert asked(client) == {held: True, sold: True}


def test_the_no_ticker_answer_settles_the_question_is_shared_and_undone(
    client: TestClient,
) -> None:
    sid = add(client, "12345678", SecurityKind.ETF, currency="USD")
    assert client.get("/api/securities").json()[0]["no_ticker"] is False
    r = client.patch(f"/api/securities/{sid}", json={"no_ticker": True})
    assert r.status_code == 200 and r.json()["no_ticker"] is True
    # Held with no fee: it falls back to the fee question.
    assert asked(client) == {sid: False}
    put(client, sid, fee_pct="0.2")
    assert asked(client) == {}
    with database(client).sessions() as session:  # stored on the shared security
        assert session.get(Security, sid).no_ticker is True  # type: ignore[union-attr]
    r = client.patch(f"/api/securities/{sid}", json={"no_ticker": False})
    assert r.json()["no_ticker"] is False
    assert asked(client) == {sid: True}
    # Another field alone leaves the answer as it is.
    client.patch(f"/api/securities/{sid}", json={"no_ticker": True})
    assert client.patch(f"/api/securities/{sid}", json={"currency": "USD"}).json()["no_ticker"]


def test_setting_a_ticker_clears_the_no_ticker_answer(client: TestClient) -> None:
    sid = add(client, "12345678", SecurityKind.ETF, currency="USD")
    client.patch(f"/api/securities/{sid}", json={"no_ticker": True})
    r = client.patch(f"/api/securities/{sid}", json={"ticker": "VOO"})
    assert r.json()["no_ticker"] is False and r.json()["ticker"] == "VOO"
    # The ticker wins over an answer sent with it.
    client.patch(f"/api/securities/{sid}", json={"ticker": None})
    r = client.patch(f"/api/securities/{sid}", json={"no_ticker": True, "ticker": "VTI"})
    assert r.json()["no_ticker"] is False
    # Cleared again with no answer: asked again.
    client.patch(f"/api/securities/{sid}", json={"ticker": None})
    assert asked(client) == {sid: True}


def test_another_portfolios_foreign_fund_is_not_a_ticker_question(client: TestClient) -> None:
    sid = add(client, "12345678", SecurityKind.ETF, currency="USD")
    client.post("/api/portfolios", json={"name": "Other"})
    assert client.get("/api/health/funds", headers={"X-Tik-Portfolio": "2"}).json() == []
    mine = client.get("/api/health/funds", headers={"X-Tik-Portfolio": "1"}).json()
    assert [q["security_id"] for q in mine] == [sid]


def test_a_security_without_a_number_has_no_links(client: TestClient) -> None:
    with database(client).sessions() as session:
        book = book_of(session)
        sec = Security(name="Abroad", currency="USD", price_unit=PriceUnit.MAJOR,
                       kind=SecurityKind.ETF)  # fmt: skip
        session.add(sec)
        session.flush()
        book.add(book.account, sec, date(2025, 1, 10), TransactionType.BUY, "1", "-100")
        session.commit()
    (q,) = client.get("/api/health/funds").json()
    assert q["tase_url"] is None and q["maya_url"] is None and q["tase_number"] is None


def test_a_fund_only_another_portfolio_holds_is_not_found_and_not_asked(
    client: TestClient, catalog: dict[str, FundEntry]
) -> None:
    sid = add(client, "700", SecurityKind.ETF)  # held by the first portfolio only
    client.post("/api/portfolios", json={"name": "Other"})
    other = {"X-Tik-Portfolio": "2"}
    error(client.get(f"/api/securities/{sid}/fund", headers=other), 404, "security_not_found")
    put_other = client.put(f"/api/securities/{sid}/fund", json={"fee_pct": "0.2"}, headers=other)
    error(put_other, 404, "security_not_found")
    error(client.delete(f"/api/securities/{sid}/fund", headers=other), 404, "security_not_found")
    assert client.get("/api/health/funds", headers=other).json() == []
    mine = client.get("/api/health/funds", headers={"X-Tik-Portfolio": "1"}).json()
    assert [q["security_id"] for q in mine] == [sid]


def test_the_tase_link_is_only_for_a_number_tase_lists(
    client: TestClient, catalog: dict[str, FundEntry], monkeypatch: pytest.MonkeyPatch
) -> None:
    """old#573: a foreign security held through an Israeli bank carries the bank's own number (in
    shekels too, for a fund the bank prices in shekels): the TASE site doesn't know it."""
    monkeypatch.setattr(ticker_catalog, "catalog", lambda: {"610": "AAA.TA"})
    monkeypatch.setattr(
        ticker_catalog, "listing_kind", lambda n: "foreign_etf" if n == "611" else None
    )
    in_tickers = add(client, "610", SecurityKind.ETF)
    in_lists = add(client, "611", SecurityKind.ETF)
    in_funds = add(client, "0612", SecurityKind.ETF)
    catalog["612"] = FundEntry(number="612", kind="foreign_etf")
    tel_aviv = add(client, "613", SecurityKind.ETF)
    bank = add(client, "71234567", SecurityKind.ETF)  # shekels, but no catalog knows it
    bank_yahoo = add(client, "71234568", SecurityKind.ETF)
    with database(client).sessions() as session:
        session.get(Security, tel_aviv).ticker = "BBB.TA"  # type: ignore[union-attr]
        session.get(Security, bank_yahoo).ticker = "VUSD.L"  # type: ignore[union-attr]
        session.commit()
    by_id = {q["security_id"]: q for q in client.get("/api/health/funds").json()}
    for sid, number in ((in_tickers, "610"), (in_lists, "611"), (in_funds, "0612"),
                        (tel_aviv, "613")):  # fmt: skip
        assert by_id[sid]["tase_url"] == (
            f"https://market.tase.co.il/he/market_data/security/{number.zfill(8)}/major_data"
        ), number
        assert by_id[sid]["yahoo_url"] is None, number  # a TASE fund: its TASE page instead
    assert by_id[bank]["tase_url"] is None and by_id[bank]["yahoo_url"] is None  # Funder's mark
    assert by_id[bank_yahoo]["tase_url"] is None
    assert by_id[bank_yahoo]["yahoo_url"] == "https://finance.yahoo.com/quote/VUSD.L/"


def test_a_foreign_currency_number_alone_never_links_to_tase_even_when_a_catalog_has_it(
    client: TestClient, catalog: dict[str, FundEntry]
) -> None:
    usd = add(client, "620", SecurityKind.ETF, currency="USD")
    catalog["620"] = FundEntry(number="620", kind="etf")
    mutual = add(client, "621", SecurityKind.MUTUAL_FUND, currency="USD")
    bank = add(client, "71234569", SecurityKind.MUTUAL_FUND)  # a bank's number, in shekels
    by_id = {q["security_id"]: q for q in client.get("/api/health/funds").json()}
    assert by_id[usd]["tase_url"] is None
    assert by_id[bank]["maya_url"] is None and by_id[bank]["tase_url"] is None
    assert by_id[mutual]["maya_url"] is None and by_id[mutual]["tase_url"] is None


def test_a_foreign_currency_number_links_to_tase_when_its_ticker_is_tel_avivs_too(
    client: TestClient, catalog: dict[str, FundEntry], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#44: a TASE security whose report gives it in dollars. A catalog's number and a `.TA` ticker
    together make it TASE's; either alone may be the bank's own number."""
    monkeypatch.setattr(ticker_catalog, "catalog", lambda: {"630": "AAA.TA", "631": "BBB.TA"})
    catalog["632"] = FundEntry(number="632", kind="etf")
    catalog["633"] = FundEntry(number="633", kind="etf")
    catalog["634"] = FundEntry(number="634", kind="mutual_fund")
    tickers = {
        "0630": "AAA.TA",  # the ticker catalog's own ticker
        "631": "CCC.TA",  # the number is another security's
        "632": "DDD.TA",  # only the fund catalog has the number
        "633": "VUSD.L",  # priced abroad
        "71234570": "EEE.TA",  # no catalog has the number
    }
    ids = {n: add(client, n, SecurityKind.ETF, currency="USD") for n in tickers}
    mutual = add(client, "634", SecurityKind.MUTUAL_FUND, currency="USD")
    with database(client).sessions() as session:
        for number, ticker in tickers.items():
            session.get(Security, ids[number]).ticker = ticker  # type: ignore[union-attr]
        session.get(Security, mutual).ticker = "FFF.TA"  # type: ignore[union-attr]
        session.commit()
    by_id = {q["security_id"]: q for q in client.get("/api/health/funds").json()}
    for number in ("0630", "632"):
        q = by_id[ids[number]]
        assert q["tase_url"] == (
            f"https://market.tase.co.il/he/market_data/security/{number.zfill(8)}/major_data"
        ), number
        assert q["yahoo_url"] is None, number
    for number in ("631", "633", "71234570"):  # its ticker's Yahoo page instead
        q = by_id[ids[number]]
        assert q["tase_url"] is None, number
        assert q["yahoo_url"] == f"https://finance.yahoo.com/quote/{tickers[number]}/", number
    assert by_id[mutual]["maya_url"] == "https://maya.tase.co.il/he/funds/mutual-funds/634"
    assert by_id[mutual]["tase_url"] is None and by_id[mutual]["yahoo_url"] is None


def test_the_ticker_question_can_be_answered_a_bond(client: TestClient) -> None:
    """#38: the kind answer of "What is NAME?", which ends the ticker and the fee questions, stays
    across the kind rule, and can be changed."""
    sid = add(client, "12345678", SecurityKind.ETF, currency="USD")

    def say(kind: str, replaces: str | None = None) -> int:
        body = {"security_id": sid, "kind": kind, "replaces": replaces}
        return client.post("/api/health/kinds", json=body).status_code

    assert client.get("/api/health/kinds").json() == []  # asked once, as its ticker
    assert say("stock") == 409  # only "a bond" is offered there
    assert asked(client) == {sid: True}
    assert say("bond") == 204
    assert asked(client) == {}
    with database(client).sessions() as session:
        assert not reclassify_all(session)
        security = session.get_one(Security, sid)
        assert (security.kind, security.kind_source) == (SecurityKind.BOND, KindSource.MANUAL)
    [q] = client.get("/api/health/kinds").json()
    assert (q["security_id"], q["answer"], q["shared"]) == (sid, "bond", False)
    assert q["note"] == {
        "code": "what_kind_foreign", "text": "What is Fund 12345678?",
        "params": {"security_id": sid, "security_name": "Fund 12345678"},
    }  # fmt: skip
    assert say("bond") == 409  # answered already
    # Changed back to a fund, its ticker is missing again, and may be answered again.
    assert say("etf", "bond") == 204
    assert asked(client) == {sid: True}
    assert say("bond") == 204
    assert asked(client) == {}


def test_one_that_only_another_portfolio_holds_answers_as_an_unknown_one(
    client: TestClient,
) -> None:
    sid = add(client, "12345678", SecurityKind.ETF, currency="USD")
    with database(client).sessions() as session:
        other = Portfolio(name="Other")
        session.add(other)
        session.commit()
        with pytest.raises(KindClosedError):
            answer_kind(session, other.id, True, True, sid, SecurityKind.BOND)
        assert session.get_one(Security, sid).kind is SecurityKind.ETF


def test_a_security_with_a_ticker_or_an_unknown_one_isnt_a_bond_by_that_answer(
    client: TestClient,
) -> None:
    usd = add(client, "12345678", SecurityKind.ETF, currency="USD")
    client.patch(f"/api/securities/{usd}", json={"ticker": "VOO"})
    for sid in (usd, 99999):
        body = {"security_id": sid, "kind": "bond", "replaces": None}
        assert client.post("/api/health/kinds", json=body).status_code == 409


def test_only_an_admin_says_that_a_foreign_security_is_a_bond(client: TestClient) -> None:
    sid = add(client, "12345678", SecurityKind.ETF, currency="USD")
    with database(client).sessions() as session:
        [pid] = session.scalars(select(Portfolio.id).where(Portfolio.is_demo.is_(False))).all()
        with pytest.raises(KindClosedError):
            answer_kind(session, pid, False, True, sid, SecurityKind.BOND)
        answer_kind(session, pid, True, False, sid, SecurityKind.BOND)


def test_an_admin_corrects_a_bond_that_the_refresh_found(client: TestClient) -> None:
    """#494: it counts as answered, so nothing is open."""
    sid = add(client, "12345678", SecurityKind.BOND, currency="USD")
    with database(client).sessions() as session:
        security = session.get_one(Security, sid)
        security.found_bond, security.kind_source = True, KindSource.CATALOG
        session.commit()
    [q] = client.get("/api/health/kinds").json()
    assert (q["security_id"], q["answer"], q["found"]) == (sid, "bond", True)
    assert client.get("/api/health/open-counts").json()["questions"] == 0
    body = {"security_id": sid, "kind": "stock", "replaces": "bond"}
    assert client.post("/api/health/kinds", json=body).status_code == 204
    [q] = client.get("/api/health/kinds").json()
    assert (q["answer"], q["found"]) == ("stock", False)
