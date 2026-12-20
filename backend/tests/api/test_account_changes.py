"""Settings an assistant changes at once (docs/plan/21, "Settings changed directly"): an account's
name and expected report and nothing else, each change listed in the app and undone there or by the
assistant, while nothing changed it since. Invented data."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

from threading import Thread
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from tik import account_changes
from tik.api.routes import portfolios
from tik.connector import settings as tool
from tik.connector.names import HIDDEN
from tik.db.base import Base
from tik.db.enums import (
    AccountKind,
    AccountSetting,
    CashModel,
    ImportStatus,
    Institution,
    ReportCadence,
    Role,
)
from tik.db.models import Account, Connection, ConnectorChange, Import, Membership, Portfolio, User
from tik.ingest.fetch import has_api

from .connector import Assistant
from .connector_portfolio import staged
from .test_auth import db, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, rows, share  # noqa: F401 (fixtures)
from .test_connector_reading import made, result
from .test_people import MANAGER
from .test_routes import error

pytestmark = pytest.mark.postgres

NUMBER = "48-391726"


def new_account(a: Assistant, portfolio: int | None = None, **over: Any) -> int:
    with db(a.browser.client).sessions.begin() as s:
        fields = {
            "portfolio_id": portfolio or pid(a.browser), "institution": Institution.EXCELLENCE,
            "external_account_no": NUMBER, "display_name": "Broker",
            "account_kind": AccountKind.BROKERAGE, "cash_model": CashModel.INSIDE,
            "base_currency": "ILS",
        }  # fmt: skip
        account = Account(**(fields | over))
        s.add(account)
        s.flush()
        return account.id


@pytest.fixture
def account(a: Assistant) -> int:
    """An account, and the assistant allowed to change its settings and nothing more."""
    found = new_account(a)
    a.connect(pid(a.browser), "settings")
    return found


def now(a: Assistant, account: int) -> tuple[str, str | None]:
    with db(a.browser.client).sessions() as s:
        found = s.get_one(Account, account)
        return found.display_name, found.report_cadence


def update_it(a: Assistant, account: int, **sent: Any) -> list[dict[str, Any]]:
    data, text = result(a, "update_account", account_id=account, **sent)
    changes: list[dict[str, Any]] = data["changes"]
    assert data["account_id"] == account and data["name"] in text
    assert all(c["says"] in text and c["status"] in text for c in changes)
    done = any(c["status"] in ("changed", "undone") for c in changes)
    assert data["listed_at"].endswith("/#/settings") and (data["listed_at"] in text) is done
    return changes


def refused(a: Assistant, account: int, **sent: Any) -> str:
    said = a.call("update_account", account_id=account, **sent).json()["result"]
    assert said["isError"] is True
    return str(said["content"][0]["text"])


def listed(a: Assistant, portfolio: int | None = None) -> list[dict[str, Any]]:
    headers = {} if portfolio is None else {"X-Tik-Portfolio": str(portfolio)}
    resp = a.browser.client.get("/api/assistant-changes", headers=headers)
    assert resp.status_code == 200, resp.text
    found: list[dict[str, Any]] = resp.json()
    return found


def undo(a: Assistant, change: dict[str, Any], **headers: str) -> Any:
    return a.browser.client.post(f"/api/assistant-changes/{change['id']}/undo", headers=headers)


def statuses(changes: list[dict[str, Any]]) -> list[str]:
    return [c["status"] for c in changes]


# --- changing ----------------------------------------------------------------------------------


def test_both_change_at_once_and_are_listed_with_the_connection(a: Assistant, account: int) -> None:
    changes = update_it(a, account, name="  Main\n broker ", expected_report="quarterly")
    assert now(a, account) == ("Main broker", ReportCadence.QUARTERLY)
    assert [(c["setting"], c["status"], c["before"], c["now"]) for c in changes] == [
        ("name", "changed", "Broker", "Main broker"),
        ("expected_report", "changed", "detected", "quarterly"),
    ]
    report, name = listed(a)  # the newest first
    assert (name["setting"], name["old_value"], name["new_value"]) == (
        "name", "Broker", "Main broker",
    )  # fmt: skip
    assert (report["setting"], report["old_value"], report["new_value"]) == (
        "expected_report", None, "quarterly",
    )  # fmt: skip
    for c in (name, report):
        assert c["account_id"] == account and c["account_name"] == "Main broker"
        assert c["mine"] is True and c["assistant"] == "Helper" and c["sender"]
        assert c["can_undo"] is True and c["undone_at"] is None
    with db(a.browser.client).sessions() as s:
        connection = s.scalars(select(Connection.id)).one()
        assert set(s.scalars(select(ConnectorChange.connection_id))) == {connection}


def test_only_the_two_fields_and_the_list_change(a: Assistant) -> None:
    """Nothing else in the whole database, on a portfolio with every kind of data."""
    found = made(a)
    with db(a.browser.client).sessions() as s:
        broker = next(
            i for i in found.accounts.values() if not has_api(s.get_one(Account, i).institution)
        )
    a.connect(pid(a.browser), "settings")

    def stored() -> dict[str, list[Any]]:
        skip = {"analytics_cache", "connections", "connector_tokens", "users", "data_version",
                "connector_changes"}  # fmt: skip
        with db(a.browser.client).sessions() as s:
            return {
                t.name: sorted(
                    repr({
                        k: v for k, v in r._mapping.items()
                        if t.name != "accounts" or k not in ("display_name", "report_cadence")
                        or r._mapping["id"] != broker
                    })
                    for r in s.execute(select(t))
                )
                for t in Base.metadata.sorted_tables
                if t.name not in skip
            }  # fmt: skip

    before = stored()
    with db(a.browser.client).sessions() as s:
        waits = s.scalar(select(Import.id).where(Import.status == ImportStatus.STAGED).limit(1))
    assert waits is not None  # its preview may be made again, which is no change of its data
    update_it(a, broker, name="Renamed", expected_report="yearly")
    assert now(a, broker) == ("Renamed", ReportCadence.YEARLY)
    after = stored()
    assert {t for t in before if before[t] != after[t]} <= {"jobs"}


def test_what_it_has_already_is_no_change(a: Assistant, account: int) -> None:
    changes = update_it(a, account, name="Broker", expected_report="detected")
    assert statuses(changes) == ["unchanged", "unchanged"]
    assert listed(a) == []


def test_detected_gives_the_report_back_to_the_source(a: Assistant, account: int) -> None:
    update_it(a, account, expected_report="yearly")
    update_it(a, account, expected_report="detected")
    assert now(a, account) == ("Broker", None)


def test_a_report_is_set_only_where_the_person_adds_them(a: Assistant, account: int) -> None:
    home = new_account(a, institution=Institution.MANUAL, account_kind=AccountKind.PROPERTY,
                       external_account_no=None, display_name="Home")  # fmt: skip
    coins = new_account(a, institution=Institution.KRAKEN, account_kind=AccountKind.CRYPTO,
                        external_account_no=None, display_name="Coins")  # fmt: skip
    [name, report] = update_it(a, home, name="Our home", expected_report="yearly")
    assert (name["status"], report["status"]) == ("changed", "refused")
    assert "property" in report["says"]
    [report] = update_it(a, coins, expected_report="monthly")
    assert report["status"] == "refused" and "fetches" in report["says"]
    assert now(a, home) == ("Our home", None) and now(a, coins) == ("Coins", None)


def test_wrong_calls(a: Assistant, account: int) -> None:
    assert "Say what to change" in refused(a, account)
    assert "not both" in refused(a, account, name="X", undo=True)
    assert "changed nothing" in refused(a, account, undo=True)
    refused(a, account, expected_report="on_fetch")
    refused(a, account, name="x" * 201)
    [empty] = update_it(a, account, name="\u200f ")
    assert empty["status"] == "refused"
    assert now(a, account) == ("Broker", None) and listed(a) == []


def test_at_most_fifty_a_day(a: Assistant, account: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(account_changes, "MOST_A_DAY", 2)
    update_it(a, account, name="One")
    assert statuses(update_it(a, account, name="Two", expected_report="yearly")) == [
        "changed", "refused",
    ]  # fmt: skip
    assert now(a, account) == ("Two", None)
    update_it(a, account, undo=True)  # taking back always may
    assert now(a, account) == ("One", None)


def test_the_accounts_question_of_a_waiting_file_names_it_anew(a: Assistant, account: int) -> None:
    with db(a.browser.client).sessions.begin() as s:
        found = s.get_one(Account, account)
        waits = staged(s, s.get_one(Portfolio, found.portfolio_id), found, "x")
        waits.account_id = None
        s.flush()
        before = s.execute(select(Import.__table__).where(Import.id == waits.id)).one()
        import_id = waits.id
    update_it(a, account, name="Renamed")
    with db(a.browser.client).sessions() as s:
        assert s.execute(select(Import.__table__).where(Import.id == import_id)).one() != before


# --- account numbers ---------------------------------------------------------------------------


def test_a_name_tells_nothing_of_a_number(a: Assistant, account: int) -> None:
    """Without full details: list_accounts hides a part of a number, which a guess would reveal."""
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Account, account).display_name = f"Broker {NUMBER}, since 2019"
    guesses = [f"Is it {g}" for g in (NUMBER, "3917", "1234", "39 17", "5-6-7-8")]
    said = [update_it(a, account, name=g)[0] for g in guesses]
    assert {c["status"] for c in said} == {"refused"} and len({c["says"] for c in said}) == 1
    [hidden] = update_it(a, account, name=f"Old {HIDDEN}")
    assert hidden["status"] == "refused" and "whole name" in hidden["says"]
    # What it can see already may stay.
    [kept] = update_it(a, account, name="Broker since 2019")
    assert kept["status"] == "changed"
    assert kept["before"] == f"Broker {HIDDEN}, since 2019"
    resp = a.call("update_account", account_id=account, undo=True)
    assert HIDDEN in resp.text and NUMBER not in resp.text and "1726" not in resp.text
    assert now(a, account)[0] == f"Broker {NUMBER}, since 2019"  # the whole of it is back


def test_with_full_details_any_name(a: Assistant, account: int) -> None:
    [connection] = a.browser.client.get("/api/connector/connections").json()
    a.connect(pid(a.browser), "details", "settings", renew=connection["id"])
    [change] = update_it(a, account, name=f"Broker {NUMBER}")
    assert change["status"] == "changed" and change["now"] == f"Broker {NUMBER}"


@pytest.mark.parametrize(
    ("number", "guesses", "free"),
    [
        ("385", ["350a351a385", "385", "999"], "Savings 2"),  # its parts are hidden too
        ("AB-12", ["x AB-11 y AB-12", "ab-12", "12"], "Savings 2"),
        ("A1B2", ["A1B2", "a1 b3"], "Savings 2"),
        ("7x", ["7x", "8x"], "Savings"),
        ("MAIN", ["main", "Savings"], None),  # any word may be it
        (NUMBER, ["1234", "1 x 2 y 3 z 4"], "Savings 200"),
    ],
)
def test_a_guess_of_any_number_is_refused_right_or_wrong(
    a: Assistant, number: str, guesses: list[str], free: str | None
) -> None:
    account = new_account(a, external_account_no=number)
    a.connect(pid(a.browser), "settings")
    said = [update_it(a, account, name=g)[0] for g in guesses]
    assert {c["status"] for c in said} == {"refused"} and len({c["says"] for c in said}) == 1
    if free is not None:
        [change] = update_it(a, account, name=free)
        assert (change["status"], change["now"]) == ("changed", free)


@pytest.mark.parametrize(
    ("number", "seen", "guesses"),
    [
        ("A12B34", "12 of 34, 2019", ["12 34", "A12B34", "A12C34", "34 of 12"]),
        ("12 A 34", "12 B 34", ["12 A 34", "12 C 34"]),
        ("3/", "3", ["3/", "3-", "Flat 3"]),
        (NUMBER, "Since 2019", ["2019 5", "20195"]),
    ],
)
def test_what_it_sees_cant_be_put_together_to_a_number(
    a: Assistant, number: str, seen: str, guesses: list[str]
) -> None:
    account = new_account(a, external_account_no=number, display_name=seen)
    a.connect(pid(a.browser), "settings")
    for guess in guesses:
        assert update_it(a, account, name=guess)[0]["status"] == "refused", guess


# --- undoing -----------------------------------------------------------------------------------


def test_undone_in_the_app(a: Assistant, account: int) -> None:
    update_it(a, account, name="Main", expected_report="yearly")
    report, name = listed(a)
    assert undo(a, name).status_code == 204
    assert now(a, account) == ("Broker", ReportCadence.YEARLY)
    assert undo(a, report).status_code == 204
    assert now(a, account) == ("Broker", None)
    assert all(c["undone_at"] and not c["can_undo"] for c in listed(a))
    error(undo(a, name), 409, "changed_since")


def test_undo_is_refused_when_the_value_changed_since(a: Assistant, account: int) -> None:
    update_it(a, account, name="Main", expected_report="yearly")
    resp = a.browser.client.patch(f"/api/accounts/{account}", json={"display_name": "My own"})
    assert resp.status_code == 200
    report, name = listed(a)
    assert (name["can_undo"], report["can_undo"]) == (False, True)
    error(undo(a, name), 409, "changed_since")
    # The assistant's undo takes back the other one.
    changes = {c["setting"]: c for c in update_it(a, account, undo=True)}
    assert changes["name"]["status"] == "refused" and "changed again" in changes["name"]["says"]
    assert changes["expected_report"]["status"] == "undone"
    assert now(a, account) == ("My own", None)


def test_the_assistant_undoes_one_call_after_the_other(a: Assistant, account: int) -> None:
    update_it(a, account, name="One")
    update_it(a, account, name="Two", expected_report="monthly")
    assert statuses(update_it(a, account, undo=True)) == ["undone", "undone"]
    assert now(a, account) == ("One", None)
    assert statuses(update_it(a, account, undo=True)) == ["undone"]
    assert now(a, account) == ("Broker", None)
    refused(a, account, undo=True)


def test_an_older_change_is_undone_after_the_newer_one(a: Assistant, account: int) -> None:
    update_it(a, account, name="One")
    update_it(a, account, name="Two")
    newer, older = listed(a)
    error(undo(a, older), 409, "changed_since")
    assert undo(a, newer).status_code == 204
    assert undo(a, older).status_code == 204
    assert now(a, account)[0] == "Broker"


def test_a_value_set_again_is_undone_by_its_last_change(a: Assistant, account: int) -> None:
    """What the person set in between comes back, not what was there before the first change."""
    update_it(a, account, name="Main")
    path = f"/api/accounts/{account}"
    assert a.browser.client.patch(path, json={"display_name": "Mine"}).status_code == 200
    update_it(a, account, name="Main")
    last, first = listed(a)
    assert (last["can_undo"], first["can_undo"]) == (True, False)
    error(undo(a, first), 409, "changed_since")
    assert undo(a, last).status_code == 204
    assert now(a, account)[0] == "Mine"
    assert not any(c["can_undo"] for c in listed(a))


# --- who may -----------------------------------------------------------------------------------


def test_it_needs_the_permission_and_a_manager(a: Assistant) -> None:
    b, account = a.browser, new_account(a)
    a.connect(pid(b), "details", "prepare")
    assert a.call("update_account", account_id=account, name="X").status_code == 403
    a.connect(pid(b), "settings")
    with db(b.client).sessions.begin() as s:
        me = s.execute(select(User.id).where(User.email == MANAGER)).scalar_one()
        s.execute(update(Membership).where(Membership.user_id == me).values(role=Role.VIEW))
    assert "manages the portfolio" in refused(a, account, name="X")
    assert now(a, account)[0] == "Broker" and rows(b, ConnectorChange) == 0


def test_turned_off_in_settings_it_stops(a: Assistant, account: int) -> None:
    client = a.browser.client
    [connection] = client.get("/api/connector/connections").json()
    assert connection["allowed"] == ["read", "settings"]
    resp = client.patch(
        f"/api/connector/connections/{connection['id']}", json={"turn_off": "settings"}
    )
    assert resp.status_code == 204
    assert a.call("update_account", account_id=account, name="X").status_code == 403


def test_a_permission_turned_off_meanwhile_stops_it(
    a: Assistant, account: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tool.lock_portfolio

    def meanwhile(session: Any, portfolio: Any) -> None:
        real(session, portfolio)
        session.execute(update(Connection).values(allowed="read prepare"))

    monkeypatch.setattr(tool, "lock_portfolio", meanwhile)
    refused(a, account, name="X")
    assert now(a, account)[0] == "Broker"


def test_another_portfolios_account_and_changes_are_as_if_missing(
    a: Assistant, account: int
) -> None:
    b, first = a.browser, pid(a.browser)
    second = b.portfolio("Second")
    theirs = new_account(a, second)
    assert refused(a, theirs, name="X") == refused(a, 99999, name="X")
    assert refused(a, theirs, undo=True) == refused(a, 99999, undo=True)
    update_it(a, account, name="Main")
    assert listed(a, second) == []
    [change] = listed(a, first)
    error(undo(a, change, **{"X-Tik-Portfolio": str(second)}), 404, "change_not_found")
    assert now(a, account)[0] == "Main" and now(a, theirs)[0] == "Broker"


def test_a_viewer_sees_whose_but_not_which_and_undoes_nothing(a: Assistant, account: int) -> None:
    update_it(a, account, name="Main")
    share(a.browser, OTHER, Role.VIEW)
    a.browser.enter(OTHER)
    [change] = listed(a)
    assert change["mine"] is False and change["sender"] and change["assistant"] is None
    error(undo(a, change), 403, "forbidden")


def test_someone_who_left_isnt_named(a: Assistant, account: int) -> None:
    update_it(a, account, name="Main")
    share(a.browser, OTHER, Role.MANAGE)
    a.browser.enter(OTHER)
    assert listed(a)[0]["sender"]
    with db(a.browser.client).sessions.begin() as s:
        me = s.execute(select(User.id).where(User.email == MANAGER)).scalar_one()
        s.execute(delete(Membership).where(Membership.user_id == me))
    assert listed(a)[0]["sender"] is None


def test_another_manager_undoes_it_and_their_assistant_doesnt(a: Assistant, account: int) -> None:
    update_it(a, account, name="Main")
    b, family = a.browser, pid(a.browser)
    share(b, OTHER, Role.MANAGE)
    b.enter(OTHER)
    other = Assistant(b)
    other.connect(family, "settings")
    refused(other, account, undo=True)  # not its person's
    [change] = listed(a)
    assert undo(a, change).status_code == 204
    assert now(a, account)[0] == "Broker"


def test_a_token_undoes_nothing_in_the_app(a: Assistant, account: int) -> None:
    update_it(a, account, name="Main")
    [change] = listed(a)
    headers = {"Authorization": f"Bearer {a.access}", "X-Tik-Csrf": "1"}
    with a._alone() as client:
        error(client.get("/api/assistant-changes", headers=headers), 401, "signed_out")
        path = f"/api/assistant-changes/{change['id']}/undo"
        error(client.post(path, headers=headers), 401, "signed_out")
    assert now(a, account)[0] == "Main"


def test_nothing_changes_during_a_rebuild(
    a: Assistant, account: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    update_it(a, account, name="Main")
    [change] = listed(a)
    monkeypatch.setattr("tik.api.guard.rebuild_active", lambda _: True)
    assert "rebuilding" in refused(a, account, name="X")
    error(undo(a, change), 409, "rebuild_running")
    assert now(a, account)[0] == "Main"


def test_the_list_outlives_the_connection_and_the_person(a: Assistant, account: int) -> None:
    update_it(a, account, name="Main")
    client = a.browser.client
    [connection] = client.get("/api/connector/connections").json()
    client.delete(f"/api/connector/connections/{connection['id']}")
    [change] = listed(a)
    assert change["assistant"] == "Helper" and change["can_undo"] is True
    with db(client).sessions.begin() as s:
        s.execute(update(ConnectorChange).values(user_id=None))
    [change] = listed(a)
    assert (change["sender"], change["assistant"], change["mine"]) == (None, None, False)
    with db(client).sessions.begin() as s:
        s.delete(s.get_one(Account, account))
    assert rows(a.browser, ConnectorChange) == 0


# --- at once -----------------------------------------------------------------------------------


@pytest.mark.postgres_only
def test_an_undo_waits_for_the_persons_own_change_in_flight(
    a: Assistant, account: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person renames it while an undo has begun: theirs stays."""
    update_it(a, account, name="Main")
    [change] = listed(a)
    database = db(a.browser.client)
    person = database.sessions()
    real = account_changes.held
    person.get_one(Account, account).display_name = "My own"
    person.flush()  # holds the row
    waiting: list[Thread] = []

    def held(session: Session, *ids: int) -> Account | None:
        commit = Thread(target=person.commit)
        waiting.append(commit)
        commit.start()
        return real(session, *ids)

    monkeypatch.setattr(portfolios.account_changes, "held", held)
    error(undo(a, change), 409, "changed_since")
    waiting[0].join(30)
    person.close()
    assert now(a, account)[0] == "My own"


def test_a_setting_is_always_one_of_the_two() -> None:
    assert {s.value for s in AccountSetting} == {"name", "expected_report"}
    with pytest.raises(ValueError, match="has a name"):
        account_changes.put(Session(), Account(), AccountSetting.NAME, None)
