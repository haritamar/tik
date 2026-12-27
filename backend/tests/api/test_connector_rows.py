"""An assistant sends rows and a person approves them (docs/plan/21, "Staging rows"): the tool, the
answers on Data, saving and removing. Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import func, select, update

from tik.api.previews import PREVIEW_BY
from tik.connector import rows as connector_rows
from tik.connector.instructions import TEXTS
from tik.db.base import Base
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    Role,
    TransactionType,
)
from tik.db.models import (
    Account,
    Connection,
    Import,
    Job,
    Membership,
    Portfolio,
    Security,
    Transaction,
)
from tik.importers.added import VERSION
from tik.reconcile.freshness import local_today

from ..test_property_rows import rows_file
from .connector import Assistant
from .test_auth import db, error, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_imports import commit, staged, upload
from .test_people import ADMIN, MANAGER
from .test_properties import add as add_home

pytestmark = pytest.mark.postgres  # access control, locks and the queue

NUMBER = "77-1083912"
TYPED_YEAR = "01/01/2025,31/12/2025"


def account(a: Assistant, name: str = "Broker", **over: Any) -> int:
    """An account with no report: rows need `covers`, or a history before them."""
    with db(a.browser.client).sessions.begin() as s:
        made = Account(**{
            "portfolio_id": pid(a.browser), "institution": Institution.EXCELLENCE,
            "display_name": name, "account_kind": AccountKind.BROKERAGE,
            "cash_model": CashModel.INSIDE, "base_currency": "ILS",
            "external_account_no": NUMBER, **over,
        })  # fmt: skip
        s.add(made)
        s.flush()
        return made.id


def paid(day: str = "2025-03-10", amount: str = "100", **over: Any) -> dict[str, Any]:
    return {"date": day, "action": "deposit", "currency": "ILS", "amount": amount, **over}


YEAR = {"first": "2025-01-01", "last": "2025-12-31"}


def sent(to: int, *rows: dict[str, Any], **over: Any) -> dict[str, Any]:
    args = {"account_id": to, "source": "a letter", "rows": list(rows) or [paid()], "covers": YEAR}
    return {k: v for k, v in (args | over).items() if v is not None}


def stage(a: Assistant, to: int, *rows: dict[str, Any], **over: Any) -> tuple[dict[str, Any], str]:
    resp = a.call("stage_rows", **sent(to, *rows, **over))
    assert resp.status_code == 200, resp.text
    found = resp.json()["result"]
    assert found["isError"] is False, found
    return found["structuredContent"], found["content"][0]["text"]


def refusal(a: Assistant, to: int, *rows: dict[str, Any], **over: Any) -> str:
    resp = a.call("stage_rows", **sent(to, *rows, **over))
    body = resp.json()
    if "error" in body:
        return json.dumps(body["error"])
    assert body["result"]["isError"] is True, body
    return str(body["result"]["content"][0]["text"])


def number(staged: dict[str, Any]) -> int:
    return int(staged["id"].removeprefix("rows-"))


def imports(a: Assistant) -> list[Import]:
    with db(a.browser.client).sessions() as s:
        return list(s.scalars(select(Import).order_by(Import.id)))


def stored(a: Assistant) -> int:
    with db(a.browser.client).sessions() as s:
        return s.scalar(select(func.count()).select_from(Transaction)) or 0


def get(a: Assistant, path: str) -> Any:
    resp = a.browser.client.get(path)
    assert resp.status_code == 200, resp.text
    return resp.json()


def prepared(a: Assistant) -> list[dict[str, Any]]:
    found = a.call("list_prepared").json()["result"]["structuredContent"]["prepared"]
    assert isinstance(found, list)
    return found


@pytest.fixture
def ready(a: Assistant) -> Assistant:
    a.connect(pid(a.browser), "prepare")
    return a


@pytest.mark.parametrize("change", ["permission", "role"])
def test_what_ends_while_it_waits_for_the_lock_stops_it(
    ready: Assistant, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    a, to = ready, account(ready)
    real = connector_rows.lock_portfolio

    def meanwhile(session: Any, portfolio: Any) -> None:
        real(session, portfolio)
        if change == "permission":
            session.execute(update(Connection).values(allowed="read"))
        else:
            session.execute(update(Membership).values(role=Role.VIEW))

    monkeypatch.setattr(connector_rows, "lock_portfolio", meanwhile)
    refusal(a, to)
    assert imports(a) == []


def test_rows_wait_for_a_person_and_count_in_nothing(ready: Assistant) -> None:
    a, b = ready, ready.browser
    to = account(a)
    data, text = stage(a, to, paid(source_text="line 4"), paid("2025-04-01", "7"), rows_seen=2,
                       source="bill 2/3, email of 03/05")  # fmt: skip
    assert data["status"] == "waiting" and data["rows"] == 2
    assert data["asked_about"] == data["totals_differ"] == data["to_settle"] == []
    assert data["approve_at"] in text and "Nothing was saved" in text and data["id"] in text
    assert stored(a) == 0
    [imp] = imports(a)
    assert imp.status is ImportStatus.STAGED and imp.parser_version == VERSION
    assert imp.connection_id is not None and imp.uploaded_by is not None
    assert imp.ready_at is not None and not (imp.summary_json or {}).get(PREVIEW_BY)
    assert NUMBER not in text
    # The person sees it on Data at once, without its rows in the list.
    [card] = get(a, "/api/imports/pending")["imports"]
    assert card["id"] == imp.id and card["preview"]["added"]["rows"] == []
    whole = get(a, f"/api/imports/{imp.id}")["preview"]
    assert whole["ready"] is True and whole["added"]["assistant"] == "Helper"
    assert [r["source_text"] for r in whole["added"]["rows"]] == ["line 4", None]
    assert get(a, "/api/imports/added") == []
    [listed] = prepared(a)
    assert (listed["id"], listed["status"], listed["can_replace"]) == (data["id"], "waiting", True)
    # Saved by the person, in the app.
    resp = b.client.post(f"/api/imports/{imp.id}/commit", json={"seen": whole["token"]})
    assert resp.status_code == 200, resp.text
    assert stored(a) == 2 and prepared(a)[0]["status"] == "saved"
    [saved] = get(a, "/api/imports/added")
    assert (saved["source"], saved["assistant"], saved["rows"]) == (
        "bill 2/3, email of 03/05", "Helper", 2,
    )  # fmt: skip


def test_staging_changes_only_what_is_prepared(ready: Assistant) -> None:
    """ "Nothing is saved by itself": beside the batch, its staged rows and its raw file's place, no
    table changes, whatever the batch is like."""
    a = ready
    to = account(a)
    prepared_data = {"imports", "staged_transactions"}
    used = {
        "connections",
        "connector_tokens",
        "users",
        "analytics_cache",
        "data_version",
    }  # last used, when

    def others() -> dict[str, list[str]]:
        with db(a.browser.client).sessions() as s:
            return {
                t.name: sorted(map(repr, s.execute(select(t)).all()))
                for t in Base.metadata.sorted_tables
                if t.name not in prepared_data | used
            }

    before = others()
    buy = {"action": "buy", "security": "7654321", "name": "A fund", "quantity": "2",
           "price": "3", "currency": "USD", "date": "2025-04-01"}  # fmt: skip
    first, _ = stage(a, to, paid(), buy, paid("2025-03-11"), paid(amount="", unclear=["amount"]))
    stage(a, to, paid(), buy, replaces=first["id"])
    stage(a, to, {**buy, "date": "2024-01-01"}, covers=None, source="another")
    stage(a, to, paid(), buy)
    a.call("list_prepared")
    assert others() == before


def test_no_call_of_an_assistant_saves(ready: Assistant) -> None:
    """Whatever is sent, also once the person has answered."""
    a = ready
    to = account(a)
    first, _ = stage(a, to)
    stage(a, to, paid("2025-03-12"), source="an email")
    stage(a, to, paid("2025-05-12", "9"), replaces=first["id"])
    stage(a, to, paid("2025-05-12", "9"))
    assert stored(a) == 0
    # Its token opens no route of the app, and there is no tool that saves, answers or removes.
    imp = imports(a)[-1].id
    for method, path in (
        ("POST", f"/api/imports/{imp}/commit"), ("POST", "/api/imports/approve"),
        ("PATCH", f"/api/imports/{imp}/added"), ("POST", f"/api/imports/{imp}/remove-rows"),
    ):  # fmt: skip
        with a._alone() as client:
            resp = client.request(
                method, path, json={}, headers={"Authorization": f"Bearer {a.access}"}
            )
        assert resp.status_code in (401, 403), (path, resp.text)
    assert stored(a) == 0


def test_only_with_the_permission_and_only_by_a_manager(a: Assistant) -> None:
    b = a.browser
    family = pid(b)
    to = account(a)
    a.connect(family)
    assert a.call("stage_rows", **sent(to)).status_code == 403
    a.connect(family, "prepare")
    stage(a, to)
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    asked = b.client.get(f"/api/connector/requests/{a.key()}").json()
    assert asked["portfolios"][0]["offered"] == ["read", "details"]
    # A viewer sees what waits and what was saved, and changes nothing.
    imp = imports(a)[0].id
    assert get(a, f"/api/imports/{imp}")["preview"]["added"]["rows"]
    answer = {"answers": [{"rows": [1], "answer": "leave_out"}]}
    resp = b.client.patch(f"/api/imports/{imp}/added", json=answer)
    assert resp.status_code == 403
    assert b.client.post(f"/api/imports/{imp}/remove-rows", json={"seen": "x"}).status_code == 403
    assert len(imports(a)) == 1


def test_a_manager_who_becomes_a_viewer_sends_nothing_more(a: Assistant) -> None:
    b = a.browser
    family, to = pid(b), account(a)
    share(b, OTHER, Role.MANAGE)
    b.enter(OTHER)
    a.connect(family, "prepare")
    stage(a, to)
    share(b, OTHER, Role.VIEW)
    assert "manage" in refusal(a, to, paid(amount="3"))
    assert len(imports(a)) == 1


def test_another_portfolios_account_and_batch_dont_exist(ready: Assistant) -> None:
    a, b = ready, ready.browser
    with db(b.client).sessions.begin() as s:
        other = Portfolio(name="Other")
        s.add(other)
        s.flush()
        theirs = Account(
            portfolio_id=other.id, institution=Institution.EXCELLENCE, display_name="Secret",
            account_kind=AccountKind.BROKERAGE, cash_model=CashModel.INSIDE, base_currency="ILS",
        )  # fmt: skip
        s.add(theirs)
        s.flush()
        batch = Import(
            portfolio_id=other.id, account_id=theirs.id, institution=Institution.EXCELLENCE,
            report_kind="transactions", file_name="x", file_sha256="3" * 64, raw_path="",
            parser_version=VERSION, status=ImportStatus.STAGED, imported_at=datetime.now(UTC),
        )  # fmt: skip
        s.add(batch)
        s.flush()
        ids = theirs.id, batch.id
    unknown = refusal(a, 987654)
    assert refusal(a, ids[0]) == unknown.replace("987654", str(ids[0]))
    mine = account(a)
    gone = refusal(a, mine, replaces="rows-987654")
    assert refusal(a, mine, replaces=f"rows-{ids[1]}") == gone.replace("987654", str(ids[1]))
    for path in ("", "/removal"):
        error(b.client.get(f"/api/imports/{ids[1]}{path}"), 404, "import_not_found")
    body = {"answers": [{"rows": [1], "answer": "reset"}]}
    error(b.client.patch(f"/api/imports/{ids[1]}/added", json=body), 404, "import_not_found")
    resp = b.client.post(f"/api/imports/{ids[1]}/remove-rows", json={"seen": "x"})
    error(resp, 404, "import_not_found")
    assert get(a, "/api/imports/added") == [] and prepared(a) == []


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"rows": [paid(amount="1,000")]}, "amount"),
        ({"rows": [paid(amount="-5")]}, "amount"),
        ({"rows": [paid(action="rent")]}, "unknown action 'rent'"),
        ({"rows": [paid(action="gift")]}, "action"),
        ({"rows": [paid(through="owner")]}, "through"),
        ({"rows": [paid(currency="shekels")]}, "currency"),
        ({"rows": [paid(day="10/03/2025")]}, "date"),
        ({"rows": [paid(amount="")]}, "row 1"),  # missing, and not said to be unclear
        ({"rows": [paid(day="2025-02-30")]}, "row 1"),
        ({"rows": [paid(comment="more")]}, "comment"),  # never left out silently
        ({"rows": [paid(note="a\0b")]}, "`note` of row 1"),
        ({"rows": [paid(source_text="x\ud800")]}, "Parse error"),
        ({"source": "a\0"}, "`source`"),
        ({"source": "  "}, "`source`"),
        ({"rows": []}, "rows"),
        ({"rows": [paid()] * 201}, "rows"),
        ({"covers": {"first": "2025-02-01", "last": "2025-01-01"}}, "covers"),
        ({"covers": {"first": "2025-01-01", "last": "2099-01-01"}}, "covers"),
        ({"period": {"first": "2025-02-01", "last": "2025-01-01"}}, "period"),
        ({"totals": [{"what": "payout", "currency": "ILS", "amount": "1"}]}, "payout"),
        ({"replaces": "rows-x"}, "rows-x"),
        ({"replaces": "rows-²"}, "rows-"),
    ],
)
def test_a_refusal_says_what_is_wrong_and_keeps_nothing(
    change: dict[str, Any], says: str, ready: Assistant
) -> None:
    said = refusal(ready, account(ready), **change)
    assert says in said, said
    assert imports(ready) == []


def test_days_that_havent_come_and_accounts_that_take_none(ready: Assistant) -> None:
    a = ready
    to = account(a)
    tomorrow = (local_today() + timedelta(days=1)).isoformat()
    assert "hasn't come" in refusal(a, to, paid(tomorrow))
    assert stage(a, to, paid(local_today().isoformat()), covers=None)[0]["status"] == "waiting"
    flat = account(a, "Flat", account_kind=AccountKind.PROPERTY, institution=Institution.MANUAL)
    assert "has no value yet" in refusal(a, flat, covers=None)
    coins = account(a, "Coins", account_kind=AccountKind.CRYPTO, institution=Institution.KRAKEN)
    assert "Nothing was sent" in refusal(a, coins)
    assert len(imports(a)) == 1


def test_a_row_on_a_day_no_row_may_be_added_is_to_settle(ready: Assistant) -> None:
    data, text = stage(ready, account(ready), covers=None)
    assert data["to_settle"] and all(s in text for s in data["to_settle"])
    assert "`replaces`" in text


def test_what_looks_like_a_saved_movement_is_asked_without_its_own_words(
    ready: Assistant,
) -> None:
    a, b = ready, ready.browser
    to = account(a)
    secret = f"paid from {NUMBER}"
    with db(b.client).sessions.begin() as s:
        security = Security(tase_number="2222222", name="קרן", currency="ILS",
                            price_unit="major", kind="etf")  # fmt: skip
        s.add(security)
        s.flush()
        imp = Import(
            portfolio_id=pid(b), account_id=to, institution=Institution.EXCELLENCE,
            report_kind="transactions", file_name=f"{NUMBER}.xlsx", file_sha256="4" * 64,
            raw_path="", parser_version="x", status=ImportStatus.COMMITTED,
            period_from=date(2025, 1, 1), period_to=date(2025, 12, 31),
            imported_at=datetime.now(UTC),
        )  # fmt: skip
        s.add(imp)
        s.flush()
        s.add(Transaction(
            account_id=to, import_id=imp.id, security_id=security.id, value_date=date(2025, 3, 8),
            type=TransactionType.BUY, raw_action=secret, quantity=D(10), price=D(15),
            amount_ccy=D(-150), currency="ILS",
            commission=D(0), fingerprint="f" * 64, file_row_index=1,
            raw_json={"note": secret},
        ))  # fmt: skip
    buy = {"date": "2025-03-10", "action": "buy", "security": "2222222", "quantity": "10",
           "price": "15", "currency": "ILS"}  # fmt: skip
    data, text = stage(a, to, buy, covers=None)
    [asked] = data["asked_about"]
    assert asked == {
        "row": 1, "where": "saved", "day": "2025-03-08", "action": "BUY", "property_item": None,
        "security": asked["security"], "units": "10", "amount": "150", "currency": "ILS",
    }  # fmt: skip
    assert asked["security"] in text and "08/03/2025" in text and "10 units" in text
    said = text + json.dumps(data) + a.call("list_prepared").text
    assert NUMBER not in said
    # The person sees the movement whole.
    [row] = get(a, f"/api/imports/{number(data)}")["preview"]["added"]["rows"]
    assert row["alike"][0]["raw_action"] == secret


def test_guesses_at_an_accounts_number_tell_nothing(ready: Assistant) -> None:
    """What the assistant sent comes back with every longer number hidden, right or wrong."""
    a = ready
    to = account(a)
    stage(a, to, source="alpha 1083 beta 4444 gamma 8391 delta 5555, of 03/05/2025")
    [listed] = prepared(a)
    assert listed["what"] == ('rows from "alpha ••• beta ••• gamma ••• delta •••, of 03/05/2025"')


def test_totals_that_differ_are_said(ready: Assistant) -> None:
    total = {"what": "deposit", "currency": "ILS", "amount": "130"}
    data, text = stage(ready, account(ready), totals=[total])
    assert data["totals_differ"] == [
        {"what": "deposit", "currency": "ILS", "stated": "130", "rows_come_to": "100"}
    ]
    assert "ILS 130" in text and "100" in text


def test_the_same_rows_sent_again_are_one_batch(ready: Assistant) -> None:
    a, b = ready, ready.browser
    to = account(a)
    first, _ = stage(a, to)
    again, text = stage(a, to)
    assert again["status"] == "already_waiting" and again["id"] == first["id"]
    assert "Nothing new" in text
    resp = b.client.post(f"/api/imports/{number(first)}/commit", json={})
    assert resp.status_code == 200, resp.text
    assert stage(a, to)[0]["status"] == "already_saved"
    assert len(imports(a)) == 1
    removal = get(a, f"/api/imports/{number(first)}/removal")
    b.client.post(f"/api/imports/{number(first)}/remove-rows", json={"seen": removal["token"]})
    assert prepared(a)[0]["status"] == "removed"
    assert stage(a, to)[0]["status"] == "waiting"


def test_a_batch_is_replaced_until_the_person_answers(ready: Assistant) -> None:
    a, b = ready, ready.browser
    to = account(a)
    first, _ = stage(a, to)
    second, _ = stage(a, to, paid(amount="101"), replaces=first["id"])
    assert [p["status"] for p in prepared(a)] == ["waiting", "replaced"]
    said = refusal(a, to, paid(amount="102"), replaces=first["id"])
    assert "doesn't wait any more" in said
    # One that can't be read leaves the old one waiting.
    refusal(a, to, paid(amount=""), replaces=second["id"])
    assert prepared(a)[0]["status"] == "waiting"
    body = {"answers": [{"rows": [1], "answer": "leave_out"}]}
    url = f"/api/imports/{number(second)}/added"
    assert b.client.patch(url, json=body).status_code == 200
    assert prepared(a)[0]["can_replace"] is False
    assert "begun to check" in refusal(a, to, paid(amount="102"), replaces=second["id"])
    b.client.patch(url, json={"answers": [{"rows": [1], "answer": "reset"}]})
    stage(a, to, paid(amount="102"), replaces=second["id"])
    assert [p["status"] for p in prepared(a)] == ["waiting", "replaced", "replaced"]


def test_another_connection_cant_replace_it_and_disconnecting_leaves_it(ready: Assistant) -> None:
    a, b = ready, ready.browser
    to = account(a)
    first, _ = stage(a, to)
    other = Assistant(b)
    other.connect(pid(b), "prepare")
    assert "sent no batch" in refusal(other, to, paid(amount="3"), replaces=first["id"])
    assert [p["can_replace"] for p in prepared(other)] == [False]  # the person's own, so listed
    with db(b.client).sessions() as s:
        connection = s.get_one(Import, number(first)).connection_id
    resp = b.client.delete(f"/api/connector/connections/{connection}")
    assert resp.status_code in (200, 204), resp.text
    [imp] = imports(a)
    assert imp.status is ImportStatus.STAGED
    with db(b.client).sessions() as s:
        assert s.get(Connection, connection) is None
    assert imp.connection_id is None
    assert get(a, f"/api/imports/{imp.id}")["preview"]["added"]["assistant"] == "Helper"


def test_the_fiftieth_waits_and_one_more_is_refused(ready: Assistant) -> None:
    a = ready
    to = account(a)
    stage(a, to)
    with db(a.browser.client).sessions.begin() as s:
        first = s.scalars(select(Import)).one()
        columns = {c.key: getattr(first, c.key) for c in Import.__table__.columns if c.key != "id"}
        s.add_all(Import(**{**columns, "file_sha256": f"{n:064}"}) for n in range(48))
    assert stage(a, to, paid(amount="2"))[0]["status"] == "waiting"
    assert len(imports(a)) == 50
    assert "50 batches already wait" in refusal(a, to, paid(amount="3"))
    assert len(imports(a)) == 50


def test_what_makes_room_for_another(ready: Assistant, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connector_rows, "MAX_WAITING", 2)
    a = ready
    to = account(a)
    first, _ = stage(a, to)
    stage(a, to, paid(amount="2"))
    assert "already wait" in refusal(a, to, paid(amount="3"))
    assert stage(a, to)[0]["status"] == "already_waiting"  # no new one
    stage(a, to, paid(amount="3"), replaces=first["id"])
    assert "already wait" in refusal(a, to, paid(amount="4"))
    with db(a.browser.client).sessions.begin() as s:
        for imp in s.scalars(select(Import).where(Import.status == ImportStatus.STAGED)):
            imp.imported_at -= timedelta(days=31)
            imp.ready_at = imp.imported_at
    assert stage(a, to, paid(amount="4"))[0]["status"] == "waiting"


def test_those_nobody_answered_end_as_another_is_sent(ready: Assistant) -> None:
    a = ready
    to = account(a)
    stage(a, to)
    with db(a.browser.client).sessions.begin() as s:
        s.scalars(select(Import)).one().ready_at = datetime.now(UTC) - timedelta(days=31)
    stage(a, to, paid(amount="4"))
    assert [p["status"] for p in prepared(a)] == ["waiting", "ended"]


def test_one_too_old_to_replace_has_ended(ready: Assistant) -> None:
    a = ready
    to = account(a)
    first, _ = stage(a, to)
    with db(a.browser.client).sessions.begin() as s:
        s.scalars(select(Import)).one().ready_at = datetime.now(UTC) - timedelta(days=31)
    assert "doesn't wait any more" in refusal(a, to, paid(amount="4"), replaces=first["id"])
    assert [p["status"] for p in prepared(a)] == ["ended"]


def test_the_rows_to_settle_are_named(ready: Assistant) -> None:
    rows = [paid(f"2025-03-{day}") for day in range(10, 16)]
    [said] = stage(ready, account(ready), *rows, covers=None)[0]["to_settle"]
    assert "row(s) 1, 2, 3, 4, 5, 6 are" in said


def test_an_answer_stays_short_and_huge_ids_are_unknown_ones(ready: Assistant) -> None:
    a = ready
    to = account(a)
    data, text = stage(a, to, *[paid()] * 200)
    assert len(data["asked_about"]) == 50 and data["asked_about_more"] == 19_850
    assert "19850 more" in text and len(text) < 20_000
    assert "no account" in refusal(a, 10**20)
    assert "sent no batch" in refusal(a, to, replaces="rows-" + "9" * 26)


def test_a_row_kept_in_another_tab_is_seen_before_it_is_saved(ready: Assistant) -> None:
    a, b = ready, ready.browser
    data, _ = stage(a, account(a), paid(), paid("2025-07-01", "5"))
    url = f"/api/imports/{number(data)}"

    def say(answer: str) -> str:
        body = {"answers": [{"rows": [2], "answer": answer}]}
        token: str = b.client.patch(f"{url}/added", json=body).json()["preview"]["token"]
        return token

    old, new = say("leave_out"), say("reset")
    error(b.client.post(f"{url}/commit", json={"seen": old}), 409, "preview_changed")
    assert stored(a) == 0
    assert b.client.post(f"{url}/commit", json={"seen": new}).status_code == 200


def test_nothing_is_sent_during_a_rebuild(ready: Assistant) -> None:
    from tik.db.enums import JobKind, JobStatus

    a = ready
    to = account(a)
    with db(a.browser.client).sessions.begin() as s:
        s.add(Job(kind=JobKind.REBUILD, status=JobStatus.RUNNING, created_at=datetime.now(UTC)))
    assert "a few minutes" in refusal(a, to)
    assert imports(a) == []


# --- the person's answers ----------------------------------------------------------------------


def test_the_answers_of_a_person(ready: Assistant) -> None:
    a, b = ready, ready.browser
    to = account(a)
    total = {"what": "deposit", "currency": "ILS", "amount": "250"}
    data, _ = stage(a, to, paid(), paid("2025-03-11"), paid("", unclear=["date"]), totals=[total])
    url = f"/api/imports/{number(data)}/added"
    whole = get(a, f"/api/imports/{number(data)}")["preview"]
    assert {c["code"] for c in whole["conflicts"]} == {
        "added_rows_alike", "added_rows_unclear", "added_totals_differ",
    }  # fmt: skip
    assert whole["ready"] is False
    [alike] = whole["added"]["rows"][1]["alike"]
    assert whole["added"]["rows"][2]["unclear"] == ["date"]
    resp = b.client.patch(url, json={"answers": [
        {"rows": [2], "answer": "same", "other": alike["key"]},
        {"rows": [3], "answer": "leave_out"},
    ]})  # fmt: skip
    assert resp.status_code == 200, resp.text
    now = resp.json()["preview"]
    assert [c["code"] for c in now["conflicts"]] == ["added_totals_differ"]
    assert now["added"]["rows"][1]["same_as"]["number"] == 1
    resp = b.client.patch(url, json={"confirm_totals": "old"})
    error(resp, 409, "preview_changed")
    now = b.client.patch(url, json={"confirm_totals": now["added"]["totals_key"]}).json()["preview"]
    assert now["conflicts"] == [] and now["added"]["totals_confirmed"] is True
    assert now["ready"] is False  # never among those approved together
    error(
        b.client.patch(url, json={"answers": [{"rows": [9], "answer": "reset"}]}),
        422,
        "import_error",
    )
    error(b.client.patch(url, json={"answers": [
        {"rows": [2], "answer": "same", "other": "gone"}]}), 409, "preview_changed")  # fmt: skip
    resp = b.client.post(f"/api/imports/{number(data)}/commit", json={"seen": now["token"]})
    assert resp.status_code == 200, resp.text
    assert stored(a) == 1
    error(b.client.patch(url, json={"confirm_totals": "x"}), 409, "import_not_staged")


def test_removing_a_saved_batch(ready: Assistant) -> None:
    a, b = ready, ready.browser
    to = account(a)
    first, _ = stage(a, to)
    assert b.client.post(f"/api/imports/{number(first)}/commit", json={}).status_code == 200
    second, _ = stage(a, to, paid("2025-03-12"), paid("2025-07-01", "8"), source="an email")
    [row, _] = get(a, f"/api/imports/{number(second)}")["preview"]["added"]["rows"]
    body = {"rows": [1], "answer": "same", "other": row["alike"][0]["key"]}
    b.client.patch(f"/api/imports/{number(second)}/added", json={"answers": [body]})
    assert b.client.post(f"/api/imports/{number(second)}/commit", json={}).status_code == 200
    shown = get(a, f"/api/imports/{number(first)}/removal")
    [left] = shown["left_elsewhere"]
    assert (left["import_id"], left["number"], left["may_add"]) == (number(second), 1, True)
    url = f"/api/imports/{number(first)}/remove-rows"
    error(b.client.post(url, json={"seen": "old"}), 409, "preview_changed")
    back = [{"import_id": number(second), "number": 1}]
    resp = b.client.post(url, json={"seen": shown["token"], "add_back": back})
    assert resp.status_code == 204, resp.text
    assert stored(a) == 2
    error(b.client.post(url, json={"seen": shown["token"]}), 409, "no_rows_to_remove")
    error(b.client.get(f"/api/imports/{number(first)}/removal"), 409, "no_rows_to_remove")
    assert [x["id"] for x in get(a, "/api/imports/added")] == [number(second)]


def test_an_admins_assistant_has_no_admins_rights(ready: Assistant) -> None:
    """What the batch was previewed with isn't what an admin sees, and is never said to it."""
    a, b = ready, ready.browser
    b.enter(ADMIN)
    with db(b.client).sessions() as s:
        assert s.scalar(select(func.count()).select_from(Import)) == 0
    b.enter(MANAGER)
    data, _ = stage(a, account(a))
    with db(b.client).sessions() as s:
        assert not (s.get_one(Import, number(data)).summary_json or {}).get(PREVIEW_BY)
    share(b, ADMIN, Role.MANAGE)
    b.enter(ADMIN)
    shown = b.client.get(f"/api/imports/{number(data)}", headers={"X-Tik-Portfolio": str(pid(b))})
    assert shown.status_code == 200 and shown.json()["preview"]["added"]["rows"]


# --- a property ---


def flat(a: Assistant) -> int:
    first = {"date": "2025-01-05", "amount": "900000", "kind": "purchase"}
    return int(add_home(a.browser.client, name="Flat", first_value=first)["account_id"])


def of_home(action: str, amount: str, day: str, **over: Any) -> dict[str, Any]:
    return {"date": day, "action": action, "currency": "ILS", "amount": amount, **over}


def home_rows(a: Assistant) -> list[tuple[str | None, D]]:
    with db(a.browser.client).sessions() as s:
        found = s.scalars(select(Transaction).order_by(Transaction.value_date, Transaction.id))
        return [(t.property_item, t.amount_ccy) for t in found]


def test_a_bill_leaves_the_rent_before_it_in_place_and_a_statement_asks_about_it(
    ready: Assistant,
) -> None:
    a, b, home = ready, ready.browser, flat(ready)
    typed = rows_file("01/02/2025,rent,owner,ILS,4000,,", home="Flat", covers=TYPED_YEAR)
    imp = staged(upload(b.client, **{"rent.csv": typed})["rent.csv"])
    assert commit(b.client, imp["id"]).status_code == 200
    bills = [of_home("insurance", "890", "2025-02-01", through="owner"),
             of_home("repair", "500", "2025-03-10", through="owner")]  # fmt: skip
    data, text = stage(a, home, *bills, source="two bills", covers=None)
    assert data["to_settle"] == data["asked_about"] == data["notes"] == [], text
    shown = get(a, f"/api/imports/{number(data)}")["preview"]
    assert (shown["diff"]["added"], shown["diff"]["removed"]) == (2, 0)
    assert shown["added"]["rows"][0]["through"] == "owner"
    assert commit(b.client, number(data)).status_code == 200
    kept = [("rent", D(4000)), ("insurance", D(-890)), ("repair", D(-500))]
    assert home_rows(a) == kept
    # The manager's statement of the month after has the same repair.
    lines = [of_home("rent", "4000", "2025-04-01", through="manager"),
             of_home("management_fee", "320", "2025-04-01", through="manager"),
             of_home("repair", "500", "2025-04-02", through="manager"),
             of_home("withdrawal", "3180", "2025-04-09")]  # fmt: skip
    stated = [{"what": w, "currency": "ILS", "amount": n} for w, n in
              (("money_in", "4000"), ("money_out", "820"), ("payout", "3180"))]  # fmt: skip
    data, text = stage(a, home, *lines, source="statement", covers=None, totals=stated)
    assert data["totals_differ"] == []
    [asked] = data["asked_about"]
    assert (asked["row"], asked["property_item"], asked["amount"]) == (3, "repair", "500")
    assert "row 3 may be the repair on 10/03/2025" in text
    [row] = [r for r in get(a, f"/api/imports/{number(data)}")["preview"]["added"]["rows"]
             if r["alike"]]  # fmt: skip
    body = {"rows": [3], "answer": "same", "other": row["alike"][0]["key"]}
    url = f"/api/imports/{number(data)}/added"
    assert b.client.patch(url, json={"answers": [body]}).status_code == 200
    assert commit(b.client, number(data)).status_code == 200
    assert home_rows(a)[3:] == [
        ("rent", D(4000)), ("management_fee", D(-320)), ("withdrawal", D(-3180))]  # fmt: skip


def test_income_tax_on_the_rent_and_its_refund(ready: Assistant) -> None:
    """Tax a manager withheld is money out of the cash they hold, and a refund the owner got is
    not. Each has its own stated total, and a row sent again weeks later is asked about (#465)."""
    a, b, home = ready, ready.browser, flat(ready)
    lines = [of_home("rent", "4000", "2025-04-01", through="manager"),
             of_home("income_tax", "400", "2025-04-01", through="manager", note="2025, Israel"),
             of_home("withdrawal", "3600", "2025-04-09"),
             of_home("income_tax_refund", "150", "2025-04-20", through="owner")]  # fmt: skip

    def stated(**amounts: str) -> list[dict[str, str]]:
        return [{"what": w, "currency": "ILS", "amount": n} for w, n in amounts.items()]

    wrong = stated(income_tax="450", income_tax_refund="100")
    data, _ = stage(a, home, *lines, covers=None, totals=wrong)
    assert [(t["what"], t["stated"], t["rows_come_to"]) for t in data["totals_differ"]] == [
        ("income_tax", "450", "400"), ("income_tax_refund", "100", "150")]  # fmt: skip
    right = stated(money_in="4000", money_out="400", payout="3600", income_tax="400",
                   income_tax_refund="150")  # fmt: skip
    data, _ = stage(a, home, *lines, covers=None, totals=right, replaces=data["id"])
    assert data["totals_differ"] == data["asked_about"] == data["to_settle"] == []
    assert commit(b.client, number(data)).status_code == 200
    assert home_rows(a) == [("rent", D(4000)), ("income_tax", D(-400)), ("withdrawal", D(-3600)),
                            ("income_tax_refund", D(150))]  # fmt: skip

    again = [of_home("income_tax", "400", "2025-05-16", through="owner"),
             of_home("income_tax_refund", "150", "2025-06-04", through="owner"),
             of_home("income_tax", "150", "2025-04-20", through="owner")]  # fmt: skip
    data, _ = stage(a, home, *again, covers=None, source="the authority's letter")
    assert [(q["row"], q["property_item"], q["day"]) for q in data["asked_about"]] == [
        (1, "income_tax", "2025-04-01"), (2, "income_tax_refund", "2025-04-20")]  # fmt: skip
    assert "'through'" in refusal(a, home, of_home("income_tax", "9", "2025-05-01"), covers=None)


def test_what_a_propertys_rows_cant_be(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    bill = of_home("repair", "500", "2025-03-10", through="owner")
    assert "no `covers`" in refusal(a, home, bill)
    assert "'through'" in refusal(a, home, bill | {"through": ""}, covers=None)
    assert "unknown action 'buy'" in refusal(a, home, bill | {"action": "buy"}, covers=None)
    assert imports(a) == []
    # Before the property is known: the day stays whole, though it has the row's number in it.
    data, text = stage(a, home, bill | {"date": "2025-01-04"}, covers=None)
    [why] = data["to_settle"]
    assert "known from 05/01/2025, and row(s) 1 are" in why and why in text
    unsure = bill | {"unclear": ["action", "through"], "through": "", "action": ""}
    data, _ = stage(a, home, unsure, covers=None)
    assert "row(s) 1 have a figure" in data["to_settle"][0]


def test_the_owners_costs_of_a_property_in_dollars_can_be_in_shekels(ready: Assistant) -> None:
    """As paid (#466); a manager's, and the rent, can't, and only those are named."""
    a = ready
    first = {"date": "2025-01-05", "amount": "900000", "kind": "purchase"}
    home = int(
        add_home(a.browser.client, name="Flat", country="US", first_value=first)["account_id"]
    )
    tax = of_home("income_tax", "700", "2025-03-02", through="owner")
    refund = of_home("income_tax_refund", "30", "2025-04-02", through="owner")
    data, text = stage(a, home, tax, refund, of_home("purchase_costs", "50", "2025-01-05"),
                       covers=None)  # fmt: skip
    assert data["to_settle"] == [], text
    fee = of_home("management_fee", "80", "2025-03-05", through="manager")
    rent = of_home("rent", "81", "2025-03-05", through="owner")
    data, _ = stage(a, home, tax | {"amount": "9"}, fee, rent, covers=None, source="another")
    [why] = data["to_settle"]
    assert "row(s) 2, 3 have to be in USD" in why
    told = TEXTS["property_rows"]
    assert any("in shekels" in line and "purchase_costs" in line for line in told.send)
    assert any("Never convert one yourself" in line for line in told.checks)


def test_without_details_what_a_property_holds_and_cost_cant_be_guessed(a: Assistant) -> None:
    """Rows that fit and rows that don't get the same answer, however small the difference; with
    full details it is said. The person sees it on Data."""
    home, b = flat(a), a.browser
    rent = rows_file("01/02/2025,rent,manager,ILS,4321,,", home="Flat", covers=TYPED_YEAR)
    imp = staged(upload(b.client, **{"rent.csv": rent})["rent.csv"])
    assert commit(b.client, imp["id"]).status_code == 200

    def said(action: str, amount: str) -> tuple[list[str], list[str], list[str]]:
        row = of_home(action, amount, "2025-03-02")
        data, _ = stage(a, home, row, covers=None, source=f"{action} {amount}")
        shown = get(a, f"/api/imports/{number(data)}")["preview"]
        codes = [n["code"] for n in shown["warnings"] + shown["conflicts"]]
        return data["to_settle"], data["notes"], codes

    guesses: list[tuple[str, str, list[str]]] = [
        ("withdrawal", "4321", []),
        ("withdrawal", "4326", ["property_cash_negative"]),
        ("purchase_payment", "900000", []),
        ("purchase_payment", "900001", ["property_payments_above_price"]),
    ]
    a.connect(pid(b), "prepare")
    for action, amount, codes in guesses:
        assert said(action, amount) == ([], [connector_rows.SEEN_IN_TIK], codes)
    costs = {"costs": [{"amount": "7"}]}
    assert b.client.patch(f"/api/properties/{home}", json=costs).status_code == 200
    replaced = connector_rows.WITHOUT_FIGURES["added_costs_replaced"]
    assert said("purchase_costs", "8") == ([], [replaced], ["added_costs_replaced"])
    a.connect(pid(b), "prepare", "details")
    assert "5.00 ILS" in said("withdrawal", "4326.00")[1][0]
    assert "900,000.00" in said("purchase_payment", "900001.00")[0][0]


def test_a_waiting_batch_goes_with_its_property(ready: Assistant) -> None:
    a, home = ready, flat(ready)
    stage(a, home, of_home("repair", "500", "2025-03-10", through="owner"), covers=None)
    kept, _ = stage(a, account(a))
    assert a.browser.client.delete(f"/api/properties/{home}?rows=0").status_code == 204
    assert [x["id"] for x in prepared(a)] == [kept["id"]]
    assert [i.id for i in imports(a)] == [number(kept)]
