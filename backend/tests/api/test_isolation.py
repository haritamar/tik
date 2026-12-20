"""Isolation rules from the security review (old#150): shared security data is changed by admins
only, and an account number held in one portfolio is no business of another."""

# ruff: noqa: F811  (fixtures imported from test_auth)
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik.db.enums import (
    AccountKind,
    CashModel,
    ClaimField,
    CurrencySource,
    ImportStatus,
    Institution,
    Role,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    Membership,
    Portfolio,
    Price,
    Security,
    SecurityClaimSource,
    User,
)
from tik.ingest import claims

from ..analytics.helpers import Book
from .test_auth import EMAIL, FakeProvider, as_admin, client, db, fake, hosted  # noqa: F401
from .test_routes import error

pytestmark = pytest.mark.postgres  # access control

BOSS = "boss@example.com"


def _security(client: TestClient) -> tuple[int, int]:
    """A portfolio (the first one, so `as_admin` joins it) holding one security."""
    with db(client).sessions() as session:
        b = Book(session)
        sec = b.security("5555555", {})
        b.add(b.account, sec, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
        session.commit()
        return b.portfolio.id, sec.id


EDITS: list[tuple[str, str, dict[str, Any]]] = [
    ("patch", "", {"ticker": "SPY"}),
    ("post", "/prices", {"date": "2025-01-15", "close": "1", "confirm": True}),
    ("post", "/splits", {"date": "2025-01-20", "ratio": "100"}),
    ("delete", "/splits/2025-01-20", {}),
    ("put", "/fund", {"fee_pct": "0.5"}),
    ("delete", "/fund", {}),
    ("put", "/classification", {"asset_class": "bonds"}),
]


def test_shared_security_edits_are_for_admins_only(
    client: TestClient,
    fake: FakeProvider,
) -> None:
    pid, sid = _security(client)
    as_admin(client, fake, EMAIL)  # a manager of the portfolio, not an admin
    headers = {"X-Tik-Portfolio": str(pid)}
    for method, tail, body in EDITS:
        resp = client.request(
            method, f"/api/securities/{sid}{tail}", headers=headers, json=body or None
        )
        error(resp, 403, "admin_only")
    # Reading stays open to the manager.
    assert client.get("/api/securities", headers=headers).status_code == 200
    with db(client).sessions() as s:
        sec = s.get_one(Security, sid)
        assert sec.ticker is None
        assert s.scalars(select(Price).where(Price.security_id == sid)).first() is None
    client.post("/api/auth/logout")
    as_admin(client, fake, BOSS)
    resp = client.patch(f"/api/securities/{sid}", headers=headers, json={"ticker": "SPY"})
    assert resp.status_code == 200 and resp.json()["ticker"] == "SPY"


def test_the_local_user_still_edits_securities() -> None:
    """Locally the built-in user is an admin: nothing changes for a local install."""
    from tik.api.main import create_app

    with TestClient(create_app()) as local:
        with db(local).sessions() as session:
            b = Book(session)
            sec = b.security("5555555", {})
            b.add(b.account, sec, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
            session.commit()
            sid = sec.id
        assert local.patch(f"/api/securities/{sid}", json={"ticker": "SPY"}).status_code == 200


def test_currency_questions_of_every_portfolio_go_to_the_admin(
    client: TestClient, fake: FakeProvider
) -> None:
    """A security of unknown currency is asked about by name, never whose it is (old#340)."""
    as_admin(client, fake, BOSS)  # their own portfolio, "Mine", holds none of these
    with db(client).sessions() as session:
        b = Book(session)
        assert b.portfolio.name != "Mine"
        traded, known, coin = (b.security(n, {}) for n in ("5555555", "6666666", "7777777"))
        held, unused = (
            Security(tase_number=n, name=f"Fund {n}", kind=SecurityKind.ETF, currency=None,
                     price_unit=known.price_unit)
            for n in ("8888888", "9999999")
        )  # fmt: skip
        session.add_all([held, unused])
        session.flush()
        for sec in (traded, traded, known, coin):
            b.add(b.account, sec, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
        traded.currency = traded.currency_source = coin.currency = None
        coin.kind = SecurityKind.CASH
        import_id = session.scalars(
            select(Import.id).where(Import.account_id == b.account.id)
        ).one()
        session.add(
            HoldingsSnapshot(account_id=b.account.id, security_id=held.id, as_of=date(2025, 1, 31),
                             import_id=import_id, quantity=Decimal(1))
        )  # fmt: skip
        session.commit()
        tid, hid, kid, cid = traded.id, held.id, known.id, coin.id
        names = {tid: traded.name, hid: held.name}
    url = "/api/admin/currency-questions"
    # Once each, with the name and nothing about the portfolio; not the unused one, nor cash.
    assert client.get(url).json() == [
        {"security_id": i, "name": names[i], "display_names": {"he": names[i], "en": names[i]}}
        for i in (tid, hid)
    ]

    error(client.post(f"{url}/{tid}", json={"currency": "XYZ"}), 422, "bad_currency")
    error(client.post(f"{url}/99999", json={"currency": "USD"}), 404, "security_not_found")
    error(client.post(f"{url}/{cid}", json={"currency": "USD"}), 404, "security_not_found")
    error(client.post(f"{url}/{kid}", json={"currency": "EUR"}), 409, "currency_answered")
    assert client.post(f"{url}/{tid}", json={"currency": " usd "}).status_code == 204
    assert client.post(f"{url}/{tid}", json={"currency": "USD"}).status_code == 204  # again: same
    error(client.post(f"{url}/{tid}", json={"currency": "EUR"}), 409, "currency_answered")
    # A wrong pick is corrected by naming it; a stale one, or a report's currency, is kept.
    fix = {"currency": "EUR", "replaces": "USD"}
    assert client.post(f"{url}/{tid}", json=fix).status_code == 204
    stale = {"currency": "GBP", "replaces": "USD"}
    error(client.post(f"{url}/{tid}", json=stale), 409, "currency_answered")
    with db(client).sessions() as s:
        s.get_one(Security, tid).currency_source = CurrencySource.REPORT
        s.commit()
    back = {"currency": "USD", "replaces": "EUR"}
    error(client.post(f"{url}/{tid}", json=back), 409, "currency_answered")
    assert [q["security_id"] for q in client.get(url).json()] == [hid]
    assert client.post(f"{url}/{hid}", json={"currency": "USD"}).status_code == 204
    with db(client).sessions() as s:
        found = [s.get_one(Security, i) for i in (tid, hid)]
        assert [(x.currency, x.currency_source) for x in found] == [
            ("EUR", CurrencySource.REPORT),
            ("USD", CurrencySource.MANUAL),
        ]

    client.post("/api/auth/logout")
    as_admin(client, fake, EMAIL)  # a manager, not an admin
    error(client.get(url), 403, "admin_only")
    error(client.post(f"{url}/{hid}", json={"currency": "USD"}), 403, "admin_only")


def _asked(session: Session, b: Book, theirs: Portfolio, sec: Security, field: ClaimField,
           value: str) -> int:  # fmt: skip
    """`theirs` holds `sec` too, through an import whose report says `value`."""
    account = session.scalar(select(Account).where(Account.portfolio_id == theirs.id))
    if account is None:
        account = Account(portfolio_id=theirs.id, institution=Institution.OTSAR,
                          display_name="Secret", account_kind=AccountKind.BANK_SECURITIES,
                          cash_model=CashModel.OUTSIDE, base_currency="ILS")  # fmt: skip
        session.add(account)
        session.flush()
        session.add(Import(portfolio_id=theirs.id, account_id=account.id, file_name="secret.xlsx",
                           file_sha256="5" * 64, raw_path="x", imported_at=datetime.now(UTC),
                           status=ImportStatus.COMMITTED))  # fmt: skip
        session.flush()
    import_id = session.scalars(select(Import.id).where(Import.account_id == account.id)).one()
    session.add(
        HoldingsSnapshot(account_id=account.id, security_id=sec.id, as_of=date(2025, 1, 31),
                         import_id=import_id, quantity=Decimal(4321))
    )  # fmt: skip
    session.flush()
    claims.record(session, sec.id, field, value, import_id)
    found = claims.find(session, sec.id, field, value)
    assert found is not None
    return found.id


def test_what_a_report_says_of_a_shared_security_is_the_admins_question(
    client: TestClient, fake: FakeProvider
) -> None:
    with db(client).sessions() as session:
        b = Book(session)
        fund, same, coinless = (b.security(n, {}) for n in ("5555555", "6666666", "7777777"))
        twin = Security(isin="IL0011111111", name="Twin", currency="ILS",
                        price_unit=fund.price_unit, kind=SecurityKind.ETF)  # fmt: skip
        session.add(twin)
        session.flush()
        for sec in (fund, same, twin, coinless):
            b.add(b.account, sec, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
        coinless.currency = None
        theirs = Portfolio(name="Theirs")
        session.add(theirs)
        session.flush()
        cur = _asked(session, b, theirs, fund, ClaimField.CURRENCY, "USD")
        isin = _asked(session, b, theirs, same, ClaimField.ISIN, "IL0011111111")
        unknown = _asked(session, b, theirs, coinless, ClaimField.CURRENCY, "EUR")
        session.commit()
        first, second, twin_id, fund_id = b.portfolio.id, theirs.id, twin.id, fund.id
    url = "/api/admin/security-questions"

    # Not for the portfolio's manager, who sees nothing of the other's report.
    as_admin(client, fake, EMAIL)
    error(client.get(url), 403, "admin_only")
    mine = {"X-Tik-Portfolio": str(first)}
    assert all(s["checked"] == [] for s in client.get("/api/securities", headers=mine).json())
    with db(client).sessions() as s:  # the importer: what their own report said, and nothing more
        uid = s.scalars(select(User.id).where(User.email == EMAIL)).one()
        s.add(Membership(user_id=uid, portfolio_id=second, role=Role.VIEW))
        s.commit()
    listed = client.get("/api/securities", headers={"X-Tik-Portfolio": str(second)}).json()
    assert {s["id"]: s["checked"] for s in listed}[fund_id] == [
        {"field": "currency", "value": "USD"}
    ]
    assert twin_id not in [s["id"] for s in listed]

    client.post("/api/auth/logout")
    as_admin(client, fake, BOSS)
    resp = client.get(url)
    found = {q["id"]: q for q in resp.json()}
    assert list(found) == [cur, isin, unknown]
    assert found[cur] == {
        "id": cur, "security_id": fund_id, "name": "S5555555", "tase_number": "5555555",
        "display_names": {"he": "S5555555", "en": "S5555555"},
        "isin": None, "symbol": None, "field": "currency", "stored": "ILS", "reported": "USD",
        "merge": None, "status": "pending", "previous": None, "settles_kind": None, "links": [],
    }  # fmt: skip
    assert found[isin]["merge"] == {
        "security_id": twin_id, "name": "Twin", "tase_number": None, "symbol": None,
        "display_names": {"he": "Twin", "en": "Twin"},
        "transactions": 1, "holdings": 0, "prices": 0, "kind": "etf", "merges_as": None,
    }  # fmt: skip
    for secret in ("secret", "Secret", "Theirs", "4321", "portfolio"):
        assert secret not in resp.text
    # Asked once: not also as a security whose currency nobody stated.
    assert client.get("/api/admin/currency-questions").json() == []

    def answer(i: int, what: str, stored: str | None, other: int | None = None) -> Any:
        body = {"answer": what, "stored": stored, "merges_with": other}
        return client.post(f"{url}/{i}", json=body)

    error(answer(cur, "accept", "EUR"), 409, "question_changed")
    error(answer(isin, "accept", None), 409, "question_changed")
    error(answer(999, "keep", None), 409, "question_closed")
    error(client.delete(f"{url}/999/answer"), 409, "question_closed")
    error(client.delete(f"{url}/{cur}/answer"), 409, "cannot_undo")  # not answered yet
    assert answer(cur, "accept", "ILS").status_code == 204
    error(answer(cur, "accept", "ILS"), 409, "question_closed")
    assert answer(unknown, "keep", None).status_code == 204
    assert [q["security_id"] for q in client.get("/api/admin/currency-questions").json()]
    assert answer(isin, "accept", None, twin_id).status_code == 204
    error(client.delete(f"{url}/{isin}/answer"), 409, "cannot_undo")
    left = {q["id"]: (q["status"], q["previous"]) for q in client.get(url).json()}
    assert left == {cur: ("accepted", "ILS"), unknown: ("kept", None)}
    assert client.delete(f"{url}/{cur}/answer").status_code == 204
    assert client.get(url).json()[0]["id"] == cur
    with db(client).sessions() as s:
        assert s.get_one(Security, fund_id).currency == "ILS" and s.get(Security, twin_id) is None


def test_a_currency_question_says_the_kind_it_settles(
    client: TestClient, fake: FakeProvider
) -> None:
    with db(client).sessions() as session:
        b = Book(session)
        fund = b.security("5555555", {})
        b.add(b.account, fund, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
        theirs = Portfolio(name="Theirs")
        session.add(theirs)
        session.flush()
        claim = _asked(session, b, theirs, fund, ClaimField.CURRENCY, "USD")
        source = session.scalars(select(SecurityClaimSource.import_id)).one()
        claims.record(session, fund.id, ClaimField.KIND, "bond", source)
        session.commit()
        fund_id, kind = fund.id, fund.kind.value
    as_admin(client, fake, BOSS)
    url = "/api/admin/security-questions"
    [asked] = client.get(url).json()
    assert (asked["id"], asked["settles_kind"]) == (claim, "bond")
    body = {"answer": "accept", "stored": "ILS", "merges_with": None}
    error(client.post(f"{url}/{claim}", json=body), 409, "question_changed")  # wasn't told
    body["settles_kind"] = "bond"
    assert client.post(f"{url}/{claim}", json=body).status_code == 204
    answered = {q["field"]: q for q in client.get(url).json()}
    assert (answered["kind"]["stored"], answered["kind"]["previous"]) == ("bond", kind)
    assert answered["currency"]["settles_kind"] == "bond"  # undoing takes it back
    assert answered["kind"]["settles_kind"] is None
    assert client.delete(f"{url}/{claim}/answer").status_code == 204
    with db(client).sessions() as s:
        assert s.get_one(Security, fund_id).kind.value == kind


def test_a_merge_question_says_the_kind_that_stays_when_the_two_differ(
    client: TestClient, fake: FakeProvider
) -> None:
    """The report's number is a security of its own, a bond; the one with the ISIN is an ETF."""
    with db(client).sessions() as session:
        b = Book(session)
        numbered = b.security("5555555", {})
        numbered.kind = SecurityKind.BOND
        twin = Security(isin="IL0011111111", name="Twin", currency="ILS",
                        price_unit=numbered.price_unit, kind=SecurityKind.ETF)  # fmt: skip
        theirs = Portfolio(name="Theirs")
        session.add_all([twin, theirs])
        session.flush()
        b.add(b.account, twin, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
        claim = _asked(session, b, theirs, numbered, ClaimField.ISIN, "IL0011111111")
        session.commit()
        numbered_id, twin_id = numbered.id, twin.id
    as_admin(client, fake, BOSS)
    url = "/api/admin/security-questions"
    [asked] = client.get(url).json()
    assert (asked["merge"]["kind"], asked["merge"]["merges_as"]) == ("etf", "bond")
    body = {"answer": "accept", "stored": None, "merges_with": twin_id}
    error(client.post(f"{url}/{claim}", json=body), 409, "question_changed")  # wasn't told
    with db(client).sessions() as s:  # nothing was merged
        assert s.get_one(Security, twin_id).kind is SecurityKind.ETF
    body["merges_as"] = "bond"
    assert client.post(f"{url}/{claim}", json=body).status_code == 204
    with db(client).sessions() as s:
        assert s.get(Security, twin_id) is None
        assert s.get_one(Security, numbered_id).kind is SecurityKind.BOND


def test_a_currency_the_admin_kept_shows_only_where_the_report_stated_another(
    client: TestClient, fake: FakeProvider
) -> None:
    with db(client).sessions() as session:
        b = Book(session)
        fund = b.security("5555555", {})
        b.add(b.account, fund, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
        theirs = Portfolio(name="Theirs")
        session.add(theirs)
        session.flush()
        claim = _asked(session, b, theirs, fund, ClaimField.CURRENCY, "USD")
        session.commit()
        first, second = b.portfolio.id, theirs.id
    as_admin(client, fake, BOSS)
    url = f"/api/admin/security-questions/{claim}"
    body = {"answer": "keep", "stored": "ILS", "merges_with": None}
    assert client.post(url, json=body).status_code == 204
    client.post("/api/auth/logout")
    as_admin(client, fake, EMAIL)
    with db(client).sessions() as s:
        uid = s.scalars(select(User.id).where(User.email == EMAIL)).one()
        s.add(Membership(user_id=uid, portfolio_id=second, role=Role.VIEW))
        s.commit()

    def listed(portfolio: int) -> tuple[str, list[str], list[object]]:
        [fund] = client.get("/api/securities", headers={"X-Tik-Portfolio": str(portfolio)}).json()
        return fund["currency"], fund["overruled_currencies"], fund["checked"]

    assert listed(second) == ("ILS", ["USD"], [])
    assert listed(first) == ("ILS", [], [])


def test_a_merge_an_account_contradicts_answers_merge_conflict(
    client: TestClient, fake: FakeProvider
) -> None:
    with db(client).sessions() as session:
        b = Book(session)
        one = b.security("5555555", {})
        two = Security(isin="IL0011111111", name="Twin", currency="ILS",
                       price_unit=one.price_unit, kind=SecurityKind.ETF)  # fmt: skip
        theirs = Portfolio(name="Theirs")
        session.add_all([two, theirs])
        session.flush()
        claim = _asked(session, b, theirs, one, ClaimField.ISIN, "IL0011111111")
        snap = session.scalars(select(HoldingsSnapshot)).one()
        session.add(HoldingsSnapshot(account_id=snap.account_id, security_id=two.id,
                                     as_of=snap.as_of, import_id=snap.import_id,
                                     quantity=Decimal(1)))  # fmt: skip
        session.commit()
        two_id = two.id
    as_admin(client, fake, BOSS)
    body = {"answer": "accept", "stored": None, "merges_with": two_id}
    error(client.post(f"/api/admin/security-questions/{claim}", json=body), 409, "merge_conflict")
    assert [q["id"] for q in client.get("/api/admin/security-questions").json()] == [claim]


def _new_account(client: TestClient, pid: int, number: str) -> Any:
    return client.post(
        "/api/accounts",
        headers={"X-Tik-Portfolio": str(pid)},
        json={"institution": "otsar", "display_name": "x", "external_account_no": number},
    )


def test_an_account_number_held_elsewhere_answers_as_if_free(
    client: TestClient, fake: FakeProvider
) -> None:
    as_admin(client, fake, EMAIL)
    first = client.post("/api/portfolios", json={"name": "A"}).json()["id"]
    second = client.post("/api/portfolios", json={"name": "B"}).json()["id"]
    assert _new_account(client, first, "123-456").status_code == 201
    assert _new_account(client, second, "123-456").status_code == 201  # no oracle, no squatting
    error(_new_account(client, second, "123-456"), 409, "account_number_taken")  # own portfolio
    with db(client).sessions() as s:
        found = s.scalars(select(Account).where(Account.external_account_no == "123-456")).all()
        assert {a.portfolio_id for a in found} == {first, second}


def test_the_database_keeps_a_number_unique_within_a_portfolio_only(
    client: TestClient, fake: FakeProvider
) -> None:
    as_admin(client, fake, EMAIL)
    with db(client).sessions() as s:
        a, b = Portfolio(name="A"), Portfolio(name="B")
        s.add_all([a, b])
        s.flush()

        def account(portfolio: Portfolio) -> Account:
            return Account(
                portfolio_id=portfolio.id, institution=Institution.OTSAR, display_name="x",
                external_account_no="9", account_kind=AccountKind.BANK_SECURITIES,
                cash_model=CashModel.OUTSIDE, base_currency="ILS",
            )  # fmt: skip

        s.add_all([account(a), account(b)])
        s.commit()
        s.add(account(a))
        with pytest.raises(IntegrityError):
            s.commit()
