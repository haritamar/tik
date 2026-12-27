"""Suggested changes to a security's shared data (#308; docs/plan/21, "Suggestions for shared
security data"): anyone who manages a portfolio that holds it sends a value, an admin decides, and
neither hears of the other. Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from itertools import count
from threading import Thread
from typing import Any

import pytest
from sqlalchemy import delete, select, update

from tik import shared_facts, suggestions
from tik.db.enums import (
    AccountKind,
    AssetClass,
    CashModel,
    ClaimField,
    ClaimStatus,
    CurrencySource,
    ImportStatus,
    Institution,
    KindSource,
    PriceSource,
    PriceUnit,
    Region,
    Role,
    SecurityKind,
    SplitSource,
    SuggestionField,
    SuggestionStatus,
)
from tik.db.models import (
    Account,
    Connection,
    FundMetadata,
    HoldingsSnapshot,
    Import,
    Membership,
    Portfolio,
    Price,
    Security,
    SecurityClaim,
    SecurityClassification,
    SecuritySplit,
    SecuritySuggestion,
    SecuritySuggestionLink,
    SecuritySuggestionSender,
    User,
)
from tik.ingest import claims
from tik.ingest.merge_securities import merge_security
from tik.marketdata.fund_catalog import managers
from tik.reconcile.fund_questions import asks_ticker
from tik.suggestions import MOST_OPEN

from .connector import Assistant
from .test_auth import db, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid  # noqa: F401 (fixtures)
from .test_connector_reading import result
from .test_people import ADMIN, MANAGER, Browser
from .test_routes import error

pytestmark = pytest.mark.postgres  # access control, locks

PAGE = "https://fund.example.com/fees"
OTHER_PAGE = "https://exchange.example.com/fund/5"
WHY = "The bank told me so in Haifa"
URL = "/api/admin/suggestions"
_hashes = count(1)


def hold(b: Browser, portfolio_id: int, security_id: int, day: date = date(2025, 1, 31)) -> None:
    with db(b.client).sessions.begin() as s:
        account = s.scalar(select(Account).where(Account.portfolio_id == portfolio_id))
        if account is None:
            account = Account(portfolio_id=portfolio_id, institution=Institution.OTSAR,
                              display_name="Secret", cash_model=CashModel.OUTSIDE,
                              account_kind=AccountKind.BANK_SECURITIES,
                              base_currency="ILS")  # fmt: skip
            s.add(account)
            s.flush()
        report = Import(portfolio_id=portfolio_id, account_id=account.id, file_name="secret.xlsx",
                        file_sha256=f"{next(_hashes):064}", raw_path="x",
                        imported_at=datetime.now(UTC), status=ImportStatus.COMMITTED)  # fmt: skip
        s.add(report)
        s.flush()
        s.add(HoldingsSnapshot(account_id=account.id, security_id=security_id, as_of=day,
                               import_id=report.id, quantity=D(4321)))  # fmt: skip


def security(b: Browser, number: str = "5555555", **more: Any) -> int:
    values: dict[str, Any] = {
        "name": "A fund", "kind": SecurityKind.ETF, "currency": "ILS",
        "price_unit": PriceUnit.AGOROT, **more,
    }  # fmt: skip
    with db(b.client).sessions.begin() as s:
        sec = Security(tase_number=number, **values)
        s.add(sec)
        s.flush()
        return sec.id


@pytest.fixture
def fund(a: Assistant) -> int:
    """A fund that the signed-in manager's portfolio holds."""
    sid = security(a.browser)
    hold(a.browser, pid(a.browser), sid)
    return sid


def second(b: Browser, *held: int) -> int:
    """Another person, signed in, with their own portfolio."""
    b.enter(OTHER)
    theirs = b.portfolio("Theirs")
    for sid in held:
        hold(b, theirs, sid)
    return theirs


def send(b: Browser, sid: int, field: str = "fee", value: str = "0.5", **more: Any) -> Any:
    portfolio = more.pop("portfolio", None)
    headers = {} if portfolio is None else {"X-Tik-Portfolio": str(portfolio)}
    body = {"field": field, "value": value, "link": PAGE, "reason": WHY, **more}
    return b.client.post(f"/api/securities/{sid}/suggestions", json=body, headers=headers)


def sent(b: Browser, sid: int, *args: Any, **more: Any) -> dict[str, Any]:
    resp = send(b, sid, *args, **more)
    assert resp.status_code == 201, resp.text
    found: dict[str, Any] = resp.json()
    return found


def details(b: Browser, sid: int) -> dict[str, Any]:
    resp = b.client.get(f"/api/securities/{sid}/suggestions")
    assert resp.status_code == 200, resp.text
    found: dict[str, Any] = resp.json()
    return found


def statuses(b: Browser, sid: int) -> list[str]:
    return [m["status"] for m in details(b, sid)["mine"]]


def asked(b: Browser) -> list[dict[str, Any]]:
    """What the admin is shown, signing them in."""
    b.enter(ADMIN)
    resp = b.client.get(URL)
    assert resp.status_code == 200, resp.text
    found: list[dict[str, Any]] = resp.json()
    return found


def decide(b: Browser, question: dict[str, Any], answer: str) -> Any:
    body = {"answer": answer, "seen": question["seen"]}
    return b.client.post(f"{URL}/{question['id']}", json=body)


def decided(b: Browser, answer: str) -> dict[str, Any]:
    [q] = [q for q in asked(b) if q["status"] == "waiting"]
    assert decide(b, q, answer).status_code == 204
    return q


def earlier(b: Browser, by: timedelta) -> None:
    """Everything sent, that much earlier."""
    with db(b.client).sessions.begin() as s:
        for row in s.scalars(select(SecuritySuggestionSender)):
            row.sent_at -= by
            row.decline_shows_at -= by


def code(resp: Any, expected: str) -> None:
    error(resp, 422, expected)


# --- the admin's side ---------------------------------------------------------------------------


def test_the_admin_sees_the_value_and_links_and_nothing_of_who_sent_it(
    a: Assistant, fund: int
) -> None:
    """The route's whole answer: no person, portfolio, account, amount, reason or count."""
    b = a.browser
    sent(b, fund, link=f"{PAGE}#part")
    theirs = second(b, fund)
    sent(b, fund, link=OTHER_PAGE, reason="Another private reason")
    b.enter(ADMIN)
    answer = b.client.get(URL)
    [q] = answer.json()
    seen = q.pop("seen")
    number = q.pop("id")
    assert q == {
        "security_id": fund, "name": "A fund", "display_names": q["display_names"],
        "tase_number": "5555555", "isin": None, "symbol": None,
        "field": "fee", "stored": None,
        "suggested": {"value": "0.5", "day": None, "unit": None, "currency": None},
        "links": [{"url": f"{PAGE}#part", "domain": "fund.example.com"},
                  {"url": OTHER_PAGE, "domain": "exchange.example.com"}],
        "far_from": None, "status": "waiting", "previous": None,
    }  # fmt: skip
    for secret in (MANAGER, OTHER, "Family", "Theirs", "Secret", "secret", "4321", WHY, "private"):
        assert secret not in answer.text
    # Nor after it was answered.
    assert decide(b, {"id": number, "seen": seen}, "accept").status_code == 204
    after = b.client.get(URL)
    [done] = after.json()
    assert (done["status"], done["links"], done["seen"]) == ("accepted", [], "")
    for secret in (MANAGER, OTHER, "Family", "Theirs", "Secret", "secret", "4321", WHY, "private"):
        assert secret not in after.text
    assert theirs


def test_only_an_admin_sees_or_answers(a: Assistant, fund: int) -> None:
    b = a.browser
    sent(b, fund)
    error(b.client.get(URL), 403, "admin_only")
    with db(b.client).sessions() as s:
        [number] = s.scalars(select(SecuritySuggestion.id))
    body = {"answer": "accept", "seen": "x"}
    error(b.client.post(f"{URL}/{number}", json=body), 403, "admin_only")
    error(b.client.delete(f"{URL}/{number}/answer"), 403, "admin_only")


def price(**more: Any) -> dict[str, Any]:
    return {"value": "12.50", "day": "2025-02-03", "unit": "agorot", **more}


CHANGES: list[tuple[str, dict[str, Any]]] = [
    ("ticker", {"value": "abc.ta"}),
    ("price", price()),
    ("split", {"value": "10.0", "day": "2025-02-03"}),
    ("fee", {"value": "0.50"}),
    ("equity", {"value": "60"}),
    ("fx", {"value": "-5"}),
    ("bonds", {"value": "0"}),
    ("asset_class", {"value": "guaranteed_bonds"}),
    ("region", {"value": "israel"}),
    ("style", {"value": "size"}),
    ("manager", {"value": managers()[0]}),
]


def stored(b: Browser, sid: int) -> list[Any]:
    """Everything tik keeps about the security that an admin can enter."""
    found: list[Any] = []
    with db(b.client).sessions() as s:
        for model in (Security, Price, SecuritySplit, FundMetadata, SecurityClassification):
            key = model.id if model is Security else model.security_id  # type: ignore[attr-defined]
            for row in s.scalars(select(model).where(key == sid)):
                found.append({c.key: getattr(row, c.key) for c in model.__table__.columns
                              if c.key != "updated_at"})  # fmt: skip
    return found


@pytest.mark.parametrize(("field", "body"), CHANGES, ids=[f for f, _ in CHANGES])
def test_each_fact_changes_when_accepted_not_before_and_back(
    a: Assistant, fund: int, field: str, body: dict[str, Any]
) -> None:
    b = a.browser
    before = stored(b, fund)
    [mine] = sent(b, fund, field, **body)["mine"]
    assert mine["status"] == "waiting" and stored(b, fund) == before
    q = decided(b, "accept")
    after = stored(b, fund)
    assert after != before
    with db(b.client).sessions() as s:
        sec = s.get_one(Security, fund)
        fact = shared_facts.Fact(
            q["suggested"]["value"],
            q["suggested"]["day"] and date.fromisoformat(q["suggested"]["day"]),
            q["suggested"]["unit"] and PriceUnit(q["suggested"]["unit"]),
            q["suggested"]["currency"],
        )
        assert shared_facts.entered(s, sec, SuggestionField(field), fact)
    [done] = b.client.get(URL).json()
    assert done["status"] == "accepted" and done["stored"] == done["suggested"] == q["suggested"]
    assert done["previous"] == q["stored"]
    b.enter(MANAGER)
    assert statuses(b, fund) == ["accepted"]
    code(send(b, fund, field, **body), "already_known")
    b.enter(ADMIN)
    assert b.client.delete(f"{URL}/{q['id']}/answer").status_code == 204
    assert stored(b, fund) == before
    [again] = b.client.get(URL).json()
    assert again["status"] == "waiting"
    b.enter(MANAGER)
    assert statuses(b, fund) == ["waiting"]


def test_a_currency_is_the_admins_and_replaces_the_question_about_it(a: Assistant) -> None:
    b = a.browser
    sid = security(b, currency=None)
    hold(b, pid(b), sid)
    assert "price" not in details(b, sid)["fields"]
    code(send(b, sid, "price", **price()), "no_currency")
    b.enter(ADMIN)
    assert [q["security_id"] for q in b.client.get("/api/admin/currency-questions").json()] == [sid]
    b.enter(MANAGER)
    code(send(b, sid, "currency", "XYZ"), "bad_currency")
    sent(b, sid, "currency", " usd ")
    q = decided(b, "decline")  # one question, asked as the suggestion
    assert q["suggested"]["value"] == "USD"
    assert len(b.client.get("/api/admin/currency-questions").json()) == 1  # asked again
    assert b.client.delete(f"{URL}/{q['id']}/answer").status_code == 204
    assert b.client.get("/api/admin/currency-questions").json() == []
    decided(b, "accept")
    with db(b.client).sessions() as s:
        sec = s.get_one(Security, sid)
        assert (sec.currency, sec.currency_source) == ("USD", CurrencySource.MANUAL)
    # A report states it meanwhile: it can't be changed back, and isn't suggested any more.
    with db(b.client).sessions.begin() as s:
        s.get_one(Security, sid).currency_source = CurrencySource.REPORT
    error(b.client.delete(f"{URL}/{q['id']}/answer"), 409, "cannot_undo")
    b.enter(MANAGER)
    code(send(b, sid, "currency", "ILS"), "currency_known")


def test_figures_beside_the_suggested_one_stay(a: Assistant, fund: int) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        s.add(FundMetadata(security_id=fund, is_manual=True, mgmt_fee_pct=D("0.3"),
                           ter_pct=D("0.4"), equity_exposure_pct=D(70), as_of=date(2025, 1, 1),
                           source="Leaflet", source_url="https://old.example.com/"))  # fmt: skip
        s.add(SecurityClassification(security_id=fund, asset_class=AssetClass.STOCKS,
                                     manager="Somebody", guaranteed=False,
                                     updated_at=datetime.now(UTC)))  # fmt: skip
    before = stored(b, fund)
    sent(b, fund, "fee", "0.5")
    sent(b, fund, "asset_class", "guaranteed_bonds")
    fee, kind = asked(b)
    assert (fee["stored"]["value"], kind["stored"]["value"]) == ("0.4", "stocks")
    for q in (fee, kind):
        assert decide(b, q, "accept").status_code == 204
    with db(b.client).sessions() as s:
        row = s.get_one(FundMetadata, fund)
        assert (row.ter_pct, row.mgmt_fee_pct, row.equity_exposure_pct) == (D("0.5"), None, D(70))
        # The link isn't kept where everyone who holds the security reads.
        assert (row.source, row.source_url, row.as_of) == (None, None, None)
        tag = s.get_one(SecurityClassification, fund)
        assert (tag.asset_class, tag.guaranteed, tag.manager) == (
            AssetClass.BONDS, True, "Somebody")  # fmt: skip
    for q in (fee, kind):
        assert b.client.delete(f"{URL}/{q['id']}/answer").status_code == 204
    assert stored(b, fund) == before


def test_what_was_entered_by_hand_before_comes_back(a: Assistant) -> None:
    b = a.browser
    day = date(2025, 2, 3)
    sid = security(b, ticker="OLD.TA")
    hold(b, pid(b), sid)
    with db(b.client).sessions.begin() as s:
        s.add(Price(security_id=sid, date=day, source=PriceSource.MANUAL, close=D(13),
                    currency="ILS", unit=PriceUnit.MAJOR))  # fmt: skip
        s.add(SecuritySplit(security_id=sid, date=day, ratio=D(2), source=SplitSource.MANUAL))
    before = stored(b, sid)
    sent(b, sid, "ticker", "NEW.TA")
    sent(b, sid, "price", **price(value="1250"))
    sent(b, sid, "split", "10", day="2025-02-03")
    waiting = asked(b)
    assert [q["stored"]["value"] for q in waiting] == ["OLD.TA", "13", "2"]
    for q in waiting:
        assert decide(b, q, "accept").status_code == 204
    for q in waiting[::-1]:
        assert b.client.delete(f"{URL}/{q['id']}/answer").status_code == 204
    after = stored(b, sid)
    assert after[0] == before[0] and after[-1] == before[-1]
    assert {str(r) for r in before} <= {str(r) for r in after}


def test_a_fund_of_several_classes_says_mixed(a: Assistant, fund: int) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        s.add(FundMetadata(security_id=fund, is_manual=True, equity_exposure_pct=D(60),
                           bond_exposure_pct=D(40)))  # fmt: skip
    sent(b, fund, "asset_class", "stocks")
    [q] = asked(b)
    assert q["stored"]["value"] == "mixed"


def test_funder_prices_need_a_number_of_the_exchange(a: Assistant, fund: int) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        s.get_one(Security, fund).ticker = "ABC"
    sent(b, fund, "ticker", "funder")
    bare = security(b, "", isin="IE00000000X1")
    with db(b.client).sessions.begin() as s:
        s.get_one(Security, bare).tase_number = None
    hold(b, pid(b), bare)
    code(send(b, bare, "ticker", "funder"), "bad_ticker")


def test_a_source_given_to_the_fee_since_stays(a: Assistant, fund: int) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        s.add(FundMetadata(security_id=fund, is_manual=True, mgmt_fee_pct=D("0.4"), source="Old"))
    sent(b, fund)
    q = decided(b, "accept")
    with db(b.client).sessions.begin() as s:
        s.get_one(FundMetadata, fund).source = "New"
    assert b.client.delete(f"{URL}/{q['id']}/answer").status_code == 204
    with db(b.client).sessions() as s:
        row = s.get_one(FundMetadata, fund)
        assert (row.mgmt_fee_pct, row.ter_pct, row.source) == (D("0.4"), None, "New")


def test_a_suggestion_ends_when_it_can_no_longer_be_entered(a: Assistant, fund: int) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        s.get_one(Security, fund).ticker = "ABC"
    sent(b, fund, "ticker", "funder")
    sent(b, fund, "price", **price())
    with db(b.client).sessions.begin() as s:
        sec = s.get_one(Security, fund)
        sec.tase_number, sec.isin, sec.currency = None, "IE00000000X1", "USD"
    assert statuses(b, fund) == ["ended", "ended"]
    assert asked(b) == []


def test_a_link_declined_before_isnt_asked_about_again(a: Assistant, fund: int) -> None:
    """Somebody's new source asks again; going back to the declined one leaves nothing to ask."""
    b = a.browser
    sent(b, fund)
    decided(b, "decline")
    second(b, fund)
    sent(b, fund, link=OTHER_PAGE)
    sent(b, fund)
    assert statuses(b, fund) == ["waiting"]
    assert asked(b) == []


def test_a_value_changed_again_since_isnt_taken_back(a: Assistant, fund: int) -> None:
    b = a.browser
    sent(b, fund)
    q = decided(b, "accept")
    with db(b.client).sessions.begin() as s:
        s.get_one(FundMetadata, fund).ter_pct = D("0.7")
    assert b.client.get(URL).json() == []
    error(b.client.delete(f"{URL}/{q['id']}/answer"), 409, "cannot_undo")
    error(b.client.delete(f"{URL}/999/answer"), 409, "cannot_undo")
    error(decide(b, {"id": 999, "seen": ""}, "accept"), 409, "question_closed")
    # Whoever sent it may suggest it again, as it isn't what tik has.
    b.enter(MANAGER)
    assert statuses(b, fund) == ["accepted"]
    sent(b, fund)
    assert statuses(b, fund) == ["waiting"]
    [again] = asked(b)
    assert (again["id"], again["stored"]["value"]) == (q["id"], "0.7")


def test_an_answer_is_to_what_was_shown(a: Assistant, fund: int) -> None:
    b = a.browser
    sent(b, fund)
    [q] = asked(b)
    second(b, fund)
    sent(b, fund, link=OTHER_PAGE)  # another source meanwhile
    b.enter(ADMIN)
    error(decide(b, q, "decline"), 409, "question_changed")
    [q] = asked(b)
    with db(b.client).sessions.begin() as s:
        s.add(FundMetadata(security_id=fund, is_manual=True, ter_pct=D("0.9")))
    error(decide(b, q, "accept"), 409, "question_changed")  # tik has another value now
    with db(b.client).sessions.begin() as s:
        s.get_one(FundMetadata, fund).ter_pct = D("0.5")
    error(decide(b, q, "accept"), 409, "question_closed")  # tik learned the same
    assert asked(b) == []
    b.enter(MANAGER)
    assert statuses(b, fund) == ["ended"]


def test_a_price_far_from_the_others_is_said_to_the_admin_alone(a: Assistant, fund: int) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        s.add(Price(security_id=fund, date=date(2025, 2, 2), source=PriceSource.YFINANCE,
                    close=D(1250), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    found = sent(b, fund, "price", **price())
    assert "1250" not in str(found)
    q = decided(b, "accept")
    assert q["far_from"] == {"date": "2025-02-02", "close": "1250", "unit": "agorot",
                             "currency": "ILS"}  # fmt: skip
    # A near one says nothing.
    assert b.client.delete(f"{URL}/{q['id']}/answer").status_code == 204
    b.enter(MANAGER)
    sent(b, fund, "price", **price(value="12.5", unit="major", day="2025-02-04"))
    assert [q["far_from"] is None for q in asked(b)] == [False, True]


def test_a_suggestion_ends_when_no_portfolio_it_came_from_holds_it(a: Assistant, fund: int) -> None:
    b = a.browser
    sent(b, fund)
    second(b, fund)  # somebody else's holding keeps nothing open
    assert len(asked(b)) == 1
    with db(b.client).sessions.begin() as s:
        family = s.scalars(select(Account.id).where(Account.portfolio_id != pid_of(s, "Theirs")))
        s.execute(delete(HoldingsSnapshot).where(HoldingsSnapshot.account_id.in_(family.all())))
    assert asked(b) == []


def pid_of(s: Any, name: str) -> int:
    return int(s.scalars(select(Portfolio.id).where(Portfolio.name == name)).one())


def test_data_counts_the_admins_open_ones(a: Assistant, fund: int) -> None:
    from tik.waiting import admin_questions

    b = a.browser
    sent(b, fund)
    with db(b.client).sessions() as s:
        [number] = s.scalars(select(SecuritySuggestion.id))
        assert f"suggestion:{number}" in [w.key for w in admin_questions(s)]
    decided(b, "decline")
    with db(b.client).sessions() as s:
        assert not any(w.key.startswith("suggestion") for w in admin_questions(s))


# --- the sender's side --------------------------------------------------------------------------


def test_a_decline_shows_a_day_or_two_after_it_was_sent(
    a: Assistant, fund: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = a.browser
    monkeypatch.setattr("tik.suggestions.secrets.randbelow", lambda n: n // 2)
    sent(b, fund)
    decided(b, "decline")
    b.enter(MANAGER)
    assert statuses(b, fund) == ["waiting"]
    sent(b, fund)  # sent again: it looks like one that waits, and isn't asked again
    assert statuses(b, fund) == ["waiting"]
    assert [q["status"] for q in asked(b)] == ["declined"]
    earlier(b, timedelta(hours=35))
    b.enter(MANAGER)
    assert statuses(b, fund) == ["waiting"]
    earlier(b, timedelta(hours=2))
    assert statuses(b, fund) == ["declined"]
    code(send(b, fund), "declined")
    # Another source asks again.
    sent(b, fund, link=OTHER_PAGE)
    assert statuses(b, fund) == ["waiting"]
    [q] = asked(b)
    assert [k["url"] for k in q["links"]] == [OTHER_PAGE]


def test_the_time_of_a_decline_is_between_one_and_two_days() -> None:
    now = datetime.now(UTC)
    waits = [suggestions._shows_at(now) - now for _ in range(200)]
    assert min(waits) >= timedelta(hours=24) and max(waits) <= timedelta(hours=48)
    assert len(set(waits)) > 100


def test_one_declined_before_tells_the_next_sender_nothing(a: Assistant, fund: int) -> None:
    """The answers of a value that nobody sent and of one already declined are the same."""
    b = a.browser
    sent(b, fund)
    decided(b, "decline")
    second(b, fund)
    again = sent(b, fund)
    fresh = sent(b, fund, value="0.6")
    [new, old] = fresh["mine"]
    assert old == again["mine"][0] and old["status"] == new["status"] == "waiting"
    assert old.keys() == new.keys() and new["id"] == old["id"] + 1  # their own rows' ids
    assert [q["suggested"]["value"] for q in asked(b) if q["status"] == "waiting"] == ["0.6"]
    earlier(b, timedelta(hours=48))
    b.enter(OTHER)
    assert statuses(b, fund) == ["waiting", "declined"]


def test_someone_elses_new_source_doesnt_change_what_a_sender_sees(a: Assistant, fund: int) -> None:
    b = a.browser
    sent(b, fund)
    decided(b, "decline")
    earlier(b, timedelta(hours=48))
    second(b, fund)
    sent(b, fund, link=OTHER_PAGE)  # asked again
    b.enter(MANAGER)
    assert statuses(b, fund) == ["declined"]
    q = decided(b, "accept")
    b.enter(MANAGER)
    assert statuses(b, fund) == ["accepted"]
    # Their own link alone is theirs to see beside the value.
    assert [k["url"] for k in details(b, fund)["approved"][0]["links"]] == [PAGE]
    b.enter(ADMIN)
    assert b.client.delete(f"{URL}/{q['id']}/answer").status_code == 204
    b.enter(MANAGER)
    assert statuses(b, fund) == ["declined"]


def test_who_sees_the_source_of_an_approved_value(a: Assistant, fund: int) -> None:
    b = a.browser
    family = pid(b)
    sent(b, fund)
    decided(b, "accept")
    second(b, fund)
    [seen] = details(b, fund)["approved"]
    assert (seen["field"], seen["value"]["value"], seen["links"]) == ("fee", "0.5", [])
    with db(b.client).sessions.begin() as s:
        s.add(Membership(user_id=user(s, ADMIN), portfolio_id=family, role=Role.VIEW))
    b.enter(ADMIN)
    [seen] = details(b, fund)["approved"]
    assert seen["links"] == [{"url": PAGE, "domain": "fund.example.com"}]
    assert details(b, fund)["mine"] == []
    with db(b.client).sessions.begin() as s:  # replaced since: not its source any more
        s.get_one(FundMetadata, fund).ter_pct = D("0.8")
    assert details(b, fund)["approved"] == []


def user(s: Any, email: str) -> int:
    return int(s.scalars(select(User.id).where(User.email == email)).one())


def test_at_most_twenty_wait_for_each_person(
    a: Assistant, fund: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = a.browser
    for n in range(1, MOST_OPEN + 1):
        sent(b, fund, value=f"0.{n:02}1")
    code(send(b, fund, value="3"), "too_many_open")
    sent(b, fund, value="0.011", reason="Better words")  # one of them, again
    second(b, fund)
    sent(b, fund, value="3")  # each person has their own
    # One declined counts until it shows: the count would tell.
    for q in asked(b):
        assert decide(b, q, "decline").status_code == 204
    b.enter(MANAGER)
    code(send(b, fund, value="4"), "too_many_open")
    earlier(b, timedelta(hours=48))
    sent(b, fund, value="4")


def test_another_link_replaces_the_persons_own(a: Assistant, fund: int) -> None:
    """Nobody can fill the admin's card with links."""
    b = a.browser
    for n in range(5):
        found = sent(b, fund, link=f"{PAGE}/{n}")
    assert [m["link"] for m in found["mine"]] == [f"{PAGE}/4"]
    [q] = asked(b)
    assert [k["url"] for k in q["links"]] == [f"{PAGE}/4"]


@pytest.mark.parametrize(
    "link",
    [
        "http://fund.example.com/", "https://fund", "https://10.0.0.1/x", "https://[::1]/x",
        "https://localhost/x", "https://router.local/x", "https://db.internal/x",
        "https://me:pw@fund.example.com/", "https://me@fund.example.com/",
        "https://fund.example.com:8443/", "javascript:alert(1)", "//fund.example.com/x",
        "https://fund.example.com/a b", "https://fund.example.com/\u202e", "fund.example.com",
        "https://fund.example.com\\@evil.example.com/", "https://2130706433/", "",
    ],
)  # fmt: skip
def test_a_link_is_https_on_a_public_host(a: Assistant, fund: int, link: str) -> None:
    code(send(a.browser, fund, link=link), "bad_link")


def test_tik_never_opens_a_link(a: Assistant, fund: int, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("no name is looked up")

    monkeypatch.setattr("socket.getaddrinfo", refuse)
    monkeypatch.setattr("socket.create_connection", refuse)
    sent(a.browser, fund)
    decided(a.browser, "accept")


REFUSED: list[tuple[str, dict[str, Any], str]] = [
    ("ticker", {"value": "two words"}, "bad_ticker"),
    ("price", price(value="-1"), "bad_price"),
    ("price", price(value="lots"), "bad_price"),
    ("price", price(value="1e30"), "bad_price"),
    ("price", price(value="0.0000000000001"), "bad_price"),
    ("price", price(day=None), "bad_date"),
    ("price", price(day="2999-01-01"), "future_date"),
    ("price", price(day="1800-01-01"), "bad_date"),
    ("price", price(day="2024-06-01"), "day_not_needed"),  # before this portfolio held it
    ("split", {"value": "1", "day": "2025-02-03"}, "bad_split"),
    ("split", {"value": "10"}, "bad_date"),
    ("fee", {"value": "11"}, "bad_fee"),
    ("fee", {"value": " "}, "empty_entry"),
    ("equity", {"value": "301"}, "bad_exposure"),
    ("asset_class", {"value": "unclassified"}, "bad_class"),
    ("region", {"value": "moon"}, "bad_region"),
    ("style", {"value": "Dana's"}, "bad_style"),
    ("manager", {"value": "Dana Levi, call 555"}, "unknown_manager"),
]


@pytest.mark.parametrize(("field", "body", "expected"), REFUSED)
def test_a_value_is_checked_as_the_admins_is(
    a: Assistant, fund: int, field: str, body: dict[str, Any], expected: str
) -> None:
    code(send(a.browser, fund, field, **body), expected)
    with db(a.browser.client).sessions() as s:
        assert s.scalars(select(SecuritySuggestion)).first() is None


def test_what_can_be_suggested_depends_on_the_security(a: Assistant, fund: int) -> None:
    b = a.browser
    everything = [f.value for f in SuggestionField if f not in shared_facts.TICKER_ANSWERS]
    found = details(b, fund)
    assert found["fields"] == everything and found["managers"] == list(managers())
    assert "guaranteed_bonds" in found["choices"]["asset_class"]
    share = security(b, "6666666", kind=SecurityKind.STOCK, currency_source=CurrencySource.REPORT)
    coin = security(b, "7777777", kind=SecurityKind.CRYPTO, price_unit=PriceUnit.CRYPTO,
                    currency="USD")  # fmt: skip
    cash = security(b, "8888888", kind=SecurityKind.CASH)
    for sid in (share, coin, cash):
        hold(b, pid(b), sid)
    assert "fee" not in details(b, share)["fields"]
    code(send(b, share, "fee", "1"), "not_a_fund")
    assert {"split", "currency"} & set(details(b, coin)["fields"]) == set()
    code(send(b, coin, "split", "10", day="2025-02-03"), "split_not_supported")
    sent(b, coin, "price", "0.00000012", day="2025-02-03", unit="major")
    [q] = asked(b)
    assert q["suggested"]["unit"] == "crypto" and q["suggested"]["value"] == "0.00000012"
    b.enter(MANAGER)
    code(send(b, cash, "ticker", "ABC"), "not_found")


def test_a_listed_split_stays(a: Assistant, fund: int) -> None:
    b = a.browser
    sent(b, fund, "split", "10", day="2025-02-03")
    with db(b.client).sessions.begin() as s:
        s.add(SecuritySplit(security_id=fund, date=date(2025, 2, 3), ratio=D(5),
                            source=SplitSource.YFINANCE))  # fmt: skip
    code(send(b, fund, "split", "2", day="2025-02-03"), "split_listed")
    assert asked(b) == []
    b.enter(MANAGER)
    assert statuses(b, fund) == ["ended"]


def test_a_waiting_split_ends_once_the_price_source_lists_one_that_day(
    a: Assistant, fund: int
) -> None:
    """The same split or another: neither can be entered any more."""
    b = a.browser
    sent(b, fund, "split", "10", day="2025-02-03")
    sent(b, fund, "split", "4", day="2025-02-04")
    assert len(asked(b)) == 2
    with db(b.client).sessions.begin() as s:
        for day, ratio in ((3, 10), (4, 2)):
            s.add(SecuritySplit(security_id=fund, date=date(2025, 2, day), ratio=D(ratio),
                                source=SplitSource.YFINANCE))  # fmt: skip
    assert asked(b) == []
    b.enter(MANAGER)
    assert statuses(b, fund) == ["ended", "ended"]


def test_only_who_manages_a_portfolio_that_holds_it_may_send(a: Assistant, fund: int) -> None:
    b = a.browser
    family = pid(b)
    theirs = second(b)  # holds nothing
    error(send(b, fund, portfolio=theirs), 404, "security_not_found")
    error(b.client.get(f"/api/securities/{fund}/suggestions"), 404, "security_not_found")
    assert send(b, fund, portfolio=family).status_code in (403, 404)
    with db(b.client).sessions.begin() as s:
        s.add(Membership(user_id=user(s, OTHER), portfolio_id=family, role=Role.VIEW))
    assert send(b, fund, portfolio=family).status_code == 403
    with db(b.client).sessions() as s:
        assert s.scalars(select(SecuritySuggestion)).first() is None


def test_a_person_sees_only_their_own(a: Assistant, fund: int) -> None:
    b = a.browser
    family = pid(b)
    sent(b, fund)
    b.enter(OTHER)
    with db(b.client).sessions.begin() as s:
        s.add(Membership(user_id=user(s, OTHER), portfolio_id=family, role=Role.MANAGE))
    assert details(b, fund)["mine"] == []  # in the same portfolio too


def test_nothing_is_sent_or_answered_during_a_rebuild(
    a: Assistant, fund: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = a.browser
    sent(b, fund)
    [q] = asked(b)
    monkeypatch.setattr("tik.api.guard.rebuild_active", lambda _: True)
    error(decide(b, q, "accept"), 409, "rebuild_running")
    error(b.client.delete(f"{URL}/{q['id']}/answer"), 409, "rebuild_running")
    b.enter(MANAGER)
    error(send(b, fund, value="3"), 409, "rebuild_running")


# --- the ticker question's other answers (#492) ------------------------------------------------


TICKER_ANSWERS = [("kind", "bond"), ("no_ticker", "yes")]


@pytest.fixture
def foreign(a: Assistant) -> int:
    """A security bought abroad whose ticker tik asks for."""
    sid = security(a.browser, "12345678", currency="USD", price_unit=PriceUnit.MAJOR)
    hold(a.browser, pid(a.browser), sid)
    return sid


def asks(b: Browser, sid: int) -> bool:
    """Whether Data asks for the security's ticker, for whoever is signed in."""
    with db(b.client).sessions() as s:
        return asks_ticker(s, s.get_one(Security, sid))


def test_the_ticker_questions_answers_are_offered_while_it_is_asked(
    a: Assistant, foreign: int
) -> None:
    b = a.browser
    answers = [field for field, _ in TICKER_ANSWERS]
    assert details(b, foreign)["fields"][-2:] == answers
    with db(b.client).sessions.begin() as s:
        s.get_one(Security, foreign).found_ticker = "ABC"
    assert not set(answers) & set(details(b, foreign)["fields"])


@pytest.mark.parametrize("answer", ["accept", "decline"])
@pytest.mark.parametrize(("field", "value"), TICKER_ANSWERS)
def test_an_assistant_suggests_an_answer_to_the_ticker_question(
    a: Assistant, foreign: int, field: str, value: str, answer: str
) -> None:
    b = a.browser
    a.connect(pid(b), "prepare")
    before = stored(b, foreign)
    data, _ = result(a, "list_missing")
    [item] = [m for m in data["missing"] if m["kind"] == "no_ticker"]
    assert item["security"]["id"] == foreign and "suggest_security_facts" in item["helps"]
    one = {"security_id": foreign, "fact": field, "value": value}
    [found] = suggest(a, one)
    assert (found["status"], found["says"]) == ("waiting", f"{field.replace('_', ' ')}: {value}")
    assert stored(b, foreign) == before and asks(b, foreign)
    decided(b, answer)
    accepted = answer == "accept"
    assert asks(b, foreign) is not accepted and (stored(b, foreign) == before) is not accepted
    if not accepted:
        assert prepared(a) == {found["id"]: ("waiting", True)}
        earlier(b, timedelta(days=2))
    status = "accepted" if accepted else "declined"
    assert prepared(a) == {found["id"]: (status, False)}
    [again] = suggest(a, one)
    assert again["status"] == "refused"
    assert ("doesn't ask" if accepted else "declined this value") in again["says"]


def test_an_assistant_replaces_and_takes_back_an_answer_to_the_ticker_question(
    a: Assistant, foreign: int
) -> None:
    b = a.browser
    a.connect(pid(b), "prepare")
    replaces: dict[str, str] = {}
    for field, value in (*TICKER_ANSWERS, ("ticker", "ABC"), ("kind", "bond")):
        [found] = suggest(a, {"security_id": foreign, "fact": field, "value": value, **replaces})
        assert found["status"] == "waiting"
        assert waiting(b) == [field]
        replaces = {"replaces": found["id"]}
    data, _ = result(a, "withdraw_suggestion", suggestion_id=found["id"])
    assert "kind: bond" in data["what"]
    assert waiting(b) == [] and asks(b, foreign)


@pytest.mark.parametrize(("field", "value"), TICKER_ANSWERS)
def test_an_assistants_answer_ends_when_the_question_closes_meanwhile(
    a: Assistant, foreign: int, field: str, value: str
) -> None:
    b = a.browser
    a.connect(pid(b), "prepare")
    one = {"security_id": foreign, "fact": field, "value": value}
    [found] = suggest(a, one)
    [q] = asked(b)
    with db(b.client).sessions.begin() as s:
        s.get_one(Security, foreign).found_ticker = "ABC"
    assert waiting(b) == []
    error(decide(b, q, "accept"), 409, "question_closed")
    assert prepared(a) == {found["id"]: ("ended", False)}
    [late] = suggest(a, one)
    assert late["status"] == "refused" and "doesn't ask" in late["says"]


@pytest.mark.parametrize(("field", "value"), TICKER_ANSWERS)
def test_an_answer_accepted_for_a_duplicate_holds_only_where_the_survivor_has_it(
    a: Assistant, foreign: int, field: str, value: str
) -> None:
    """The survivor takes over that there is no ticker, but keeps its own kind."""
    b = a.browser
    stays = security(b, "87654321", currency="USD", price_unit=PriceUnit.MAJOR)
    sent(b, foreign, field, value)
    decided(b, "accept")
    merged(b, foreign, stays)
    asked_again = field == "kind"
    assert asks(b, stays) is asked_again
    assert waiting(b) == ([field] if asked_again else [])
    b.enter(MANAGER)
    assert statuses(b, stays) == ["waiting" if asked_again else "accepted"]


def test_a_kind_the_survivor_has_too_stays_accepted(a: Assistant, foreign: int) -> None:
    b = a.browser
    stays = security(b, "87654321", currency="USD", price_unit=PriceUnit.MAJOR,
                     kind=SecurityKind.BOND, kind_source=KindSource.REPORT)  # fmt: skip
    sent(b, foreign, "kind", "bond")
    decided(b, "accept")
    merged(b, foreign, stays)
    assert waiting(b) == []
    b.enter(MANAGER)
    assert statuses(b, stays) == ["accepted"]


@pytest.mark.parametrize(("field", "value"), TICKER_ANSWERS)
def test_an_answer_to_the_ticker_question_ends_it_and_back(
    a: Assistant, foreign: int, field: str, value: str
) -> None:
    b = a.browser
    before = stored(b, foreign)
    sent(b, foreign, field, value)
    assert stored(b, foreign) == before and asks(b, foreign)
    q = decided(b, "accept")
    assert q["stored"] == (None if field == "no_ticker" else {
        "value": "etf", "day": None, "unit": None, "currency": None})  # fmt: skip
    assert not asks(b, foreign)
    with db(b.client).sessions() as s:
        sec = s.get_one(Security, foreign)
        assert (sec.kind, sec.kind_source, sec.no_ticker) == (
            (SecurityKind.BOND, KindSource.MANUAL, False) if field == "kind"
            else (SecurityKind.ETF, None, True))  # fmt: skip
    b.enter(MANAGER)
    found = details(b, foreign)
    assert [m["status"] for m in found["mine"]] == ["accepted"]
    assert [(f["field"], f["value"]["value"]) for f in found["approved"]] == [(field, value)]
    code(send(b, foreign, field, value), "ticker_not_asked")
    b.enter(ADMIN)
    assert b.client.delete(f"{URL}/{q['id']}/answer").status_code == 204
    assert stored(b, foreign) == before and asks(b, foreign)
    b.enter(MANAGER)
    assert statuses(b, foreign) == ["waiting"]


def test_an_answer_to_the_ticker_question_can_be_declined(a: Assistant, foreign: int) -> None:
    b = a.browser
    before = stored(b, foreign)
    sent(b, foreign, "kind", "bond")
    decided(b, "decline")
    assert stored(b, foreign) == before and asks(b, foreign) and not waiting(b)


def waiting(b: Browser) -> list[str]:
    return [q["field"] for q in asked(b) if q["status"] == "waiting"]


def test_answers_end_once_the_ticker_isnt_asked(a: Assistant, foreign: int) -> None:
    """Whichever way: a ticker found since, another kind, or the other answer."""
    b = a.browser
    for field, value in TICKER_ANSWERS:
        sent(b, foreign, field, value)
    questions = asked(b)
    assert [q["field"] for q in questions] == ["kind", "no_ticker"]
    for closed in ({"found_ticker": "ABC"}, {"kind": SecurityKind.STOCK}):
        with db(b.client).sessions.begin() as s:
            was = {c: getattr(s.get_one(Security, foreign), c) for c in closed}
            s.execute(update(Security).where(Security.id == foreign).values(closed))
        assert waiting(b) == []
        for q in questions:
            error(decide(b, q, "accept"), 409, "question_closed")
        b.enter(MANAGER)
        assert statuses(b, foreign) == ["ended", "ended"]
        with db(b.client).sessions.begin() as s:
            s.execute(update(Security).where(Security.id == foreign).values(was))
    b.enter(ADMIN)
    assert decide(b, questions[1], "accept").status_code == 204
    assert waiting(b) == []


def test_an_answer_changed_again_since_isnt_taken_back(a: Assistant, foreign: int) -> None:
    b = a.browser
    sent(b, foreign, "kind", "bond")
    q = decided(b, "accept")
    with db(b.client).sessions.begin() as s:
        s.execute(update(Security).where(Security.id == foreign).values(kind=SecurityKind.STOCK))
    error(b.client.delete(f"{URL}/{q['id']}/answer"), 409, "cannot_undo")


@pytest.mark.parametrize(("field", "value", "expected"), [
    ("kind", "etf", "bad_kind"), ("no_ticker", "no", "bad_ticker")])  # fmt: skip
def test_only_the_questions_own_answers_are_taken(
    a: Assistant, foreign: int, field: str, value: str, expected: str
) -> None:
    code(send(a.browser, foreign, field, value), expected)


def test_answers_need_the_ticker_question(a: Assistant, foreign: int, fund: int) -> None:
    """A security of the exchange's own number is never asked for its ticker."""
    code(send(a.browser, fund, "kind", "bond"), "ticker_not_asked")


# --- the same as a report says ------------------------------------------------------------------


@pytest.fixture
def claimed(a: Assistant) -> tuple[int, int]:
    """A security whose currency was entered by hand, and a report that states another, which this
    person suggests too."""
    b = a.browser
    sid = security(b, currency="ILS", currency_source=CurrencySource.MANUAL)
    hold(b, pid(b), sid)
    sent(b, sid, "currency", "USD")
    with db(b.client).sessions.begin() as s:
        source = s.scalars(select(Import.id)).first()
        assert source is not None
        claims.record(s, sid, ClaimField.CURRENCY, "USD", source)
        found = claims.find(s, sid, ClaimField.CURRENCY, "USD")
        assert found is not None
        return sid, found.id


@pytest.mark.parametrize("answer", ["accept", "keep"])
def test_what_a_report_says_too_is_one_question(
    a: Assistant, claimed: tuple[int, int], answer: str
) -> None:
    b = a.browser
    sid, claim = claimed
    assert asked(b) == []
    url = "/api/admin/security-questions"
    [q] = b.client.get(url).json()
    assert (q["id"], q["links"]) == (claim, [{"url": PAGE, "domain": "fund.example.com"}])
    body = {"answer": answer, "stored": "ILS", "merges_with": None}
    error(b.client.post(f"{url}/{claim}", json=body), 409, "question_changed")  # no links shown
    body["links"] = [PAGE]
    resp = b.client.post(f"{url}/{claim}", json=body)
    assert resp.status_code == 204, resp.text
    assert b.client.get(URL).json() == []  # changed back there too
    b.enter(MANAGER)
    assert statuses(b, sid) == ["accepted" if answer == "accept" else "waiting"]
    earlier(b, timedelta(hours=48))
    assert statuses(b, sid) == ["accepted" if answer == "accept" else "declined"]
    b.enter(ADMIN)
    assert b.client.delete(f"{url}/{claim}/answer").status_code == 204
    b.enter(MANAGER)
    assert statuses(b, sid) == ["waiting"]
    [q] = [q for q in admin_claims(b) if q["status"] == "pending"]
    assert q["links"]


@pytest.mark.parametrize("answer", ["accept", "keep"])
def test_that_it_is_a_bond_which_a_report_says_too_is_one_question(
    a: Assistant, foreign: int, answer: str
) -> None:
    b = a.browser
    sent(b, foreign, "kind", "bond")
    before = stored(b, foreign)
    with db(b.client).sessions.begin() as s:
        source = s.scalars(select(Import.id)).first()
        assert source is not None
        claims.record(s, foreign, ClaimField.KIND, "bond", source)
    assert asked(b) == []
    [q] = admin_claims(b)
    assert [k["url"] for k in q["links"]] == [PAGE]
    url = f"/api/admin/security-questions/{q['id']}"
    body = {"answer": answer, "stored": "etf", "merges_with": None}
    error(b.client.post(url, json=body), 409, "question_changed")  # no links shown
    assert b.client.post(url, json={**body, "links": [PAGE]}).status_code == 204
    assert b.client.get(URL).json() == []
    earlier(b, timedelta(hours=48))
    b.enter(MANAGER)
    assert statuses(b, foreign) == ["accepted" if answer == "accept" else "declined"]
    b.enter(ADMIN)
    assert b.client.delete(f"{url}/answer").status_code == 204
    assert stored(b, foreign) == before
    b.enter(MANAGER)
    assert statuses(b, foreign) == ["waiting"]


def admin_claims(b: Browser) -> list[dict[str, Any]]:
    b.enter(ADMIN)
    found: list[dict[str, Any]] = b.client.get("/api/admin/security-questions").json()
    return found


# --- merging and deleting -----------------------------------------------------------------------


def test_two_securities_that_become_one_keep_what_was_suggested(a: Assistant, fund: int) -> None:
    b = a.browser
    twin = security(b, "6666666")
    hold(b, pid(b), twin, date(2025, 2, 28))
    sent(b, fund)
    sent(b, twin, link=OTHER_PAGE)  # the same value and person
    sent(b, twin, "region", "israel")
    second(b, twin)
    sent(b, twin, link=PAGE, reason="")
    with db(b.client).sessions.begin() as s:
        merge_security(s, s.get_one(Security, twin), s.get_one(Security, fund))
    with db(b.client).sessions() as s:
        assert len(s.scalars(select(SecuritySuggestion)).all()) == 2
        assert len(s.scalars(select(SecuritySuggestionSender)).all()) == 3
    fee, region = asked(b)
    assert (fee["security_id"], region["security_id"]) == (fund, fund)
    assert {k["url"] for k in fee["links"]} == {PAGE, OTHER_PAGE}
    b.enter(MANAGER)
    assert sorted(statuses(b, fund)) == ["waiting", "waiting"]


def merged(b: Browser, twin: int, fund: int) -> None:
    with db(b.client).sessions.begin() as s:
        merge_security(s, s.get_one(Security, twin), s.get_one(Security, fund))


def test_an_answer_about_a_duplicate_cant_be_taken_back_from_the_survivor(
    a: Assistant, fund: int
) -> None:
    """What accepting replaced was the duplicate's: the survivor's own entry stays."""
    b = a.browser
    twin = security(b, "6666666")
    hold(b, pid(b), twin, date(2025, 2, 28))
    with db(b.client).sessions.begin() as s:
        s.add(FundMetadata(security_id=fund, is_manual=True, ter_pct=D("0.5"), source="Leaflet"))
        s.add(FundMetadata(security_id=twin, is_manual=True, ter_pct=D("0.9")))
    sent(b, twin)
    q = decided(b, "accept")
    merged(b, twin, fund)
    assert b.client.get(URL).json() == []
    error(b.client.delete(f"{URL}/{q['id']}/answer"), 409, "cannot_undo")
    with db(b.client).sessions() as s:
        row = s.get_one(FundMetadata, fund)
        assert (row.ter_pct, row.source) == (D("0.5"), "Leaflet")
    b.enter(MANAGER)
    assert statuses(b, fund) == ["accepted"] and len(details(b, fund)["approved"]) == 1


def test_a_merge_asks_again_about_a_source_that_wasnt_declined(a: Assistant, fund: int) -> None:
    b = a.browser
    twin = security(b, "6666666")
    hold(b, pid(b), twin, date(2025, 2, 28))
    sent(b, fund)
    decided(b, "decline")
    b.enter(MANAGER)
    sent(b, twin, link=OTHER_PAGE)
    merged(b, twin, fund)
    earlier(b, timedelta(hours=48))
    assert [(m["status"], m["link"]) for m in details(b, fund)["mine"]] == [("waiting", OTHER_PAGE)]
    [q] = asked(b)
    assert q["status"] == "waiting" and [k["url"] for k in q["links"]] == [OTHER_PAGE]


def own_fee(b: Browser, sid: int, pct: str) -> None:
    with db(b.client).sessions.begin() as s:
        s.add(FundMetadata(security_id=sid, is_manual=True, ter_pct=D(pct)))


@pytest.mark.parametrize("survivors", ["declined", "waiting"])
@pytest.mark.parametrize("answer", ["accept", "decline"])
def test_who_had_it_accepted_for_a_duplicate_waits_when_a_merge_asks_again(
    a: Assistant, fund: int, survivors: str, answer: str
) -> None:
    b = a.browser
    own_fee(b, fund, "0.8")  # stays after the merge, so the value isn't in use
    twin = security(b, "6666666")
    sent(b, fund)
    if survivors == "declined":
        decided(b, "decline")
    with db(b.client).sessions() as s:
        [first] = s.scalars(select(SecuritySuggestion.id))
    second(b, twin)
    sent(b, twin, link=OTHER_PAGE)
    [q] = [q for q in asked(b) if q["status"] == "waiting" and q["id"] != first]
    assert decide(b, q, "accept").status_code == 204
    b.enter(OTHER)
    assert statuses(b, twin) == ["accepted"]
    merged(b, twin, fund)
    earlier(b, timedelta(hours=48))
    assert statuses(b, fund) == ["waiting"]
    b.enter(MANAGER)
    assert statuses(b, fund) == [survivors]
    q = decided(b, answer)
    assert OTHER_PAGE in {k["url"] for k in q["links"]}
    b.enter(OTHER)
    assert statuses(b, fund) == ["accepted" if answer == "accept" else "declined"]


def test_a_source_declined_for_the_survivor_leaves_its_sender_as_they_were(
    a: Assistant, fund: int
) -> None:
    """Only a source that the open question shows waits for its answer."""
    b = a.browser
    own_fee(b, fund, "0.8")
    twin = security(b, "6666666")
    hold(b, pid(b), twin, date(2025, 2, 28))
    sent(b, twin)
    second(b, fund)
    sent(b, fund)
    decided_for(b, fund, "decline")
    b.enter(ADMIN)
    hold(b, b.portfolio("Third"), twin)
    sent(b, twin, link=OTHER_PAGE)
    decided_for(b, twin, "accept")
    merged(b, twin, fund)
    earlier(b, timedelta(hours=48))
    [q] = [q for q in asked(b) if q["status"] == "waiting"]
    assert [k["url"] for k in q["links"]] == [OTHER_PAGE]
    for person, status in ((MANAGER, "accepted"), (OTHER, "declined"),
                           (ADMIN, "waiting")):  # fmt: skip
        b.enter(person)
        assert statuses(b, fund) == [status]


def decided_for(b: Browser, sid: int, answer: str) -> None:
    [q] = [q for q in asked(b) if q["status"] == "waiting" and q["security_id"] == sid]
    assert decide(b, q, answer).status_code == 204


@pytest.mark.parametrize(
    ("field", "body"),
    [("fee", {}), ("region", {"value": "israel"}), ("ticker", {"value": "ABC.TA"}),
     ("price", price()), ("split", {"value": "10", "day": "2025-02-03"})],
)  # fmt: skip
def test_a_value_accepted_for_a_duplicate_stays_so_where_the_merge_brings_it(
    a: Assistant, fund: int, field: str, body: dict[str, Any]
) -> None:
    """The survivor had none: the value entered for the duplicate is the one in use."""
    b = a.browser
    twin = security(b, "6666666")
    hold(b, pid(b), twin, date(2025, 1, 30))
    sent(b, twin, field, **body, link=OTHER_PAGE)
    decided_for(b, twin, "accept")
    second(b, fund)
    sent(b, fund, field, **body)
    decided_for(b, fund, "decline")
    merged(b, twin, fund)
    assert [q for q in asked(b) if q["status"] == "waiting"] == []
    b.enter(MANAGER)
    assert statuses(b, fund) == ["accepted"]
    [seen] = details(b, fund)["approved"]
    assert [k["url"] for k in seen["links"]] == [OTHER_PAGE]
    b.enter(OTHER)
    assert statuses(b, fund) == ["accepted"]


@pytest.mark.parametrize("answer", ["accept", "keep"])
def test_a_claims_merge_takes_along_the_suggestion_it_settled(
    a: Assistant, claimed: tuple[int, int], answer: str
) -> None:
    """The survivor has the same claim: changing its answer back takes the suggestion's back."""
    b = a.browser
    twin, claim = claimed
    url = "/api/admin/security-questions"
    b.enter(ADMIN)
    body = {"answer": answer, "stored": "ILS", "merges_with": None, "links": [PAGE]}
    assert b.client.post(f"{url}/{claim}", json=body).status_code == 204
    stays = security(b, "6666666", currency="ILS", currency_source=CurrencySource.MANUAL)
    with db(b.client).sessions.begin() as s:
        if answer == "accept":  # the currency that the duplicate has now
            s.get_one(Security, stays).currency = "USD"
        source = s.scalars(select(Import.id)).first()
        assert source is not None
        s.add(SecurityClaim(security_id=stays, field=ClaimField.CURRENCY, value="USD",
                            status=ClaimStatus.PENDING, created_at=datetime.now(UTC),
                            final=False))  # fmt: skip
        s.flush()
        same = claims.find(s, stays, ClaimField.CURRENCY, "USD")
        assert same is not None and same.id != claim
        kept = same.id
    merged(b, twin, stays)
    with db(b.client).sessions() as s:
        [moved] = s.scalars(select(SecuritySuggestion))
        assert (moved.security_id, moved.settled_by) == (stays, kept)
    assert b.client.delete(f"{url}/{kept}/answer").status_code == 204
    with db(b.client).sessions() as s:
        [moved] = s.scalars(select(SecuritySuggestion))
        assert (moved.status, moved.settled_by) == (SuggestionStatus.WAITING, None)
    b.enter(MANAGER)
    assert statuses(b, stays) == ["waiting"]


def test_a_claims_answer_in_use_after_a_merge_can_still_be_changed_back(
    a: Assistant, claimed: tuple[int, int]
) -> None:
    """The survivor had no currency and its own suggestion was declined: the duplicate's answer
    stands, and changing it back takes back what both senders see."""
    b = a.browser
    twin, claim = claimed
    stays = security(b, "6666666", currency=None)
    second(b, stays)
    sent(b, stays, "currency", "USD", link=OTHER_PAGE)
    decided_for(b, stays, "decline")
    url = "/api/admin/security-questions"
    body = {"answer": "accept", "stored": "ILS", "merges_with": None, "links": [PAGE]}
    assert b.client.post(f"{url}/{claim}", json=body).status_code == 204
    merged(b, twin, stays)
    earlier(b, timedelta(hours=48))
    for person in (MANAGER, OTHER):
        b.enter(person)
        assert statuses(b, stays) == ["accepted"]
    b.enter(ADMIN)
    assert b.client.delete(f"{url}/{claim}/answer").status_code == 204
    for person, status in ((MANAGER, "waiting"), (OTHER, "declined")):
        b.enter(person)
        assert statuses(b, stays) == [status]


def test_a_value_the_survivor_cant_take_ends_for_everyone(a: Assistant) -> None:
    """Accepted for the duplicate, but a report states another currency for the survivor."""
    b = a.browser
    twin, stays = security(b, currency=None), security(b, "6666666", currency=None)
    hold(b, pid(b), twin)
    sent(b, twin, "currency", "USD")
    decided_for(b, twin, "accept")
    second(b, stays)
    sent(b, stays, "currency", "USD", link=OTHER_PAGE)
    with db(b.client).sessions.begin() as s:
        row = s.get_one(Security, stays)
        row.currency, row.currency_source = "ILS", CurrencySource.REPORT
    merged(b, twin, stays)
    assert asked(b) == []
    for person in (MANAGER, OTHER):
        b.enter(person)
        assert statuses(b, stays) == ["ended"]


def test_an_approved_price_from_before_they_held_it_isnt_shown(a: Assistant, fund: int) -> None:
    """It would say that another portfolio held the security then."""
    b = a.browser
    b.enter(OTHER)
    hold(b, b.portfolio("Theirs"), fund, date(2016, 1, 31))
    sent(b, fund, "price", **price(day="2016-03-01"))
    decided(b, "accept")
    b.enter(OTHER)
    assert len(details(b, fund)["approved"]) == 1
    b.enter(MANAGER)
    assert details(b, fund)["approved"] == []
    # One from since then shows, without its source.
    b.enter(OTHER)
    sent(b, fund, "price", **price())
    decided(b, "accept")
    b.enter(MANAGER)
    [seen] = details(b, fund)["approved"]
    assert (seen["value"]["day"], seen["links"]) == ("2025-02-03", [])


def test_what_a_person_or_a_portfolio_sent_goes_with_them(a: Assistant, fund: int) -> None:
    b = a.browser
    sent(b, fund)
    with db(b.client).sessions.begin() as s:
        s.execute(delete(Membership).where(Membership.user_id == user(s, MANAGER)))
        s.execute(delete(User).where(User.email == MANAGER))
    assert asked(b) == []
    with db(b.client).sessions.begin() as s:
        assert s.scalars(select(SecuritySuggestionSender)).all() == []
        s.execute(delete(HoldingsSnapshot))
        s.execute(delete(Security).where(Security.id == fund))  # as a rebuild deletes them
        assert s.scalars(select(SecuritySuggestionLink)).all() == []


# --- through an assistant -----------------------------------------------------------------------


def suggest(a: Assistant, *facts: dict[str, Any]) -> list[dict[str, Any]]:
    full = [{"link": PAGE, "reason": WHY, **f} for f in facts]
    data, text = result(a, "suggest_security_facts", facts=full)
    assert all(r["says"] in text for r in data["results"])
    found: list[dict[str, Any]] = data["results"]
    return found


def test_an_assistant_suggests_and_the_admin_decides(a: Assistant, fund: int) -> None:
    b = a.browser
    a.connect(pid(b), "prepare")
    before = stored(b, fund)
    found = suggest(
        a,
        {"security_id": fund, "fact": "fee", "value": "0.5"},
        {"security_id": fund, "fact": "price", "value": "1250", "day": "2025-02-03",
         "unit": "hundredths"},
        {"security_id": fund, "fact": "price", "value": "12.5", "day": "2025-02-04",
         "unit": "whole"},
        {"security_id": fund, "fact": "price", "value": "12.5", "day": "2025-02-05"},
        {"security_id": fund, "fact": "fee", "value": "0.6", "link": "https://localhost/"},
        {"security_id": fund + 100, "fact": "fee", "value": "0.5"},
        {"security_id": fund, "fact": "price", "value": "1", "day": "2020-02-05", "unit": "whole"},
    )  # fmt: skip
    assert [r["status"] for r in found] == ["waiting"] * 3 + ["refused"] * 4
    assert [r["says"] for r in found[:3]] == [
        "fee: 0.5%", "price on 03/02/2025: 1250 hundredths of ILS",
        "price on 04/02/2025: 12.5 ILS",
    ]  # fmt: skip
    assert "unit" in found[3]["says"] and "https" in found[4]["says"]
    assert found[5]["about"] == f"security {fund + 100}"
    assert "didn't hold" in found[6]["says"]
    assert stored(b, fund) == before
    data, text = result(a, "list_prepared")
    assert [p["id"] for p in data["prepared"]] == [found[n]["id"] for n in (0, 1, 2)][::-1] or {
        p["id"] for p in data["prepared"]} == {r["id"] for r in found[:3]}  # fmt: skip
    assert WHY not in text
    for q in asked(b):
        assert decide(b, q, "accept").status_code == 204
    data, _ = result(a, "list_prepared")
    assert {p["status"] for p in data["prepared"]} == {"accepted"}


def test_a_coins_price_is_in_whole_units(a: Assistant) -> None:
    b = a.browser
    coin = security(b, "7777777", kind=SecurityKind.CRYPTO, price_unit=PriceUnit.CRYPTO,
                    currency="USD")  # fmt: skip
    hold(b, pid(b), coin)
    a.connect(pid(b), "prepare")
    one = {"security_id": coin, "fact": "price", "value": "5", "day": "2025-02-03"}
    cents, whole = suggest(a, one | {"unit": "hundredths"}, one | {"unit": "whole"})
    assert cents["status"] == "refused" and "whole units" in cents["says"]
    assert (whole["status"], whole["says"]) == ("waiting", "price on 03/02/2025: 5 USD")


def test_an_assistant_needs_the_permission_and_the_role(a: Assistant, fund: int) -> None:
    b = a.browser
    one = {"security_id": fund, "fact": "fee", "value": "0.5", "link": PAGE, "reason": WHY}
    a.connect(pid(b))
    assert (
        "result" not in a.call("suggest_security_facts", facts=[one]).json()
        or (a.call("suggest_security_facts", facts=[one]).json()["result"]["isError"])
    )
    a.connect(pid(b), "prepare")
    with db(b.client).sessions.begin() as s:
        s.execute(update(Membership).values(role=Role.VIEW))
    answer = a.call("suggest_security_facts", facts=[one]).json()
    assert answer.get("error") or answer["result"]["isError"]
    with db(b.client).sessions() as s:
        assert s.scalars(select(SecuritySuggestion)).first() is None


def test_an_assistant_waits_for_a_rebuild(
    a: Assistant, fund: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    a.connect(pid(a.browser), "prepare")
    monkeypatch.setattr("tik.api.guard.rebuild_active", lambda _: True)
    one = {"security_id": fund, "fact": "fee", "value": "0.5", "link": PAGE, "reason": WHY}
    said = a.call("suggest_security_facts", facts=[one]).json()["result"]
    assert said["isError"] is True and "rebuilding" in said["content"][0]["text"]


# --- taking one back (#510) ---------------------------------------------------------------------


def back(b: Browser, sid: int, number: int | None = None) -> Any:
    """Withdraw the person's only one, or that one."""
    if number is None:
        [mine] = details(b, sid)["mine"]
        number = mine["id"]
    return b.client.delete(f"/api/securities/{sid}/suggestions/{number}")


def test_one_that_waits_can_be_taken_back_and_sent_again(a: Assistant, fund: int) -> None:
    b = a.browser
    [first] = sent(b, fund)["mine"]
    for _ in range(2):  # twice is the same as once
        resp = back(b, fund)
        assert resp.status_code == 200
        assert [m["status"] for m in resp.json()["mine"]] == ["withdrawn"]
    assert asked(b) == []
    b.enter(MANAGER)
    earlier(b, timedelta(hours=48))
    assert statuses(b, fund) == ["withdrawn"]
    [again] = sent(b, fund)["mine"]
    assert (again["id"], again["status"], again["link"]) == (first["id"], "waiting", PAGE)
    [q] = asked(b)
    assert [k["url"] for k in q["links"]] == [PAGE]


def test_only_the_senders_part_goes(a: Assistant, fund: int) -> None:
    """Of two who sent the same value, with a link each: the admin is still asked, about the
    other's, and the answer never reaches who took theirs back."""
    b = a.browser
    sent(b, fund)
    second(b, fund)
    sent(b, fund, link=OTHER_PAGE)
    [before] = asked(b)
    b.enter(MANAGER)
    assert back(b, fund).status_code == 200
    [q] = asked(b)
    assert [k["url"] for k in q["links"]] == [OTHER_PAGE]
    error(decide(b, before, "accept"), 409, "question_changed")
    assert decide(b, q, "accept").status_code == 204
    b.enter(MANAGER)
    [mine] = details(b, fund)["mine"]
    assert mine["status"] == "withdrawn"
    assert details(b, fund)["approved"][0]["links"] == []
    b.enter(OTHER)
    assert statuses(b, fund) == ["accepted"]
    b.enter(ADMIN)
    assert [k["url"] for k in details_links(b, fund)] == [OTHER_PAGE]


def details_links(b: Browser, sid: int) -> list[dict[str, Any]]:
    """An approved value's links, as an admin who holds it sees them."""
    hold(b, b.portfolio("Admins"), sid)
    found: list[dict[str, Any]] = details(b, sid)["approved"][0]["links"]
    return found


def test_a_link_that_both_gave_stays(a: Assistant, fund: int) -> None:
    b = a.browser
    sent(b, fund)
    second(b, fund)
    sent(b, fund)
    assert back(b, fund).status_code == 200
    [q] = asked(b)
    assert [k["url"] for k in q["links"]] == [PAGE]
    b.enter(MANAGER)
    assert statuses(b, fund) == ["waiting"]
    assert back(b, fund).status_code == 200
    assert asked(b) == []


def test_a_link_taken_back_isnt_declined_with_the_others(a: Assistant, fund: int) -> None:
    """The admin wasn't shown it, so sent again it is a source that asks again."""
    b = a.browser
    sent(b, fund)
    back(b, fund)
    second(b, fund)
    sent(b, fund, link=OTHER_PAGE)
    decided(b, "decline")
    b.enter(MANAGER)
    sent(b, fund)
    earlier(b, timedelta(hours=48))
    assert statuses(b, fund) == ["waiting"]
    [q] = [q for q in asked(b) if q["status"] == "waiting"]
    assert [k["url"] for k in q["links"]] == [PAGE]


def test_one_declined_but_not_shown_yet_is_taken_back_like_any_other(
    a: Assistant, fund: int
) -> None:
    b = a.browser
    sent(b, fund)
    decided(b, "decline")
    b.enter(MANAGER)
    resp = back(b, fund)
    assert resp.status_code == 200
    assert [m["status"] for m in resp.json()["mine"]] == ["withdrawn"]
    earlier(b, timedelta(hours=48))
    assert statuses(b, fund) == ["withdrawn"]  # never that it was declined
    # Sent again it looks new, and shows the decline a day or two later.
    [again] = sent(b, fund)["mine"]
    assert again["status"] == "waiting"
    assert [q["status"] for q in asked(b)] == ["declined"]
    b.enter(MANAGER)
    earlier(b, timedelta(hours=48))
    assert statuses(b, fund) == ["declined"]
    error(back(b, fund), 409, "suggestion_not_waiting")


def test_one_accepted_meanwhile_or_that_ended_isnt_taken_back(a: Assistant, fund: int) -> None:
    b = a.browser
    sent(b, fund)
    sent(b, fund, "region", "israel")
    region, fee = details(b, fund)["mine"]
    [q, _] = asked(b)
    assert decide(b, q, "accept").status_code == 204
    with db(b.client).sessions.begin() as s:  # an admin's own form, meanwhile
        row = s.get(SecurityClassification, fund)
        if row is None:
            row = SecurityClassification(security_id=fund, guaranteed=False)
            s.add(row)
        row.region, row.updated_at = Region.ISRAEL, datetime.now(UTC)
    b.enter(MANAGER)
    assert statuses(b, fund) == ["ended", "accepted"]
    for one in (fee, region):
        error(back(b, fund, one["id"]), 409, "suggestion_not_waiting")
        error(send(b, fund, "fee", "0.7", replaces=one["id"]), 409, "suggestion_not_waiting")
    assert statuses(b, fund) == ["ended", "accepted"]


def test_only_ones_own_from_this_portfolio_and_security(a: Assistant, fund: int) -> None:
    b = a.browser
    [theirs] = sent(b, fund)["mine"]
    other = security(b, "6666666")
    hold(b, pid(b), other)
    error(back(b, other, theirs["id"]), 404, "suggestion_not_found")
    error(back(b, fund, 999), 404, "suggestion_not_found")
    second(b, fund)
    error(back(b, fund, theirs["id"]), 404, "suggestion_not_found")
    error(send(b, fund, value="0.7", replaces=theirs["id"]), 404, "suggestion_not_found")
    assert statuses(b, fund) == []
    b.enter(MANAGER)
    with db(b.client).sessions.begin() as s:
        s.execute(update(Membership).values(role=Role.VIEW))
    error(back(b, fund, theirs["id"]), 403, "forbidden")
    assert statuses(b, fund) == ["waiting"]


def test_one_is_sent_in_place_of_another_or_neither_changes(a: Assistant, fund: int) -> None:
    b = a.browser
    [old] = sent(b, fund)["mine"]
    code(send(b, fund, value="x", replaces=old["id"]), "bad_fee")
    assert statuses(b, fund) == ["waiting"]
    mine = sent(b, fund, value="0.7", replaces=old["id"])["mine"]
    assert [(m["suggested"]["value"], m["status"]) for m in mine] == [
        ("0.7", "waiting"), ("0.5", "withdrawn")]  # fmt: skip
    [q] = asked(b)
    assert q["suggested"]["value"] == "0.7"
    # The same value with another source: its own row, which only changes its link.
    b.enter(MANAGER)
    mine = sent(b, fund, value="0.7", link=OTHER_PAGE, replaces=mine[0]["id"])["mine"]
    assert [m["status"] for m in mine] == ["waiting", "withdrawn"]
    [q] = asked(b)
    assert [k["url"] for k in q["links"]] == [OTHER_PAGE]


def test_replacing_needs_no_room_beside_the_twenty(
    a: Assistant, fund: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suggestions, "MOST_OPEN", 1)
    b = a.browser
    [old] = sent(b, fund)["mine"]
    code(send(b, fund, value="0.7"), "too_many_open")
    sent(b, fund, value="0.7", replaces=old["id"])
    assert statuses(b, fund) == ["waiting", "withdrawn"]


def test_an_early_price_taken_back_says_nothing_of_who_else_sent_it(
    a: Assistant, fund: int
) -> None:
    """Accepted through somebody else, and from before the person's portfolio held it now."""
    b = a.browser
    sent(b, fund, "price", **price())
    back(b, fund)
    second(b, fund)
    sent(b, fund, "price", **price())
    decided(b, "accept")
    with db(b.client).sessions.begin() as s:
        mine = select(Account.id).where(Account.portfolio_id == pid_of(s, "Family"))
        s.execute(
            update(HoldingsSnapshot)
            .where(HoldingsSnapshot.account_id.in_(mine))
            .values(as_of=date(2025, 6, 30))
        )
    b.enter(MANAGER)
    found = details(b, fund)
    assert [m["status"] for m in found["mine"]] == ["withdrawn"] and found["approved"] == []


@pytest.mark.parametrize("on", ["survivor", "duplicate"])
def test_a_merge_keeps_the_one_its_sender_stands_behind(a: Assistant, fund: int, on: str) -> None:
    b = a.browser
    twin = security(b, "6666666")
    hold(b, pid(b), twin, date(2025, 2, 28))
    sent(b, fund)
    sent(b, twin, link=OTHER_PAGE)
    back(b, fund if on == "survivor" else twin)
    merged(b, twin, fund)
    kept = OTHER_PAGE if on == "survivor" else PAGE
    assert [(m["status"], m["link"]) for m in details(b, fund)["mine"]] == [("waiting", kept)]
    [q] = asked(b)
    assert [k["url"] for k in q["links"]] == [kept]


def test_a_merge_doesnt_ask_again_for_who_took_it_back(a: Assistant, fund: int) -> None:
    b = a.browser
    twin = security(b, "6666666")
    hold(b, pid(b), twin, date(2025, 2, 28))
    sent(b, twin, link=OTHER_PAGE)
    back(b, twin)
    second(b, fund)
    sent(b, fund)
    decided(b, "decline")
    merged(b, twin, fund)
    assert [q["status"] for q in asked(b)] == ["declined"]
    b.enter(MANAGER)
    assert statuses(b, fund) == ["withdrawn"]


def test_a_merge_asks_about_a_source_the_survivors_sender_took_back(
    a: Assistant, fund: int
) -> None:
    """The same link, taken back for one security and given for the other: it asks."""
    b = a.browser
    twin = security(b, "6666666")
    sent(b, fund)
    back(b, fund)
    b.enter(ADMIN)
    hold(b, b.portfolio("Third"), fund)
    sent(b, fund, link=OTHER_PAGE)
    decided_for(b, fund, "decline")
    second(b, twin)
    sent(b, twin)
    merged(b, twin, fund)
    [q] = [q for q in asked(b) if q["status"] == "waiting"]
    assert [k["url"] for k in q["links"]] == [PAGE]
    b.enter(MANAGER)
    assert statuses(b, fund) == ["withdrawn"]


@pytest.mark.parametrize("survivors", ["withdrawn", "declined"])
def test_a_merge_keeps_a_decline_of_a_link_the_survivors_sender_took_back(
    a: Assistant, fund: int, survivors: str
) -> None:
    b = a.browser
    twin = security(b, "6666666")
    sent(b, fund)
    back(b, fund)
    if survivors == "declined":  # with somebody else's link
        b.enter(ADMIN)
        hold(b, b.portfolio("Third"), fund)
        sent(b, fund, link=OTHER_PAGE)
        decided_for(b, fund, "decline")
    second(b, twin)
    sent(b, twin)
    decided_for(b, twin, "decline")
    merged(b, twin, fund)
    earlier(b, timedelta(hours=48))
    assert [q for q in asked(b) if q["status"] == "waiting"] == []
    b.enter(OTHER)
    assert statuses(b, fund) == ["declined"]
    b.enter(MANAGER)
    assert statuses(b, fund) == ["withdrawn"]


def refused(a: Assistant, tool: str, **arguments: Any) -> str:
    said = a.call(tool, **arguments).json()["result"]
    assert said["isError"] is True, said
    text: str = said["content"][0]["text"]
    return text


def prepared(a: Assistant) -> dict[str, tuple[str, bool]]:
    data, _ = result(a, "list_prepared")
    return {p["id"]: (p["status"], p["can_replace"]) for p in data["prepared"]}


def test_an_assistant_takes_its_own_back(a: Assistant, fund: int) -> None:
    b = a.browser
    a.connect(pid(b), "prepare")
    one = {"security_id": fund, "fact": "fee", "value": "0.5"}
    [first] = suggest(a, one)
    assert prepared(a) == {first["id"]: ("waiting", True)}
    for _ in range(2):
        data, text = result(a, "withdraw_suggestion", suggestion_id=first["id"])
        assert data["id"] == first["id"] and "fee: 0.5%" in data["what"]
        assert "withdrawn" in text
    assert prepared(a) == {first["id"]: ("withdrawn", False)}
    assert asked(b) == []
    [again] = suggest(a, one)
    assert again["id"] == first["id"] and prepared(a) == {first["id"]: ("waiting", True)}


def test_an_assistant_replaces_its_own(a: Assistant, fund: int) -> None:
    b = a.browser
    a.connect(pid(b), "prepare")
    [old] = suggest(a, {"security_id": fund, "fact": "fee", "value": "0.5"})
    new = {"security_id": fund, "fact": "fee", "value": "0.7", "replaces": old["id"]}
    [bad] = suggest(a, new | {"value": "x"})
    assert bad["status"] == "refused" and prepared(a) == {old["id"]: ("waiting", True)}
    [kept] = suggest(a, new)
    assert old["id"] in kept["says"]
    assert prepared(a) == {kept["id"]: ("waiting", True), old["id"]: ("withdrawn", False)}
    [q] = asked(b)
    assert decide(b, q, "accept").status_code == 204
    said = refused(a, "withdraw_suggestion", suggestion_id=kept["id"])
    assert "doesn't wait any more" in said and "accepted value" in said
    [late] = suggest(a, new | {"value": "0.8", "replaces": kept["id"]})
    assert late["status"] == "refused" and "without `replaces`" in late["says"]
    for unknown in ("suggestion:x", "suggestion:999"):
        [none] = suggest(a, new | {"value": "0.8", "replaces": unknown})
        assert none["status"] == "refused" and "sent no suggestion" in none["says"]
        assert "sent no suggestion" in refused(a, "withdraw_suggestion", suggestion_id=unknown)


def test_an_assistant_leaves_what_it_didnt_send(a: Assistant, fund: int) -> None:
    """The person's own, another assistant's, and one that two ways sent: only the person."""
    b = a.browser
    [mine] = sent(b, fund)["mine"]
    a.connect(pid(b), "prepare")
    own = f"suggestion:{mine['id']}"
    region = {"security_id": fund, "fact": "region", "value": "israel"}
    fee = {"security_id": fund, "fact": "fee", "value": "0.5"}
    [first] = suggest(a, region)

    def left(*ids: str) -> None:
        for one in ids:
            assert prepared(a)[one] == ("waiting", False)
            said = refused(a, "withdraw_suggestion", suggestion_id=one)
            assert "only the person" in said
            [r] = suggest(a, {**fee, "value": "0.9", "replaces": one})
            assert r["status"] == "refused"

    left(own)
    suggest(a, fee)  # the person's own again: still theirs
    left(own)
    with db(b.client).sessions.begin() as s:  # as if another assistant had sent it
        row = s.get_one(SecuritySuggestionSender, int(first["id"].partition(":")[2]))
        assert row.connection_id is not None
        s.execute(delete(Connection).where(Connection.id == row.connection_id))
    a.connect(pid(b), "prepare")
    left(own, first["id"])
    assert back(b, fund, int(first["id"].partition(":")[2])).status_code == 200


def test_taking_back_waits_for_a_rebuild(
    a: Assistant, fund: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = a.browser
    a.connect(pid(b), "prepare")
    [one] = suggest(a, {"security_id": fund, "fact": "fee", "value": "0.5"})
    monkeypatch.setattr("tik.api.guard.rebuild_active", lambda _: True)
    assert "rebuilding" in refused(a, "withdraw_suggestion", suggestion_id=one["id"])


# --- two at once --------------------------------------------------------------------------------


@pytest.mark.postgres_only
def test_two_answers_at_once_write_one(
    a: Assistant, fund: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = a.browser
    sent(b, fund)
    [q] = asked(b)
    enter, codes, threads = shared_facts.enter, [], []

    def in_flight(*args: Any) -> Any:
        found = enter(*args)
        thread = Thread(target=lambda: codes.append(decide(b, q, "decline").status_code))
        thread.start()
        thread.join(1)
        threads.append(thread)
        assert thread.is_alive()  # it waits for this one to commit
        return found

    monkeypatch.setattr(shared_facts, "enter", in_flight)
    assert decide(b, q, "accept").status_code == 204
    threads[0].join(30)
    assert codes == [409]
    with db(b.client).sessions() as s:
        assert s.get_one(FundMetadata, fund).ter_pct == D("0.5")
        assert s.scalars(select(SecuritySuggestion.status)).all() == [SuggestionStatus.ACCEPTED]


@pytest.mark.postgres_only
def test_taking_back_waits_for_an_answer_on_its_way(
    a: Assistant, fund: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = a.browser
    b.enter(ADMIN)  # who sends one too: one signed-in browser does both
    hold(b, b.portfolio("Admins"), fund)
    [mine] = sent(b, fund)["mine"]
    [q] = asked(b)
    enter, answers, threads = shared_facts.enter, [], []

    def in_flight(*args: Any) -> Any:
        found = enter(*args)
        thread = Thread(target=lambda: answers.append(back(b, fund, mine["id"])))
        thread.start()
        thread.join(1)
        threads.append(thread)
        assert thread.is_alive()
        return found

    monkeypatch.setattr(shared_facts, "enter", in_flight)
    assert decide(b, q, "accept").status_code == 204
    threads[0].join(30)
    [late] = answers
    error(late, 409, "suggestion_not_waiting")
    assert statuses(b, fund) == ["accepted"]
