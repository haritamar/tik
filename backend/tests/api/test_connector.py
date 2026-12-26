"""The connector's sign-in, consent, connections and endpoint (docs/plan/21, "Tests that bind it").
A hosted app with a stand-in for the sign-in provider and for the assistants' sites."""

from __future__ import annotations

import json
import logging
import secrets
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from tik import access, connections
from tik.api.main import create_app
from tik.config import (
    REPO_ROOT,
    AuthConfig,
    ConfigError,
    connector_enabled,
    get_auth_config,
    get_settings,
)
from tik.connector import calling, clients, oauth, server, tools
from tik.connector.permissions import Permission, parse, write
from tik.connector.tools import ConnectorTool
from tik.db.enums import Role
from tik.db.models import (
    Connection,
    ConnectorClient,
    ConnectorCode,
    ConnectorRequest,
    ConnectorToken,
    ErrorLog,
    Membership,
    Portfolio,
    User,
)

from .connector import (
    ASSISTANT,
    BACK,
    LEGACY,
    MODERN,
    RESOURCE,
    SITE,
    VERIFIER,
    Assistant,
    Documents,
    answer_of,
    challenge,
    refused,
    server_env,
)
from .test_auth import _Any, db, fake, finish, hosted  # noqa: F401 (fixtures)
from .test_people import ADMIN, MANAGER, Browser
from .test_routes import error

pytestmark = pytest.mark.postgres  # access control and locks

OTHER = "dan@example.com"


@pytest.fixture
def documents(monkeypatch: pytest.MonkeyPatch) -> Documents:
    found = Documents()
    monkeypatch.setattr(clients, "read", found.read)
    return found


@pytest.fixture
def b(
    hosted: None,  # noqa: F811
    fake: Any,  # noqa: F811
    documents: Documents,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Browser]:
    server_env(monkeypatch)
    with TestClient(create_app(), base_url=SITE, headers={"X-Tik-Csrf": "1"}) as client:
        yield Browser(client, fake)


@pytest.fixture
def a(b: Browser) -> Assistant:
    """An assistant, and a manager signed in with one portfolio."""
    b.enter(MANAGER)
    b.portfolio()
    return Assistant(b)


def pid(b: Browser) -> int:
    return int(b.client.get("/api/portfolios").json()[0]["id"])


def rows(b: Browser, model: Any) -> int:
    with db(b.client).sessions() as s:
        return s.scalar(select(func.count()).select_from(model)) or 0


def listed(b: Browser) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = b.client.get("/api/connector/connections").json()
    return found


def back_in_time(b: Browser, column: Any, by: timedelta) -> None:
    """Every value of the column, that much earlier."""
    with db(b.client).sessions.begin() as s:
        for row in s.scalars(select(column.class_).where(column.is_not(None))):
            setattr(row, column.key, getattr(row, column.key) - by)


def share(b: Browser, email: str, role: Role) -> None:
    with db(b.client).sessions.begin() as s:
        access.add_member(s, email=email, portfolio=s.scalars(select(Portfolio)).one(), role=role)


# --- where it is -------------------------------------------------------------------------------


def test_the_two_documents_say_where_to_sign_in(b: Browser) -> None:
    resource = b.client.get("/.well-known/oauth-protected-resource/api/connector/mcp")
    assert resource.json() == {
        "resource": RESOURCE,
        "resource_name": "tik",
        "authorization_servers": [SITE],
        "scopes_supported": ["read", "details", "prepare", "settings"],
        "bearer_methods_supported": ["header"],
    }
    found = b.client.get("/.well-known/oauth-authorization-server")
    about = found.json()
    assert about["issuer"] == SITE
    assert about["authorization_endpoint"] == f"{SITE}/api/connector/authorize"
    assert about["token_endpoint"] == f"{SITE}/api/connector/token"
    assert about["revocation_endpoint"] == f"{SITE}/api/connector/revoke"
    assert about["code_challenge_methods_supported"] == ["S256"]
    # What makes an assistant come with its document, and not register.
    assert about["client_id_metadata_document_supported"] is True
    assert about["token_endpoint_auth_methods_supported"] == ["none"]
    assert about["authorization_response_iss_parameter_supported"] is True
    assert "registration_endpoint" not in about
    for resp in (resource, found):
        assert resp.headers["cache-control"] == "no-store"
        assert not [h for h in resp.headers if h.startswith("access-control")]


ADDRESSES = [
    ("GET", "/.well-known/oauth-authorization-server"),
    ("GET", "/.well-known/oauth-protected-resource/api/connector/mcp"),
    ("GET", "/api/connector/authorize?client_id=x"),
    ("POST", "/api/connector/token"),
    ("POST", "/api/connector/revoke"),
    ("POST", "/api/connector/mcp"),
    ("GET", "/api/connector/mcp"),
    ("GET", "/api/connector/connections"),
    ("PATCH", "/api/connector/connections/1"),
    ("DELETE", "/api/connector/connections/1"),
    ("GET", "/api/connector/requests/k"),
    ("POST", "/api/connector/requests/k/agree"),
    ("POST", "/api/connector/requests/k/decline"),
]


@pytest.mark.parametrize(("name", "value"), [("TIK_CONNECTOR", "0"), ("TIK_MODE", "local")])
def test_turned_off_or_off_a_server_every_address_answers_404(
    hosted: None,  # noqa: F811
    fake: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
) -> None:
    server_env(monkeypatch)
    monkeypatch.setenv(name, value)
    with TestClient(create_app(), base_url=SITE, headers={"X-Tik-Csrf": "1"}) as client:
        Browser(client, fake).enter(MANAGER)
        assert client.get("/api/me").json()["connector_address"] is None
        for method, path in ADDRESSES:
            body = {"portfolio_id": 1, "allow": [], "turn_off": "details"}
            if "agree" in path:
                body.pop("turn_off")
            elif method == "PATCH":
                body = {"turn_off": "details"}
            resp = client.request(method, path, json=body, follow_redirects=False)
            assert resp.status_code == 404, f"{method} {path}"


SIGN_IN = AuthConfig(mode="oidc", public_url=SITE)


@pytest.mark.parametrize("value", [None, "", " ", "1", "true", "yes", "on", " ON "])
def test_a_server_takes_assistants_unless_told_not_to(value: str | None) -> None:
    env = {"TIK_MODE": "server"} | ({} if value is None else {"TIK_CONNECTOR": value})
    assert connector_enabled(SIGN_IN, env)
    assert not connector_enabled(AuthConfig(), env)  # no sign-in
    assert not connector_enabled(replace(SIGN_IN, public_url="http://testserver"), env)
    assert not connector_enabled(SIGN_IN, env | {"TIK_MODE": "local"})
    assert not connector_enabled(SIGN_IN, env | {"TIK_MODE": ""})


@pytest.mark.parametrize("value", ["0", "false", "no", "off", " Off "])
def test_the_setting_turns_it_off(value: str) -> None:
    assert not connector_enabled(SIGN_IN, {"TIK_MODE": "server", "TIK_CONNECTOR": value})


@pytest.mark.parametrize("mode", ["server", "local"])
def test_an_unknown_value_is_refused(mode: str) -> None:
    with pytest.raises(ConfigError, match=r"TIK_CONNECTOR must be '1' .* not 'disabled'"):
        connector_enabled(SIGN_IN, {"TIK_MODE": mode, "TIK_CONNECTOR": "disabled"})


def test_tik_doesnt_start_with_an_unknown_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_CONNECTOR", "disabled")
    with pytest.raises(ConfigError, match="TIK_CONNECTOR"):
        create_app()


@pytest.mark.parametrize("value", [None, "1"])
def test_a_local_tik_takes_no_assistants(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value:
        monkeypatch.setenv("TIK_CONNECTOR", value)
    assert not connector_enabled(get_auth_config())
    with TestClient(create_app()) as client:
        assert client.get("/api/me").json()["connector_address"] is None
        error(client.get("/api/connector/connections"), 404, "not_found")
        error(client.get("/.well-known/oauth-authorization-server"), 404, "not_found")


def test_a_cdn_sends_both_documents_to_the_app() -> None:
    rewrites = json.loads((REPO_ROOT / "firebase.json").read_text())["hosting"]["rewrites"]
    to_app = {r["source"] for r in rewrites if "run" in r}
    assert {server.SERVER_METADATA_PATH, server.RESOURCE_METADATA_PATH, "/api/**"} <= to_app


# --- the request, and the consent page ---------------------------------------------------------


def test_signed_out_the_person_signs_in_first_and_comes_back(
    b: Browser, documents: Documents
) -> None:
    b.enter(MANAGER)
    pid_ = b.portfolio()
    b.client.post("/api/auth/logout")
    assistant = Assistant(b)
    to = assistant.ask()
    assert to.startswith("/api/auth/login?next=")
    # Nothing a stranger sends makes tik read an address, or write a row.
    assert documents.reads == [] and rows(b, ConnectorRequest) == 0
    login = b.client.get(to, follow_redirects=False)
    query = parse_qs(urlparse(login.headers["location"]).query)
    b.fake.nonce = query["nonce"][0]
    back = finish(b.client, query).headers["location"]
    assert back.startswith("/api/connector/authorize?")
    page = b.client.get(back, follow_redirects=False).headers["location"]
    assert page.startswith("/#/connect/") and documents.reads == [ASSISTANT]
    asked = b.client.get(f"/api/connector/requests/{page.removeprefix('/#/connect/')}").json()
    assert asked["name"] == "Helper" and asked["portfolios"][0]["id"] == pid_


def test_the_longest_request_fits_the_cookie_it_waits_in(b: Browser) -> None:
    assistant = Assistant(b)
    short = len("/api/connector/authorize?") + len(
        "&".join(f"{k}={v}" for k, v in assistant.request().items())
    )
    to = assistant.ask(state=secrets.token_urlsafe(2000)[: 1900 - short])
    assert to.startswith("/api/auth/login?next=")
    login = b.client.get(to, follow_redirects=False)
    assert len(login.headers["set-cookie"]) < 4096
    query = parse_qs(urlparse(login.headers["location"]).query)
    b.fake.claims = {"email": MANAGER}
    b.fake.nonce = query["nonce"][0]
    assert finish(b.client, query).headers["location"].startswith("/api/connector/authorize?")
    assert assistant.ask(state="s" * 2000) == "/?error=request_too_long#/connect"


def test_the_consent_page_says_who_asks_and_where_they_are_sent_back(a: Assistant) -> None:
    b = a.browser
    share(b, OTHER, Role.VIEW)
    asked = b.client.get(f"/api/connector/requests/{a.key(scope='read details nonsense')}").json()
    assert asked == {
        "name": "Helper",
        "host": "assistant.example",
        "on_this_computer": False,
        "asked": ["read", "details"],
        "portfolios": [
            {"id": pid(b), "name": "Family", "role": "manage",
             "offered": ["read", "details", "prepare", "settings"],
             "has_other_members": True},
        ],
        "demo": None,
        "connections": [],
        "full": False,
    }  # fmt: skip


def test_anyone_elses_request_answers_as_a_missing_one(a: Assistant) -> None:
    b = a.browser
    key = a.key()
    b.enter(OTHER)
    other = b.portfolio("Theirs")
    url = f"/api/connector/requests/{key}"
    body = {"portfolio_id": other, "allow": []}
    answers = (
        b.client.get(url),
        b.client.post(f"{url}/agree", json=body),
        b.client.post(f"{url}/decline"),
        b.client.get("/api/connector/requests/none"),
    )
    for resp in answers:
        error(resp, 404, "connect_request_not_found")
    b.enter(MANAGER)
    assert b.client.get(url).status_code == 200


def test_a_request_waits_10_minutes_and_is_answered_once(a: Assistant) -> None:
    b = a.browser
    url = f"/api/connector/requests/{a.key()}"
    body = {"portfolio_id": pid(b), "allow": []}
    assert b.client.post(f"{url}/agree", json=body).status_code == 200
    error(b.client.post(f"{url}/agree", json=body), 404, "connect_request_not_found")
    error(b.client.post(f"{url}/decline"), 404, "connect_request_not_found")
    late = f"/api/connector/requests/{a.key()}"
    back_in_time(b, ConnectorRequest.created_at, timedelta(minutes=10, seconds=1))
    error(b.client.get(late), 404, "connect_request_not_found")
    error(b.client.post(f"{late}/agree", json=body), 404, "connect_request_not_found")
    a.key()  # the next one clears those that are over
    assert rows(b, ConnectorRequest) == 1


def test_agreeing_needs_the_apps_own_page(a: Assistant) -> None:
    url = f"/api/connector/requests/{a.key()}/agree"
    body = {"portfolio_id": pid(a.browser), "allow": ["details"]}
    resp = a.browser.client.post(url, json=body, headers={"X-Tik-Csrf": ""})
    error(resp, 403, "csrf")
    resp = a.browser.client.post(url, json=body, headers={"Origin": "https://evil.example"})
    error(resp, 403, "csrf")


def test_declining_goes_back_with_nothing(a: Assistant) -> None:
    b = a.browser
    back = b.client.post(f"/api/connector/requests/{a.key()}/decline").json()["address"]
    assert back.startswith(BACK)
    said = answer_of(back)
    assert (said["error"], said["state"], said["iss"]) == ("access_denied", "a state", SITE)
    assert "code" not in said and rows(b, ConnectorCode) == 0


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge": None, "code_challenge_method": None}, "invalid_request"),
        ({"code_challenge": "short"}, "invalid_request"),
        ({"resource": None}, "invalid_target"),
        ({"resource": "https://other.example/mcp"}, "invalid_target"),
        ({"resource": f"{RESOURCE}/"}, "invalid_target"),
        ({"response_type": "token"}, "unsupported_response_type"),
    ],
)
def test_a_request_that_is_wrong_goes_back_to_the_assistant(
    a: Assistant, over: dict[str, str | None], code: str
) -> None:
    # Nobody is sent on by a link alone: only to an assistant they have connected.
    assert a.ask(**over) == "/?error=bad_request#/connect"
    a.connect(pid(a.browser))
    to = a.ask(**over)
    assert to.startswith(f"{BACK}?")
    said = answer_of(to)
    assert (said["error"], said["state"], said["iss"]) == (code, "a state", SITE)
    assert rows(a.browser, ConnectorRequest) == 0


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"redirect_uri": "https://evil.example/callback"}, "bad_request"),
        ({"redirect_uri": f"{BACK}/"}, "bad_request"),
        ({"redirect_uri": f"{BACK}?x=1"}, "bad_request"),
        ({"redirect_uri": None}, "bad_request"),
        ({"redirect_uri": "javascript:alert(1)"}, "bad_request"),
        ({"client_id": "https://nobody.example/client.json"}, "unknown_assistant"),
        ({"client_id": "a-registered-name"}, "unknown_assistant"),
        ({"client_id": None}, "unknown_assistant"),
    ],
)
def test_nobody_is_sent_to_an_address_that_isnt_the_assistants(
    a: Assistant, over: dict[str, str | None], code: str
) -> None:
    assert a.ask(**over) == f"/?error={code}#/connect"


def test_a_repeated_parameter_is_refused(a: Assistant) -> None:
    for more in ("&state=b", f"&redirect_uri={BACK}", f"&resource={RESOURCE}"):
        url = f"/api/connector/authorize?{urlencode(a.request())}{more}"
        resp = a.browser.client.get(url, follow_redirects=False)
        assert "#/connect/" not in resp.headers["location"]


def test_a_document_is_kept_as_long_as_it_says(a: Assistant, documents: Documents) -> None:
    a.ask()
    a.ask()
    assert documents.reads == [ASSISTANT]
    back_in_time(a.browser, ConnectorClient.fresh_until, timedelta(hours=2))
    documents.add(ASSISTANT, "Renamed", "https://assistant.example/new")
    assert a.ask() == "/?error=bad_request#/connect"  # the address is no longer in it
    a.back = "https://assistant.example/new"
    asked = a.browser.client.get(f"/api/connector/requests/{a.key()}").json()
    assert asked["name"] == "Renamed" and len(documents.reads) == 2
    # One that can't be read any more isn't trusted from before.
    back_in_time(a.browser, ConnectorClient.fresh_until, timedelta(hours=2))
    documents.documents.clear()
    assert a.ask() == "/?error=unknown_assistant#/connect"


def test_an_assistant_on_this_computer_may_use_any_port(a: Assistant, documents: Documents) -> None:
    documents.add(ASSISTANT, "Helper", "http://localhost/callback")
    a.back = "http://localhost:49152/callback"
    asked = a.browser.client.get(f"/api/connector/requests/{a.key()}").json()
    assert asked["host"] == "localhost" and asked["on_this_computer"] is True
    assert a.exchange(a.agree(pid(a.browser))).status_code == 200
    assert a.ask(redirect_uri="http://localhost:49152/other").startswith("/?error=")
    assert a.ask(redirect_uri="http://127.0.0.1:49152/callback").startswith("/?error=")


# --- what may be allowed -----------------------------------------------------------------------


def test_a_viewer_may_allow_both_kinds_of_reading_and_nothing_else(a: Assistant) -> None:
    b = a.browser
    family = pid(b)
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    asked = b.client.get(f"/api/connector/requests/{a.key()}").json()
    assert asked["portfolios"][0]["offered"] == ["read", "details"]
    for more in ("prepare", "settings"):
        url = f"/api/connector/requests/{a.key()}/agree"
        body = {"portfolio_id": family, "allow": [more]}
        error(b.client.post(url, json=body), 422, "not_offered")
    a.connect(family, "details")
    assert listed(b)[0]["allowed"] == ["read", "details"]


def test_only_a_portfolio_of_theirs_and_never_the_demo_by_its_id(a: Assistant) -> None:
    b = a.browser
    with db(b.client).sessions.begin() as s:
        s.add_all([Portfolio(name="Demo", is_demo=True), Portfolio(name="Not theirs")])
    with db(b.client).sessions() as s:
        ids = {o.name: o.id for o in s.scalars(select(Portfolio))}
    key = a.key()
    asked = b.client.get(f"/api/connector/requests/{key}").json()
    assert [p["name"] for p in asked["portfolios"]] == ["Family"]
    for name in ("Demo", "Not theirs"):
        body = {"portfolio_id": ids[name], "allow": []}
        resp = b.client.post(f"/api/connector/requests/{key}/agree", json=body)
        error(resp, 404, "portfolio_not_found")


def test_the_token_names_what_was_granted_not_what_was_asked(a: Assistant) -> None:
    code = a.agree(pid(a.browser), scope="read details offline_access")
    answer = a.exchange(code).json()
    assert answer["scope"] == "read offline_access"
    assert answer["token_type"] == "Bearer" and answer["expires_in"] == 3600
    code = a.agree(pid(a.browser), "details", scope="read")
    assert a.exchange(code).json()["scope"] == "read details offline_access"


def test_no_secret_is_stored(a: Assistant) -> None:
    code = a.agree(pid(a.browser))
    a.exchange(code)
    with db(a.browser.client).sessions() as s:
        token, kept = (
            s.scalars(select(ConnectorToken)).one(),
            s.scalars(select(ConnectorCode)).one(),
        )
    assert token.access_hash == oauth.digest(a.access) and token.refresh_hash != a.refresh
    assert kept.code_hash == oauth.digest(code) and len({token.access_hash, kept.code_hash}) == 2


# --- codes --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"code_verifier": "w" * 50}, "invalid_grant"),
        ({"code_verifier": None}, "invalid_request"),
        ({"redirect_uri": "https://assistant.example/other"}, "invalid_grant"),
        ({"redirect_uri": None}, "invalid_grant"),
        ({"resource": None}, "invalid_target"),
        ({"resource": "https://other.example/"}, "invalid_target"),
        ({"client_id": "https://nobody.example/client.json"}, "invalid_client"),
        ({"client_id": None}, "invalid_client"),
        ({"client_secret": "a guess"}, "invalid_client"),
        ({"code": "a guess"}, "invalid_grant"),
        ({"grant_type": "password"}, "unsupported_grant_type"),
    ],
)
def test_a_code_is_exchanged_only_as_it_was_asked_for(
    a: Assistant, over: dict[str, str | None], code: str
) -> None:
    found = a.agree(pid(a.browser))
    refused(a.exchange(found, **over), code)
    assert listed(a.browser) == []
    assert a.exchange(found).status_code == 200  # a wrong try doesn't use it up


def test_another_assistants_code_is_refused(a: Assistant, documents: Documents) -> None:
    address = "https://second.example/client.json"
    documents.add(address, "Second", BACK)
    second = Assistant(a.browser, address)
    second.ask()
    refused(second.exchange(a.agree(pid(a.browser))), "invalid_grant")


def test_a_code_lasts_a_minute(a: Assistant) -> None:
    code = a.agree(pid(a.browser))
    back_in_time(a.browser, ConnectorCode.created_at, timedelta(seconds=61))
    refused(a.exchange(code), "invalid_grant")
    back_in_time(a.browser, ConnectorCode.created_at, timedelta(minutes=10))
    a.ask()
    assert rows(a.browser, ConnectorCode) == 0  # and is cleared away


def test_a_code_used_twice_ends_the_connection_it_made(a: Assistant) -> None:
    code = a.agree(pid(a.browser))
    a.exchange(code)
    assert a.works()
    refused(a.exchange(code), "invalid_grant")
    assert not a.works() and listed(a.browser) == []


def test_an_earlier_consents_code_ends_nothing(a: Assistant) -> None:
    family = pid(a.browser)
    code = a.agree(family)
    a.exchange(code)
    a.connect(family, renew=listed(a.browser)[0]["id"])
    refused(a.exchange(code), "invalid_grant")
    assert a.works()


@pytest.mark.parametrize("end", ["member", "people", "sessions", "demoted"])
def test_what_changed_since_they_agreed_counts_when_the_code_is_exchanged(
    a: Assistant, end: str
) -> None:
    b = a.browser
    family = pid(b)
    share(b, OTHER, Role.MANAGE)
    code = a.agree(family, "details")
    if end == "member":
        b.enter(OTHER)
        me = next(m for m in b.client.get(f"/api/portfolios/{family}/members").json()
                  if m["email"] == MANAGER)  # fmt: skip
        url = f"/api/portfolios/{family}/members/{me['user_id']}"
        assert b.client.delete(url).status_code == 204
    elif end == "people":
        with pytest.MonkeyPatch.context() as m:
            m.setattr(oauth, "is_allowed", lambda *_: False)
            refused(a.exchange(code), "invalid_grant")
        return
    elif end == "sessions":
        assert b.client.post("/api/auth/logout-all").status_code == 204
    else:
        with db(b.client).sessions.begin() as s:
            user = s.scalars(select(User.id).where(User.email == MANAGER)).one()
            s.execute(update(Membership).where(Membership.user_id == user).values(role=Role.VIEW))
        assert a.exchange(code).status_code == 200 and a.works()
        return
    refused(a.exchange(code), "invalid_grant")


def test_two_exchanges_of_one_code_at_once_leave_no_connection(a: Assistant) -> None:
    """The second sees what the first did: a code used twice."""
    code = a.agree(pid(a.browser))
    statuses = at_once(a, lambda s: s.token(code_form(code)))
    assert sorted(statuses) == [200, 400]
    assert rows(a.browser, Connection) == rows(a.browser, ConnectorToken) == 0


def code_form(code: str) -> list[tuple[str, str]]:
    return [("grant_type", "authorization_code"), ("code", code), ("redirect_uri", BACK),
            ("client_id", ASSISTANT), ("code_verifier", VERIFIER),
            ("resource", RESOURCE)]  # fmt: skip


def refresh_form(token: str) -> list[tuple[str, str]]:
    return [("grant_type", "refresh_token"), ("refresh_token", token), ("client_id", ASSISTANT),
            ("resource", RESOURCE)]  # fmt: skip


def at_once(a: Assistant, ask: Any, answers: list[Any] | None = None) -> list[int]:
    """Two requests that start together, each in a database session of its own."""
    database, auth = db(a.browser.client), get_settings().auth
    start, statuses = threading.Barrier(2), []

    def run() -> None:
        with database.sessions() as session:
            start.wait()
            answer = ask(oauth.Server(session, auth))
            statuses.append(answer.status)
            if answers is not None:
                answers.append(answer.body)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return statuses


# --- refreshing ---------------------------------------------------------------------------------


def test_a_refresh_gives_a_new_pair_each_time(a: Assistant) -> None:
    a.connect(pid(a.browser))
    first_access, first = a.access, a.refresh
    assert a.renew().status_code == 200
    assert a.refresh != first and a.access != first_access and a.works()
    second = a.refresh
    assert a.renew().status_code == 200 and a.refresh != second and a.works()


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"resource": None}, "invalid_target"),
        ({"resource": "https://other.example/"}, "invalid_target"),
        ({"refresh_token": "a guess"}, "invalid_grant"),
        ({"client_id": None}, "invalid_client"),
    ],
)
def test_a_refresh_that_is_wrong_changes_nothing(
    a: Assistant, over: dict[str, str | None], code: str
) -> None:
    a.connect(pid(a.browser))
    refused(a.renew(**over), code)
    assert a.renew().status_code == 200


def test_an_access_token_never_refreshes_nor_the_other_way_round(a: Assistant) -> None:
    a.connect(pid(a.browser))
    refused(a.renew(a.access), "invalid_grant")
    assert not a.works(a.refresh)
    assert a.works()


def test_an_answer_lost_on_the_way_is_given_again_once(a: Assistant) -> None:
    a.connect(pid(a.browser))
    first = a.refresh
    a.renew()
    lost_access, lost = a.access, a.refresh
    assert a.renew(first).status_code == 200  # the assistant never got the answer
    assert a.works() and a.renew().status_code == 200
    # The lost pair turns up: someone else has it.
    refused(a.renew(lost), "invalid_grant")
    assert not a.works() and listed(a.browser) == [] and not a.works(lost_access)


def test_using_the_lost_pairs_access_token_ends_the_connection_too(a: Assistant) -> None:
    a.connect(pid(a.browser))
    first = a.refresh
    a.renew()
    lost = a.access
    a.renew(first)
    assert not a.works(lost) and not a.works() and listed(a.browser) == []


@pytest.mark.parametrize("used", ["access", "refresh", "late", "twice"])
def test_a_replaced_refresh_token_ends_the_connection(a: Assistant, used: str) -> None:
    a.connect(pid(a.browser))
    first = a.refresh
    a.renew()
    if used == "access":
        assert a.works()
    elif used == "refresh":
        a.renew()
    elif used == "late":
        back_in_time(a.browser, ConnectorToken.replaced_at, timedelta(seconds=61))
    else:
        assert a.renew(first).status_code == 200
    refused(a.renew(first), "invalid_grant")
    assert not a.works() and rows(a.browser, Connection) == 0


def test_an_access_token_in_use_outlives_a_refresh_for_its_hour(a: Assistant) -> None:
    """Calls on their way when the assistant refreshes still work."""
    a.connect(pid(a.browser))
    old = a.access
    a.renew()
    assert a.works(old) and a.works()
    back_in_time(a.browser, ConnectorToken.access_until, timedelta(hours=1, seconds=1))
    assert not a.works(old) and not a.works()
    assert a.renew().status_code == 200 and a.works()


def test_two_refreshes_at_once_leave_one_live_pair(a: Assistant) -> None:
    a.connect(pid(a.browser))
    answers: list[Any] = []
    assert at_once(a, lambda s: s.token(refresh_form(a.refresh)), answers) == [200, 200]
    with db(a.browser.client).sessions() as s:
        pairs = s.scalars(select(ConnectorToken).order_by(ConnectorToken.id)).all()
        live = [p for p in pairs if p.discarded_at is None and p.replaced_at is None]
        assert len(pairs) == 3 and len(live) == 1
    [good] = [x for x in answers if oauth.digest(x["refresh_token"]) == live[0].refresh_hash]
    [bad] = [x for x in answers if x is not good]
    assert a.works(good["access_token"])
    refused(a.renew(bad["refresh_token"]), "invalid_grant")
    assert not a.works(good["access_token"])


def test_agreeing_again_keeps_the_connection_and_replaces_its_tokens(a: Assistant) -> None:
    b = a.browser
    family = pid(b)
    a.connect(family, "details")
    [before] = listed(b)
    old_access, old_refresh = a.access, a.refresh
    code = a.agree(family, renew=before["id"])
    # Not before the code is exchanged.
    assert a.works(old_access) and listed(b)[0]["allowed"] == ["read", "details"]
    asked = b.client.get(f"/api/connector/requests/{a.key()}").json()
    assert [(c["id"], c["allowed"]) for c in asked["connections"]] == [
        (before["id"], ["read", "details"])
    ]
    a.exchange(code)
    [after] = listed(b)
    assert after["id"] == before["id"] and after["allowed"] == ["read"]
    # The old ones are only refused.
    assert not a.works(old_access)
    refused(a.form("token", dict(refresh_form(old_refresh))), "invalid_grant")
    assert a.works()


def test_a_second_connection_is_added_beside_the_first(a: Assistant) -> None:
    family = pid(a.browser)
    a.connect(family)
    phone = Assistant(a.browser)
    phone.connect(family, "details")
    assert len(listed(a.browser)) == 2 and a.works() and phone.works()
    body = {"portfolio_id": family, "allow": [], "renew": 999}
    resp = a.browser.client.post(f"/api/connector/requests/{a.key()}/agree", json=body)
    error(resp, 404, "connection_not_found")


def test_at_most_ten_connections(a: Assistant, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oauth, "MAX_CONNECTIONS", 2)
    monkeypatch.setattr("tik.api.routes.connector.MAX_CONNECTIONS", 2)
    b, family = a.browser, pid(a.browser)
    a.connect(family)
    codes = [a.agree(family), a.agree(family)]
    assert a.exchange(codes[0]).status_code == 200
    refused(a.exchange(codes[1]), "invalid_grant")  # agreed to before it was full
    key = a.key()
    assert b.client.get(f"/api/connector/requests/{key}").json()["full"] is True
    body: dict[str, Any] = {"portfolio_id": family, "allow": []}
    url = f"/api/connector/requests/{key}/agree"
    error(b.client.post(url, json=body), 409, "too_many_connections")
    body["renew"] = listed(b)[0]["id"]
    assert b.client.post(url, json=body).status_code == 200


# --- how a connection ends ----------------------------------------------------------------------


def test_disconnecting_works_at_the_next_request(a: Assistant) -> None:
    b = a.browser
    a.connect(pid(b))
    waiting = a.agree(pid(b), renew=listed(b)[0]["id"])
    url = f"/api/connector/connections/{listed(b)[0]['id']}"
    b.enter(OTHER)
    error(b.client.delete(url), 404, "connection_not_found")
    error(b.client.patch(url, json={"turn_off": "details"}), 404, "connection_not_found")
    assert listed(b) == [] and a.works()
    b.enter(MANAGER)
    assert b.client.delete(url).status_code == 204
    assert not a.works() and listed(b) == []
    refused(a.renew(), "invalid_grant")
    refused(a.exchange(waiting), "invalid_grant")


@pytest.mark.parametrize("which", ["access", "refresh"])
def test_the_assistant_can_revoke(a: Assistant, which: str, documents: Documents) -> None:
    a.connect(pid(a.browser))
    token = a.access if which == "access" else a.refresh
    second = Assistant(a.browser, "https://second.example/client.json")
    documents.add(second.client_id, "Second", BACK)
    second.ask()
    refused(second.form("revoke", {"token": token, "client_id": second.client_id}), "invalid_grant")
    assert a.works()
    for _ in range(2):  # a token tik doesn't know is revoked already
        resp = a.form("revoke", {"token": token, "client_id": a.client_id})
        assert resp.status_code == 200
    assert not a.works()
    assert (a.renew().status_code == 200) is (which == "access")
    refused(a.form("revoke", {"client_id": a.client_id}), "invalid_request")


def test_removing_a_member_ends_their_access_for_good(a: Assistant) -> None:
    b = a.browser
    family = pid(b)
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    a.connect(family, "details")
    theirs = b.client.get("/api/me").json()["id"]
    b.enter(MANAGER)
    assert b.client.delete(f"/api/portfolios/{family}/members/{theirs}").status_code == 204
    assert not a.works()
    refused(a.renew(), "invalid_grant")
    share(b, OTHER, Role.VIEW)  # back, they connect it again themselves
    assert not a.works()


def test_a_membership_taken_away_by_the_previous_release_still_ends_access(a: Assistant) -> None:
    a.connect(pid(a.browser))
    with db(a.browser.client).sessions.begin() as s:
        s.delete(s.scalars(select(Membership)).one())
    assert not a.works()
    refused(a.renew(), "invalid_grant")
    assert listed(a.browser) == []


def test_removing_someone_from_people_ends_their_access(a: Assistant) -> None:
    b = a.browser
    b.enter(ADMIN)
    assert b.client.post("/api/people", json={"email": "new@example.com"}).status_code < 300
    b.enter("new@example.com")
    a.connect(b.portfolio("New"))
    assert a.works()
    b.enter(ADMIN)
    person = b.people()["new@example.com"]["id"]
    assert b.client.delete(f"/api/people/{person}").status_code == 204
    assert not a.works() and rows(b, Connection) == 0


def test_signing_out_everywhere_and_unlinking_end_connections(a: Assistant) -> None:
    b = a.browser
    family = pid(b)
    a.connect(family)
    b.client.post("/api/auth/logout")  # this browser only
    assert a.works()
    b.enter(MANAGER)
    b.client.post("/api/auth/logout-all")
    assert not a.works()
    b.enter(MANAGER)
    a.connect(family)
    with db(b.client).sessions.begin() as s:
        access.unlink(s, s.scalars(select(User).where(User.email == MANAGER)).one())
    assert not a.works() and rows(b, Connection) == 0


@pytest.mark.parametrize(
    ("column", "age"),
    [(Connection.agreed_at, 366), (Connection.last_used_at, 91)],
)
def test_a_connection_ends_after_a_year_or_90_days_unused(
    a: Assistant, column: Any, age: int
) -> None:
    b = a.browser
    family = pid(b)
    a.connect(family, "details")
    assert a.works()
    back_in_time(b, column, timedelta(days=age - 2))
    assert a.works() and len(listed(b)) == 1
    back_in_time(b, column, timedelta(days=age))
    assert not a.works() and listed(b) == []
    refused(a.renew(), "invalid_grant")
    assert b.client.get(f"/api/portfolios/{family}/members").json()[0][
        "assistant_details_since"
    ] is None  # fmt: skip
    a.connect(family)
    assert rows(b, Connection) == 1  # the ended one is cleared away


# --- turning a permission off, and who sees it --------------------------------------------------


def test_turning_details_off_works_at_once_and_after_a_refresh(a: Assistant) -> None:
    b = a.browser
    a.connect(pid(b), "details")
    assert a.call("details_tool").json()["result"]["isError"] is False
    [found] = listed(b)
    waiting = a.agree(pid(b), "details", renew=found["id"])
    url = f"/api/connector/connections/{found['id']}"
    error(b.client.patch(url, json={"turn_off": "read"}), 422, "always_on")
    assert b.client.patch(url, json={"turn_off": "details"}).status_code == 204
    assert a.call("details_tool").status_code == 403
    assert listed(b)[0]["allowed"] == ["read"]
    # Asking for it again at a refresh adds nothing, and the answer names what is left.
    assert a.renew(scope="read details").json()["scope"] == "read offline_access"
    assert a.call("details_tool").status_code == 403
    # Nor does the consent that waited.
    refused(a.exchange(waiting), "invalid_grant")
    assert a.works()


def test_managers_see_who_allowed_details_and_viewers_see_nothing(a: Assistant) -> None:
    b = a.browser
    family = pid(b)
    share(b, OTHER, Role.VIEW)
    url = f"/api/portfolios/{family}/members"

    def seen() -> dict[str, bool]:
        return {
            m["email"]: m["assistant_details_since"] is not None for m in b.client.get(url).json()
        }

    b.enter(OTHER)
    a.connect(family)
    b.enter(MANAGER)
    assert seen() == {MANAGER: False, OTHER: False}  # nothing for one without full details
    b.enter(OTHER)
    a.connect(family, "details", renew=listed(b)[0]["id"])
    assert seen() == {MANAGER: False, OTHER: False}  # a viewer, about themself too
    b.enter(MANAGER)
    assert seen() == {MANAGER: False, OTHER: True}
    assert (
        "Helper" not in b.client.get(url).text and "assistant.example" not in b.client.get(url).text
    )
    second = b.portfolio("Second")
    other = b.client.get(f"/api/portfolios/{second}/members").json()
    assert [m["assistant_details_since"] for m in other] == [None]


def test_since_when_is_kept_while_it_stays_allowed(a: Assistant) -> None:
    b = a.browser
    family = pid(b)

    def since() -> datetime | None:
        with db(b.client).sessions() as s:
            return connections.details_allowed(s, family).get(
                s.scalars(select(User.id).where(User.email == MANAGER)).one()
            )

    a.connect(family, "details")
    back_in_time(b, Connection.details_since, timedelta(days=3))
    first = since()
    assert first is not None and first < datetime.now(UTC) - timedelta(days=2)
    Assistant(b).connect(family, "details")  # the earlier of two
    assert since() == first
    mine = max(listed(b), key=lambda c: -c["id"])["id"]
    a.connect(family, "details", renew=mine)
    assert since() == first
    a.connect(family, renew=mine)
    later = since()
    assert later is not None and later > first


# --- the endpoint -------------------------------------------------------------------------------


RAN: list[str] = []


def _tool(name: str, needs: Permission) -> ConnectorTool:
    def run(word: str = "") -> dict[str, Any]:
        RAN.append(name)
        who = calling.caller()
        if word == "refuse":
            raise ToolError("Say which account.")
        if word == "break":
            raise RuntimeError("secret words")
        with calling.sessions()() as s:
            names = list(s.scalars(select(Portfolio.name).where(Portfolio.id == who.portfolio_id)))
        return {"portfolio": names[0], "word": word}

    return ConnectorTool(name, name.title(), f"Does {name}.", needs, run)


@pytest.fixture(autouse=True)
def _tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tools of each kind, in place of those tik has (before the app, which reads them once)."""
    RAN.clear()
    kinds = [_tool(f"{p}_tool", p) for p in Permission]
    monkeypatch.setattr(tools, "TOOLS", kinds)


@pytest.mark.parametrize("version", [LEGACY, MODERN])
def test_tools_are_listed_and_called_in_both_versions(a: Assistant, version: str) -> None:
    a.connect(pid(a.browser))
    found = a.rpc("tools/list", version=version)
    assert found.headers["content-type"] == "application/json"
    assert "mcp-session-id" not in found.headers
    by_name = {t["name"]: t for t in found.json()["result"]["tools"]}
    assert set(by_name) == {"read_tool", "details_tool", "prepare_tool", "settings_tool"}
    assert by_name["details_tool"]["annotations"]["readOnlyHint"] is True
    assert by_name["prepare_tool"]["annotations"]["readOnlyHint"] is False
    assert by_name["prepare_tool"]["annotations"]["destructiveHint"] is False
    assert all(t["title"] for t in by_name.values())
    result = a.call("read_tool", version, word="hi").json()["result"]
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == {"portfolio": "Family", "word": "hi"}


def test_the_handshake_of_the_version_before_works_without_a_session(a: Assistant) -> None:
    a.connect(pid(a.browser))
    hello = a.rpc("initialize", {
        "protocolVersion": LEGACY, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"},
    })  # fmt: skip
    assert hello.json()["result"]["serverInfo"]["name"] == "tik"
    assert "approves" in hello.json()["result"]["instructions"]
    assert a.post({"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202


def test_without_a_token_the_assistant_is_told_where_to_sign_in(a: Assistant) -> None:
    where = f"{SITE}/.well-known/oauth-protected-resource/api/connector/mcp"
    resp = a.post({}, access="")
    assert resp.status_code == 401
    with a._alone() as client:
        resp = client.post("/api/connector/mcp", json={})
    assert resp.status_code == 401
    assert challenge(resp) == {"resource_metadata": where, "scope": "read"}
    resp = a.rpc("tools/list", access="a guess")
    assert resp.status_code == 401
    said = challenge(resp)
    assert said["error"] == "invalid_token" and said["resource_metadata"] == where


def test_the_session_cookie_opens_nothing_here(a: Assistant) -> None:
    resp = a.browser.client.post("/api/connector/mcp", json={})
    assert resp.status_code == 401
    assert a.browser.client.get("/api/connector/mcp").status_code == 401
    a.connect(pid(a.browser))
    with a._alone() as client:
        resp = client.get("/api/connector/mcp", headers={"Authorization": f"Bearer {a.access}"})
    assert resp.status_code == 405


def test_another_websites_origin_is_refused(a: Assistant) -> None:
    a.connect(pid(a.browser))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert a.post(body, Origin="https://evil.example").status_code == 403
    assert a.post(body, Origin="null").status_code == 403
    assert a.post(body, Origin=SITE).status_code == 200


def test_a_tool_the_person_didnt_allow_sends_them_to_the_consent_page(a: Assistant) -> None:
    a.connect(pid(a.browser))
    for version in (LEGACY, MODERN):
        resp = a.call("details_tool", version)
        assert resp.status_code == 403
        said = challenge(resp)
        assert (said["error"], said["scope"]) == ("insufficient_scope", "read details")
        assert said["resource_metadata"].startswith(SITE)
    assert RAN == []


def test_what_a_role_can_never_allow_is_an_ordinary_error(a: Assistant) -> None:
    b = a.browser
    family = pid(b)
    share(b, OTHER, Role.VIEW)
    a.connect(family, "details")
    assert a.call("prepare_tool").status_code == 403  # a manager could allow it
    b.enter(OTHER)
    a.connect(family, "details")
    for version in (LEGACY, MODERN):
        resp = a.call("prepare_tool", version)
        assert resp.status_code == 200 and resp.json()["result"]["isError"] is True
        assert "manages the portfolio" in resp.json()["result"]["content"][0]["text"]
    assert RAN == []


def test_a_role_taken_away_counts_at_the_next_request(a: Assistant) -> None:
    b = a.browser
    a.connect(pid(b))
    with db(b.client).sessions.begin() as s:
        s.execute(update(Connection).values(allowed="read prepare later_one"))
    assert a.call("prepare_tool").json()["result"]["isError"] is False
    with db(b.client).sessions.begin() as s:
        s.execute(update(Membership).values(role=Role.VIEW))
    assert a.call("prepare_tool").json()["result"]["isError"] is True
    assert RAN == ["prepare_tool"]


def test_a_tool_checks_again_what_the_request_said_another_way(a: Assistant) -> None:
    """A body the SDK reads otherwise than the endpoint's own check gains nothing."""
    who = oauth.Caller(1, 1, 1, Role.MANAGE, frozenset({Permission.READ}), "x", demo=False)
    token = calling.current.set(calling.Calling(who, db(a.browser.client), get_settings()))
    try:
        with pytest.raises(ToolError, match="hasn't allowed"):
            tools.checked(_tool("other", Permission.DETAILS))()
    finally:
        calling.current.reset(token)
    assert RAN == []


def test_a_connection_sees_its_own_portfolio_only(a: Assistant) -> None:
    b = a.browser
    family, second = pid(b), b.portfolio("Second")
    other = Assistant(b)
    a.connect(family)
    other.connect(second)
    for assistant, name in ((a, "Family"), (other, "Second")):
        text = assistant.call("read_tool").json()["result"]["content"][0]["text"]
        assert json.loads(text)["portfolio"] == name


def test_the_log_has_names_and_results_only(a: Assistant, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    a.connect(pid(a.browser))
    a.call("read_tool", word="private")
    a.call("read_tool", word="refuse")
    broken = a.call("read_tool", word="break").json()["result"]
    assert broken["isError"] is True and "secret" not in json.dumps(broken)
    a.call("read_tool", word=["not a word"])
    number = listed(a.browser)[0]["id"]
    said = [r.getMessage() for r in caplog.records if r.name == "tik.connector.tools"]
    assert said == [f"connector: read_tool, connection {number}: {x}"
                    for x in ("ok", "refused", "error")]  # fmt: skip
    everything = "\n".join(
        r.getMessage() + (r.exc_text or "") for r in caplog.records
        if r.name.split(".")[0] not in ("httpx2", "httpx", "httpcore")
    )  # fmt: skip
    for secret in (a.access, a.refresh, "private", "secret words", "not a word"):
        assert secret not in everything
    with db(a.browser.client).sessions() as s:
        [kept] = s.scalars(select(ErrorLog))
        assert kept.route == "connector:read_tool" and kept.portfolio_id is not None


def test_the_limits(a: Assistant, monkeypatch: pytest.MonkeyPatch) -> None:
    a.connect(pid(a.browser))
    assert a.post("x" * 1024 * 1024).status_code == 413
    monkeypatch.setattr(server, "CALLS_A_MINUTE", 3)
    with db(a.browser.client).sessions.begin() as s:
        s.execute(update(Connection).values(minute=0, calls=50))
    statuses = [a.rpc("tools/list").status_code for _ in range(5)]
    # (A minute may end between two of them.)
    assert statuses[:3] == [200] * 3 and 429 in [*statuses[3:], a.rpc("tools/list").status_code]


def test_an_odd_body_is_left_to_the_sdk(a: Assistant) -> None:
    a.connect(pid(a.browser))
    bodies: list[Any] = [[], "x", {"method": "tools/call"}, {"method": "tools/call", "params": []}]
    for body in bodies:
        assert a.post(body).status_code == 400


def test_a_form_that_isnt_one_is_refused(a: Assistant) -> None:
    with a._alone() as client:
        assert client.post("/api/connector/token", json={"grant_type": "x"}).status_code == 400
        big = client.post("/api/connector/token", data={"x": "y" * 20_000})
        assert big.status_code == 413
    form = dict(refresh_form("x"))
    refused(a.form("token", urlencode(form) + "&refresh_token=y"), "invalid_request")


# --- no token approves --------------------------------------------------------------------------


@pytest.mark.parametrize("email", [MANAGER, ADMIN])
def test_a_connector_token_opens_no_route_of_the_app(b: Browser, email: str) -> None:
    """With the app's own header, so that it isn't the cross-site check that refuses."""
    b.enter(email)
    a = Assistant(b)
    a.connect(b.portfolio(), "details")
    public = {"/api/health", "/api/auth/logout", "/api/auth/provider", "/api/hosting-note"}
    checked = 0
    with a._alone() as client:
        headers = {"X-Tik-Csrf": "1", "Authorization": f"Bearer {a.access}"}
        for path, operations in client.app.openapi()["paths"].items():  # type: ignore[attr-defined]
            if path in public:
                continue
            for method in operations:
                resp = client.request(method, path.format_map(_Any()), json={}, headers=headers)
                assert resp.status_code == 401, f"{method} {path}: {resp.status_code}"
                assert resp.json()["code"] == "signed_out"
                checked += 1
        to = client.get("/api/connector/authorize?x=1", headers=headers, follow_redirects=False)
        assert to.headers["location"].startswith("/api/auth/login")
    assert checked > 80
    assert a.works()


def test_only_the_assistants_addresses_skip_the_cross_site_check(a: Assistant) -> None:
    with a._alone() as client:
        for path in ("token", "revoke", "mcp"):
            resp = client.post(f"/api/connector/{path}", content="")
            assert resp.status_code in (400, 401) and "csrf" not in resp.text
        # One that `send_file` gives: any secret after it, and nothing else.
        error(client.post("/api/connector/files/x"), 404, "address_not_open")
        for path in (
            "files",
            "files/",
            "files/x/y",
            "token/",
            "mcp/",
            "connections/1",
            "requests/k/agree",
            "other",
        ):
            error(client.post(f"/api/connector/{path}"), 403, "csrf")


def test_permissions_are_written_in_one_order() -> None:
    assert write({Permission.DETAILS, Permission.READ}) == "read details"
    assert parse("details later_one read") == {Permission.READ, Permission.DETAILS}


def test_a_document_that_changed_while_the_person_read_the_page(
    a: Assistant, documents: Documents
) -> None:
    url = f"/api/connector/requests/{a.key()}"
    back_in_time(a.browser, ConnectorClient.fresh_until, timedelta(hours=2))
    documents.add(ASSISTANT, "Helper", "https://assistant.example/new")
    a.back = "https://assistant.example/new"
    a.ask()
    body = {"portfolio_id": pid(a.browser), "allow": []}
    error(a.browser.client.post(f"{url}/agree", json=body), 409, "connect_request_changed")
    assert rows(a.browser, ConnectorCode) == 0


def test_a_request_with_too_many_parts_is_refused(a: Assistant) -> None:
    more = "&".join(f"p{i}=" for i in range(60))
    resp = a.browser.client.get(
        f"/api/connector/authorize?{urlencode(a.request())}&{more}", follow_redirects=False
    )
    assert resp.headers["location"] == "/?error=bad_request#/connect"


def test_a_lookup_of_an_unknown_document_by_the_token_address_reads_nothing(
    a: Assistant, documents: Documents
) -> None:
    """Only a signed-in person's request makes tik read an address."""
    refused(a.renew("x", client_id="https://nobody.example/client.json"), "invalid_client")
    assert documents.reads == []


@pytest.mark.parametrize("path", ["token", "revoke"])
def test_odd_forms_are_refused_and_not_logged_as_errors(a: Assistant, path: str) -> None:
    many = "&".join(f"p{i}=" for i in range(60))
    assert a.form(path, many).status_code == 400
    odd = {"client_id": "\0", "grant_type": "refresh_token", "refresh_token": "\0",
           "token": "\0", "resource": RESOURCE}  # fmt: skip
    refused(a.form(path, dict(odd)), "invalid_client")
    a.ask()
    known = a.form(path, {**odd, "client_id": ASSISTANT})
    assert known.status_code == (400 if path == "token" else 200)
    assert a.ask(client_id="\0") == "/?error=unknown_assistant#/connect"
    assert rows(a.browser, ErrorLog) == 0


def test_a_person_has_so_many_requests_waiting(
    a: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oauth, "MAX_WAITING", 2)
    keys = [a.key() for _ in range(3)]
    found = [a.browser.client.get(f"/api/connector/requests/{k}").status_code for k in keys]
    assert found == [404, 200, 200]


def test_documents_nothing_goes_by_are_cleared(a: Assistant, documents: Documents) -> None:
    for name in ("second", "third"):
        documents.add(f"https://{name}.example/client.json", name, BACK)
        Assistant(a.browser, f"https://{name}.example/client.json").ask()
    a.connect(pid(a.browser))
    back_in_time(a.browser, ConnectorRequest.created_at, timedelta(minutes=11))
    back_in_time(a.browser, ConnectorClient.fresh_until, timedelta(days=2))
    Assistant(a.browser, "https://third.example/client.json").ask()
    with db(a.browser.client).sessions() as s:
        left = set(s.scalars(select(ConnectorClient.name)))
    assert left == {"Helper", "third"} and a.works()


def test_a_second_client_id_doesnt_send_the_person_to_the_first_ones_site(
    a: Assistant, documents: Documents
) -> None:
    a.connect(pid(a.browser))
    evil = "https://evil.example/client.json"
    documents.add(evil, "Evil", "https://evil.example/phish")
    wrong = a.request(
        client_id=evil, redirect_uri="https://evil.example/phish", response_type="token"
    )
    url = f"/api/connector/authorize?{urlencode(wrong)}&{urlencode({'client_id': ASSISTANT})}"
    resp = a.browser.client.get(url, follow_redirects=False)
    assert resp.headers["location"] == "/?error=bad_request#/connect"


@pytest.mark.parametrize("meanwhile", ["cleared", "stored"])
def test_a_document_stored_or_cleared_by_someone_else_at_the_same_moment(
    a: Assistant, monkeypatch: pytest.MonkeyPatch, meanwhile: str
) -> None:
    if meanwhile == "cleared":
        a.ask()
        with db(a.browser.client).sessions.begin() as s:
            s.execute(delete(ConnectorRequest))
        back_in_time(a.browser, ConnectorClient.fresh_until, timedelta(days=2))
    real, done = Session.commit, []

    def commit(session: Session) -> None:
        found = [o for o in (*session.new, *session.dirty) if isinstance(o, ConnectorClient)]
        if found and not done:
            done.append(True)
            with session.no_autoflush, db(a.browser.client).sessions() as other:
                if meanwhile == "cleared":
                    other.execute(delete(ConnectorClient))
                else:
                    other.add(
                        ConnectorClient(address=ASSISTANT, name="x", redirect_uris=[BACK],
                                        fresh_until=datetime.now(UTC))
                    )  # fmt: skip
                real(other)
        real(session)

    monkeypatch.setattr(Session, "commit", commit)
    assert a.ask().startswith("/#/connect/") and done
