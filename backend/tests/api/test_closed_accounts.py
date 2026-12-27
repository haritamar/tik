"""Closed accounts (old#416): the question for an account whose data ends empty and overdue, the
answers and what they change. Built on invented rows straight in the database."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.config import GOOGLE_ISSUER
from tik.db.enums import (
    AccountKind,
    CashModel,
    CashSource,
    ImportStatus,
    Institution,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    CashSnapshot,
    HoldingsSnapshot,
    Import,
    Portfolio,
    Security,
    Transaction,
)
from tik.reconcile.freshness import account_freshness
from tik.reconcile.health import account_health
from tik.reconcile.report import describe

from .test_routes import database, error

pytestmark = pytest.mark.stored_figures  # checked against fresh figures on Postgres (old#541)

TODAY = date(2026, 12, 8)
END = date(2025, 10, 31)  # where the data ends: October's report was due by 10/11/2025
_ids = itertools.count(1)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tik.api.routes.datahealth.local_today", lambda: TODAY)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


@dataclass
class Fund:
    account: int
    portfolio: int
    security: int


def add_import(session: Session, account: Account, start: date, end: date) -> Import:
    imp = Import(
        portfolio_id=account.portfolio_id, account_id=account.id, institution=account.institution,
        report_kind=ReportKind.TRANSACTIONS, file_name=f"f{next(_ids)}.xls",
        file_sha256=f"{next(_ids):064d}", raw_path="x", period_from=start, period_to=end,
        imported_at=datetime.now(UTC), status=ImportStatus.COMMITTED, parser_version="otsar-1",
    )  # fmt: skip
    session.add(imp)
    session.flush()
    return imp


def row(
    session: Session, account: Account, imp: Import, day: date, kind: TransactionType,
    amount: str, sec: Security | None = None, quantity: str | None = None,
) -> None:  # fmt: skip
    session.add(Transaction(
        account_id=account.id, import_id=imp.id, security_id=sec.id if sec else None,
        fingerprint=f"{next(_ids)}", value_date=day, type=kind, raw_action="x",
        quantity=D(quantity) if quantity else None, currency="ILS", amount_ccy=D(amount),
        raw_json={},
    ))  # fmt: skip
    session.flush()


def build(
    session: Session,
    portfolio: Portfolio,
    *,
    name: str = "Old fund",
    cash: CashModel = CashModel.OUTSIDE,
    left: str = "0",
    withdrawn: str = "1100",
    end: date = END,
    gap: bool = False,
    holdings: bool = True,
    institution: Institution = Institution.OTSAR,
) -> Account:
    """Bought 10 units in February 2025 for 1,000, sold all but `left` in September for 1,100
    (with the cash inside: 1,100 is then withdrawn, less `withdrawn`'s shortfall remains), a
    holdings report on 30/06/2025, and files up to `end`."""
    account = Account(
        portfolio_id=portfolio.id, institution=institution, display_name=name,
        account_kind=AccountKind.BANK_SECURITIES, cash_model=cash, base_currency="ILS",
    )  # fmt: skip
    session.add(account)
    session.flush()
    sec = Security(tase_number=f"{next(_ids)}", name="Fund", currency="ILS",
                   price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
    session.add(sec)
    session.flush()
    if gap:
        first = add_import(session, account, date(2025, 1, 1), date(2025, 8, 31))
        second = add_import(session, account, date(2025, 10, 1), end)
    else:
        first = second = add_import(session, account, date(2025, 1, 1), end)
    row(session, account, first, date(2025, 2, 1), TransactionType.BUY, "-1000", sec, "10")
    sold = D(10) - D(left)
    row(session, account, first, date(2025, 8, 20) if gap else date(2025, 9, 1),
        TransactionType.SELL, "1100", sec, f"-{sold}")  # fmt: skip
    if cash is CashModel.INSIDE and D(withdrawn):
        row(session, account, second, date(2025, 10, 15), TransactionType.CASH_WITHDRAWAL,
            f"-{withdrawn}")  # fmt: skip
    if holdings:
        session.add(HoldingsSnapshot(account_id=account.id, import_id=first.id,
                                     as_of=date(2025, 6, 30), security_id=sec.id,
                                     quantity=D(10)))  # fmt: skip
        if cash is CashModel.INSIDE:
            session.add(CashSnapshot(account_id=account.id, import_id=first.id,
                                     as_of=date(2025, 6, 30), currency="ILS", amount=D(0),
                                     source=CashSource.REPORTED))  # fmt: skip
    session.flush()
    return account


def make(client: TestClient, **kw: Any) -> int:
    with database(client).sessions() as session:
        portfolio = session.get(Portfolio, 1)
        assert portfolio is not None
        account = build(session, portfolio, **kw)
        session.commit()
        return account.id


def closed(client: TestClient, headers: dict[str, str] | None = None) -> list[dict[str, Any]]:
    resp = client.get("/api/health/closed", headers=headers)
    assert resp.status_code == 200, resp.text
    out: list[dict[str, Any]] = resp.json()
    return out


def health(client: TestClient, account_id: int) -> dict[str, Any]:
    (h,) = [h for h in client.get("/api/health/accounts").json() if h["account_id"] == account_id]
    out: dict[str, Any] = h
    return out


def answer(client: TestClient, account_id: int, yes: bool, as_of: date = END) -> Any:
    return client.put(
        f"/api/health/closed/{account_id}", json={"closed": yes, "data_as_of": as_of.isoformat()}
    )


def asks(client: TestClient, account_id: int) -> bool:
    return any(q["account_id"] == account_id and q["open"] for q in closed(client))


# --- when it asks ----------------------------------------------------------------------------


@pytest.mark.parametrize("cash", [CashModel.OUTSIDE, CashModel.INSIDE])
def test_ends_at_zero_and_overdue_asks(client: TestClient, cash: CashModel) -> None:
    account = make(client, cash=cash)
    assert closed(client) == [
        {"account_id": account, "data_as_of": "2025-10-31", "answer": None, "open": True}
    ]
    h = health(client, account)
    assert (h["stale"], h["closed"], h["status"]) == (True, False, "ok")


def test_not_overdue_doesnt_ask(client: TestClient) -> None:
    account = make(client, end=date(2026, 11, 30))  # December's report is due by 10/01/2027
    assert closed(client) == []
    assert health(client, account)["stale"] is False


def test_a_tiny_balance_is_not_empty(client: TestClient) -> None:
    make(client, left="0.5")  # half a unit remains
    assert closed(client) == []


def test_cash_remaining_is_not_empty_with_the_cash_inside(client: TestClient) -> None:
    make(client, cash=CashModel.INSIDE, withdrawn="1095")  # 5 shekels remain
    assert closed(client) == []
    # With the cash outside there is none to count: only securities.
    outside = make(client, cash=CashModel.OUTSIDE, withdrawn="1095", name="Other")
    assert [q["account_id"] for q in closed(client)] == [outside]


def test_a_cent_of_rounding_is_still_empty(client: TestClient) -> None:
    account = make(client, cash=CashModel.INSIDE, withdrawn="1099.99")
    assert [q["account_id"] for q in closed(client)] == [account]


def test_a_gap_in_coverage_doesnt_ask(client: TestClient) -> None:
    make(client, gap=True)
    assert closed(client) == []


def test_no_holdings_report_means_unknown_not_empty(client: TestClient) -> None:
    make(client, holdings=False)
    assert closed(client) == []


def test_an_account_that_never_held_anything_doesnt_ask(client: TestClient) -> None:
    with database(client).sessions() as session:
        portfolio = session.get(Portfolio, 1)
        assert portfolio is not None
        account = Account(portfolio_id=portfolio.id, institution=Institution.OTSAR,
                          display_name="Idle", account_kind=AccountKind.BANK_SECURITIES,
                          cash_model=CashModel.INSIDE, base_currency="ILS")  # fmt: skip
        session.add(account)
        session.flush()
        add_import(session, account, date(2025, 1, 1), END)
        session.commit()
    assert closed(client) == []


def test_kraken_is_never_asked_about(client: TestClient) -> None:
    make(client, institution=Institution.KRAKEN)
    assert closed(client) == []


# --- answering -------------------------------------------------------------------------------


@pytest.mark.postgres
def test_yes_closes_the_account_and_undo_reopens_it(client: TestClient) -> None:
    account = make(client)
    assert answer(client, account, True).status_code == 204
    assert closed(client) == [
        {"account_id": account, "data_as_of": "2025-10-31", "answer": "closed", "open": False}
    ]
    h = health(client, account)
    assert (h["closed"], h["stale"], h["due_by"], h["due_through"]) == (True, False, None, None)
    assert h["data_as_of"] == "2025-10-31"
    with database(client).sessions() as session:
        stored = session.get(Account, account)
        assert stored is not None
        assert (stored.closed_through, stored.kept_open_through) == (END, None)
        line = describe(account_health(session, stored), lambda s: str(s), TODAY)
        assert any("closed: no report is expected" in text for text in line)
    assert client.delete(f"/api/health/closed/{account}").status_code == 204
    assert health(client, account)["stale"] is True and asks(client, account)
    error(client.delete(f"/api/health/closed/{account}"), 409, "not_answered")


def test_no_keeps_expecting_reports_and_doesnt_ask_again(client: TestClient) -> None:
    account = make(client)
    assert answer(client, account, False).status_code == 204
    assert closed(client)[0]["answer"] == "kept_open" and not asks(client, account)
    h = health(client, account)
    assert (h["closed"], h["stale"]) == (False, True) and h["due_by"] == "2025-12-10"
    assert answer(client, account, True).status_code == 204  # an answer clears the other
    with database(client).sessions() as session:
        stored = session.get(Account, account)
        assert stored is not None
        assert (stored.closed_through, stored.kept_open_through) == (END, None)
    assert answer(client, account, False).status_code == 204
    with database(client).sessions() as session:
        stored = session.get(Account, account)
        assert stored is not None
        assert (stored.closed_through, stored.kept_open_through) == (None, END)
    assert client.delete(f"/api/health/closed/{account}").status_code == 204
    assert asks(client, account)


def test_the_answer_is_refused_when_the_data_moved_or_isnt_empty(client: TestClient) -> None:
    account = make(client)
    error(answer(client, account, True, date(2025, 9, 30)), 409, "data_moved")
    with database(client).sessions() as session:
        stored = session.get(Account, account)
        assert stored is not None
        assert stored.closed_through is None
    not_empty = make(client, left="3", name="Still holds")
    error(answer(client, not_empty, True), 409, "not_empty")
    error(answer(client, 9999, True), 404, "account_not_found")
    error(client.delete("/api/health/closed/9999"), 404, "account_not_found")


# --- newer data ------------------------------------------------------------------------------


def newer_file(client: TestClient, account: int, *, buys: bool = False) -> None:
    with database(client).sessions() as session:
        stored = session.get(Account, account)
        assert stored is not None
        imp = add_import(session, stored, date(2025, 11, 1), date(2026, 2, 28))
        if buys:
            sec = session.query(Security).one()
            row(session, stored, imp, date(2026, 1, 5), TransactionType.BUY, "-50", sec, "1")
            session.add(HoldingsSnapshot(account_id=account, import_id=imp.id,
                                         as_of=date(2026, 2, 28), security_id=sec.id,
                                         quantity=D(1)))  # fmt: skip
        session.commit()


def test_a_newer_file_reopens_the_account_and_asks_again_when_empty(client: TestClient) -> None:
    account = make(client)
    answer(client, account, True)
    newer_file(client, account)
    h = health(client, account)
    assert (h["closed"], h["stale"], h["data_as_of"]) == (False, True, "2026-02-28")
    assert closed(client) == [
        {"account_id": account, "data_as_of": "2026-02-28", "answer": None, "open": True}
    ]
    error(answer(client, account, True, END), 409, "data_moved")
    assert answer(client, account, True, date(2026, 2, 28)).status_code == 204
    assert health(client, account)["closed"] is True


def test_a_newer_file_that_holds_something_stops_the_question(client: TestClient) -> None:
    account = make(client)
    answer(client, account, True)
    newer_file(client, account, buys=True)
    assert closed(client) == [] and health(client, account)["closed"] is False
    assert health(client, account)["stale"] is True


def test_a_no_answer_doesnt_hold_for_newer_data(client: TestClient) -> None:
    account = make(client)
    answer(client, account, False)
    newer_file(client, account)
    assert asks(client, account)


def test_the_closed_state_goes_when_the_account_stops_being_empty(client: TestClient) -> None:
    account = make(client)
    answer(client, account, True)
    with database(client).sessions() as session:
        stored = session.get(Account, account)
        assert stored is not None
        sec = session.query(Security).one()
        imp = session.query(Import).filter_by(account_id=account).one()
        row(session, stored, imp, date(2025, 10, 20), TransactionType.BUY, "-5", sec, "1")
        session.commit()
    assert health(client, account)["closed"] is False and closed(client) == []


# --- scope, rebuild, values -----------------------------------------------------------------


def test_scoped_by_portfolio(client: TestClient) -> None:
    account = make(client)
    other = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    theirs = {"X-Tik-Portfolio": str(other)}
    assert closed(client, theirs) == []
    resp = client.put(
        f"/api/health/closed/{account}", headers=theirs,
        json={"closed": True, "data_as_of": END.isoformat()},
    )  # fmt: skip
    error(resp, 404, "account_not_found")
    error(client.delete(f"/api/health/closed/{account}", headers=theirs), 404, "account_not_found")
    mine = {"X-Tik-Portfolio": "1"}
    assert [q["account_id"] for q in closed(client, mine)] == [account]


def test_a_viewer_cannot_answer(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from tik.db.enums import Role
    from tik.db.models import Membership, User

    account = make(client)
    with database(client).sessions() as session:
        user = User(email="v@example.com", name="v", oidc_issuer=GOOGLE_ISSUER, oidc_sub="sub-v")
        session.add(user)
        session.flush()
        session.add(Membership(user_id=user.id, portfolio_id=1, role=Role.VIEW))
        session.commit()
        user_id = user.id
    monkeypatch.setattr(
        "tik.api.deps.identify", lambda session, _r=None: session.get(User, user_id)
    )
    assert closed(client)[0]["open"] is True  # a viewer reads the question
    error(answer(client, account, True), 403, "forbidden")
    error(client.delete(f"/api/health/closed/{account}"), 403, "forbidden")


def test_the_answer_changes_no_figure(client: TestClient) -> None:
    make(client)
    params = {"end": "2026-06-30"}
    paths = ["summary", "returns", "value-series", "costs"]

    def figures() -> dict[str, Any]:
        return {p: client.get(f"/api/analytics/{p}", params=params).json() for p in paths} | {
            "allocation": client.get(
                "/api/analytics/allocation", params={"day": "2025-10-31"}
            ).json(),
            "transfers": client.get("/api/health/transfers").json(),
            "transactions": client.get("/api/transactions").json(),
        }

    before = figures()
    assert all(isinstance(v, dict | list) for v in before.values())
    assert answer(client, 1, True).status_code == 204
    assert figures() == before
    assert client.delete("/api/health/closed/1").status_code == 204
    assert answer(client, 1, False).status_code == 204
    assert figures() == before


# --- pensions ---------------------------------------------------------------------------------


def pension(client: TestClient, closing: str, *, name: str = "Pension") -> int:
    from ..test_track_estimate import pension_account, report

    with database(client).sessions() as session:
        portfolio = session.get(Portfolio, 1)
        assert portfolio is not None
        account = pension_account(session, portfolio, name)
        report(session, account, date(2025, 1, 1), date(2025, 9, 30), closing,
               deposits=[(date(2025, 3, 10), "1000.00")], opening="0")  # fmt: skip
        session.commit()
        return account.id


def test_a_pension_closing_at_zero_asks_and_a_tiny_balance_doesnt(client: TestClient) -> None:
    empty = pension(client, "0.00")
    pension(client, "250.00", name="Not empty")
    assert closed(client) == [
        {"account_id": empty, "data_as_of": "2025-09-30", "answer": None, "open": True}
    ]
    assert answer(client, empty, True, date(2025, 9, 30)).status_code == 204
    h = health(client, empty)
    assert (h["closed"], h["stale"], h["due_by"]) == (True, False, None)


def test_freshness_of_a_closed_account_is_one_value(client: TestClient) -> None:
    account = make(client)
    answer(client, account, True)
    with database(client).sessions() as session:
        stored = session.get(Account, account)
        assert stored is not None
        f = account_freshness(account_health(session, stored), TODAY)
        assert (f.closed, f.stale, f.due_by, f.due_through, f.data_as_of) == (
            True, False, None, None, END,
        )  # fmt: skip


# --- rows after the data ----------------------------------------------------------------------

CORRECTION = "\n".join(
    [
        "tik manual history,1",
        "institution,otsar",
        "kind,correction",
        "",
        "date,action,security,name,quantity,price,currency,amount,fee,tax,note",
        "{day},buy,{number},Fund,5,100,ILS,,,,left out of the export",
        "",
    ]
).encode("utf-8-sig")


def stage_correction(client: TestClient, account: int, day: str) -> None:
    """A manual correction through the real stage and commit: it adds rows, never coverage."""
    from tik.config import get_settings
    from tik.importers.base import ReportFile
    from tik.ingest.staging import ImportService

    with database(client).sessions() as session:
        number = session.query(Security).one().tase_number
        text = CORRECTION.decode("utf-8-sig").format(day=day, number=number)
        svc = ImportService(session, get_settings(), 1, today=TODAY)
        imp = svc.stage(ReportFile("fix.csv", text.encode("utf-8-sig")))
        svc.update(imp.id, account_id=account)
        svc.commit(imp.id)
        session.commit()


def test_a_correction_dated_after_the_data_means_not_known_empty(client: TestClient) -> None:
    account = make(client)
    assert asks(client, account)
    stage_correction(client, account, "15/12/2025")
    assert closed(client) == []
    assert health(client, account)["data_as_of"] == "2025-10-31"  # no coverage of its own


def test_a_correction_after_a_yes_reopens_the_account(client: TestClient) -> None:
    account = make(client)
    assert answer(client, account, True).status_code == 204
    assert health(client, account)["closed"] is True
    stage_correction(client, account, "15/12/2025")
    h = health(client, account)
    assert (h["closed"], h["stale"]) == (False, True)
    error(answer(client, account, True), 409, "not_empty")


def test_a_pension_with_a_row_after_its_zero_report_is_not_known_empty(client: TestClient) -> None:
    empty = pension(client, "0.00")
    assert asks(client, empty)
    answer(client, empty, True, date(2025, 9, 30))
    with database(client).sessions() as session:
        stored = session.get(Account, empty)
        imp = session.query(Import).filter_by(account_id=empty).one()
        assert stored is not None
        row(session, stored, imp, date(2025, 11, 5), TransactionType.CASH_DEPOSIT, "40")
        session.commit()
    assert health(client, empty)["closed"] is False and closed(client) == []


def test_rows_tik_estimated_after_a_zero_pension_dont_break_it(client: TestClient) -> None:
    empty = pension(client, "0.00")
    with database(client).sessions() as session:
        stored = session.get(Account, empty)
        imp = session.query(Import).filter_by(account_id=empty).one()
        assert stored is not None
        row(session, stored, imp, date(2025, 11, 30), TransactionType.FUND_RETURN, "0")
        tx = session.query(Transaction).order_by(Transaction.id.desc()).first()
        assert tx is not None
        tx.raw_json = {"estimate": "track months"}
        session.commit()
    assert asks(client, empty)
