"""Sign-in with a provider that isn't Google (`TIK_AUTH=oidc`): its discovery document, its keys
and tokens, who a user is when two providers give the same subject, and the settings. The provider
is the stand-in of `test_auth`, under a path and with a final slash, as some have. Invented values
only."""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from email.message import Message
from io import BytesIO
from typing import Any
from urllib.parse import parse_qs, urlparse
from urllib.response import addinfourl

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from tik.api import oidc
from tik.api.main import create_app
from tik.cli import main
from tik.config import GOOGLE_ISSUER, AuthConfig, ConfigError, get_auth_config, provider_url_ok
from tik.db.enums import Role
from tik.db.models import Membership, Portfolio, PushDevice, User

from .test_auth import (
    CLIENT_ID,
    CSRF,
    EMAIL,
    GOOGLE,
    OTHER_KEY,
    SECRET,
    SIGNING_KEY,
    SUB,
    FakeProvider,
    begin,
    cookie_of,
    db,
    error,
    failed_with,
    finish,
    hosted,  # noqa: F401
    jwk,
    put_cookie,
    sign_in,
    users,
)

ISSUER = "https://id.example/realms/home/"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    f = FakeProvider(ISSUER)
    f.install(monkeypatch)
    return f


@pytest.fixture
def client(
    hosted: None,  # noqa: F811
    fake: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    monkeypatch.setenv("TIK_AUTH", "oidc")
    monkeypatch.setenv("TIK_OIDC_ISSUER", ISSUER)
    with TestClient(create_app(), headers=CSRF) as c:
        yield c


# --- signing in --------------------------------------------------------------------------------


def test_the_flow_uses_the_discovered_addresses(client: TestClient, fake: FakeProvider) -> None:
    resp = client.get("/api/auth/login", follow_redirects=False)
    target = urlparse(resp.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == fake.auth_url
    assert parse_qs(target.query)["prompt"] == ["select_account"]
    assert sign_in(client, fake).headers["location"] == "/"
    assert fake.discoveries == 1 and fake.key_fetches == 1  # both kept between requests
    [user] = users(client)
    assert (user.oidc_issuer, user.oidc_sub, user.google_sub) == (ISSUER, SUB, None)
    assert client.get("/api/auth/me").json()["email"] == EMAIL
    assert sign_in(client, fake).headers["location"] == "/"
    assert len(users(client)) == 1


@pytest.mark.parametrize(
    ("claims", "code"),
    [
        ({"iss": "https://evil.example"}, "sign_in_failed"),
        ({"iss": GOOGLE_ISSUER}, "sign_in_failed"),
        ({"iss": "accounts.google.com"}, "sign_in_failed"),
        ({"iss": ISSUER.rstrip("/")}, "sign_in_failed"),  # exactly the document's
        ({"aud": "another-client"}, "sign_in_failed"),
        ({"aud": [CLIENT_ID, "another-client"]}, "sign_in_failed"),
        ({"azp": "another-client"}, "sign_in_failed"),
        ({"exp": int(time.time()) - 600}, "sign_in_failed"),
        ({"nonce": "not-it"}, "sign_in_failed"),
        ({"nonce": "é"}, "sign_in_failed"),
        ({"iss": [ISSUER]}, "sign_in_failed"),
        ({"sub": ""}, "sign_in_failed"),
        ({"sub": "s" * 256}, "sign_in_failed"),
        ({"email_verified": False}, "email_not_verified"),
        ({"email_verified": None}, "email_not_verified"),
        ({"email": None}, "email_not_verified"),
    ],
)
def test_a_token_that_fails_a_check_signs_nobody_in(
    client: TestClient, fake: FakeProvider, claims: dict[str, Any], code: str
) -> None:
    fake.claims = claims
    failed_with(sign_in(client, fake), code)
    assert users(client) == []


def test_a_token_for_several_audiences_names_this_client(
    client: TestClient, fake: FakeProvider
) -> None:
    fake.claims = {"aud": [CLIENT_ID, "account"], "azp": CLIENT_ID}
    assert sign_in(client, fake).headers["location"] == "/"


@pytest.mark.parametrize(
    "change",
    [
        {"issuer": "https://evil.example"},
        {"issuer": None},
        {"authorization_endpoint": None},
        {"authorization_endpoint": "http://login.example/authorize"},
        {"token_endpoint": "file:///etc/passwd"},
        {"jwks_uri": "//keys.example"},
    ],
)
def test_a_discovery_document_that_is_wrong_starts_no_sign_in(
    client: TestClient, fake: FakeProvider, change: dict[str, Any]
) -> None:
    fake.document |= change
    failed_with(client.get("/api/auth/login", follow_redirects=False), "sign_in_failed")


def test_a_provider_that_is_down_is_a_failed_sign_in_and_is_asked_again(
    client: TestClient, fake: FakeProvider
) -> None:
    fake.down = True
    failed_with(client.get("/api/auth/login", follow_redirects=False), "sign_in_failed")
    fake.down = False
    assert sign_in(client, fake).headers["location"] == "/"


def test_the_issuer_may_be_set_without_its_final_slash(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored issuer is the provider's own spelling, so either setting finds the same user."""
    sign_in(client, fake)
    monkeypatch.setenv("TIK_OIDC_ISSUER", ISSUER.rstrip("/"))
    with TestClient(create_app(), headers=CSRF) as c:
        assert sign_in(c, fake).headers["location"] == "/"
        [user] = users(c)
    assert user.oidc_issuer == ISSUER


def test_what_the_provider_does_not_take_is_not_sent(
    client: TestClient, fake: FakeProvider
) -> None:
    fake.document |= {
        "authorization_endpoint": fake.auth_url + "?tenant=home",
        "prompt_values_supported": ["none", "login"],
    }
    resp = client.get("/api/auth/login", follow_redirects=False)
    query = parse_qs(urlparse(resp.headers["location"]).query)
    assert query["tenant"] == ["home"] and query["client_id"] == [CLIENT_ID]
    assert "prompt" not in query


def test_the_secret_goes_where_the_provider_takes_it(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(client, fake)
    assert fake.posted[-1]["client_secret"] == SECRET and fake.authorization is None
    # A document that names no method means the header, each part encoded.
    del fake.document["token_endpoint_auth_methods_supported"]
    oidc.reset_cache()
    monkeypatch.setenv("TIK_OAUTH_CLIENT_SECRET", "a:b/c")
    with TestClient(create_app(), headers=CSRF) as c:
        sign_in(c, fake)
    assert "client_secret" not in fake.posted[-1] and "client_id" not in fake.posted[-1]
    assert fake.authorization is not None
    sent = base64.b64decode(fake.authorization.removeprefix("Basic ")).decode()
    assert sent == f"{CLIENT_ID}:a%3Ab%2Fc"


# --- keys --------------------------------------------------------------------------------------


def test_an_elliptic_curve_key_works(client: TestClient, fake: FakeProvider) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    public = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    fake.keys = [{**public, "kid": "e1"}]  # `alg` and `use` are optional
    fake.key, fake.kid, fake.algorithm = key, "e1", "ES256"
    assert sign_in(client, fake).headers["location"] == "/"


def test_a_token_needs_a_key_id_only_among_several_keys(
    client: TestClient, fake: FakeProvider
) -> None:
    fake.kid = ""
    fake.keys = [jwk(SIGNING_KEY, "k1"), {**jwk(OTHER_KEY, "enc"), "use": "enc"}]
    assert sign_in(client, fake).headers["location"] == "/"
    fake.keys = [jwk(SIGNING_KEY, "k1"), jwk(OTHER_KEY, "k2")]
    oidc.reset_cache()
    failed_with(sign_in(client, fake), "sign_in_failed")


def test_a_token_signed_with_the_client_secret_is_refused(
    client: TestClient, fake: FakeProvider
) -> None:
    """HMAC, even when the provider's own key list has such a key."""
    secret = b"s" * 32
    encoded = base64.urlsafe_b64encode(secret).rstrip(b"=").decode()
    fake.keys = [{"kty": "oct", "k": encoded, "kid": "h1", "alg": "HS256"}]
    fake.key, fake.kid, fake.algorithm = secret, "h1", "HS256"
    failed_with(sign_in(client, fake), "sign_in_failed")


@pytest.mark.parametrize(
    "keys",
    [
        [{"kty": "RSA", "kid": "k1"}],
        [{"kid": "k1"}],
        [{**jwk(SIGNING_KEY, "k1"), "alg": ["RS256"]}],
        ["k1"],
        None,
    ],
)
def test_keys_that_cannot_be_read_are_a_failed_sign_in(
    client: TestClient, fake: FakeProvider, keys: Any
) -> None:
    fake.keys = keys
    failed_with(sign_in(client, fake), "sign_in_failed")


# --- whose account -----------------------------------------------------------------------------


def add(client: TestClient, **values: Any) -> None:
    with db(client).sessions() as s:
        s.add(User(**{"email": EMAIL, "name": "theirs", **values}))
        s.commit()


def test_the_same_subject_at_another_provider_is_someone_else(
    client: TestClient, fake: FakeProvider
) -> None:
    add(client, email="dan@example.com", oidc_issuer=GOOGLE_ISSUER, oidc_sub=SUB, google_sub=SUB)
    sign_in(client, fake)
    assert client.get("/api/auth/me").json()["email"] == EMAIL
    assert [(u.email, u.oidc_issuer) for u in users(client)] == [
        ("dan@example.com", GOOGLE_ISSUER),
        (EMAIL, ISSUER),
    ]


@pytest.mark.parametrize(
    "account",
    [
        {"google_sub": SUB},  # added by the previous release
        {"oidc_issuer": GOOGLE_ISSUER, "oidc_sub": SUB, "google_sub": SUB},
        {"oidc_issuer": ISSUER, "oidc_sub": "sub-other"},
    ],
)
def test_an_email_linked_to_another_account_is_refused(
    client: TestClient, fake: FakeProvider, account: dict[str, str]
) -> None:
    """Also the same address at another provider: changing the provider moves nobody's account."""
    add(client, **account)
    failed_with(sign_in(client, fake), "account_mismatch")
    [user] = users(client)
    assert {k: getattr(user, k) for k in account} == account


def test_an_unlinked_person_moves_to_the_new_provider(
    client: TestClient, fake: FakeProvider
) -> None:
    """The operator changed the provider: refused until `tik members unlink`, then the same row with
    its memberships. The cookies from before it are refused, also once they have signed in again,
    and their devices are told nothing more."""
    with db(client).sessions() as s:
        user = User(
            email=EMAIL, name="theirs", oidc_issuer=GOOGLE_ISSUER, oidc_sub="g", google_sub="g"
        )
        portfolio = Portfolio(name="Family")
        s.add_all([user, portfolio])
        s.flush()
        s.add(Membership(user_id=user.id, portfolio_id=portfolio.id, role=Role.MANAGE))
        s.add(
            PushDevice(
                user_id=user.id,
                address="https://fcm.googleapis.com/fcm/send/invented",
                p256dh="p",
                auth="a",
                created_at=datetime.now(UTC),
            )
        )
        s.commit()
        uid = user.id
    old = cookie_of({"u": uid, "v": 0})
    put_cookie(client, old)
    assert client.get("/api/me").status_code == 200
    failed_with(sign_in(client, fake), "account_mismatch")

    assert main(["members", "unlink", EMAIL, "--yes"]) == 0
    put_cookie(client, old)
    error(client.get("/api/me"), 401, "signed_out")
    client.cookies.clear()
    assert sign_in(client, fake).headers["location"] == "/"
    assert [p["name"] for p in client.get("/api/portfolios").json()] == ["Family"]
    [user] = users(client)
    assert (user.id, user.oidc_issuer, user.oidc_sub, user.google_sub) == (uid, ISSUER, SUB, None)
    put_cookie(client, old)
    error(client.get("/api/me"), 401, "signed_out")
    with db(client).sessions() as s:
        assert s.scalars(select(PushDevice)).all() == []


def test_an_added_email_is_claimed(client: TestClient, fake: FakeProvider) -> None:
    add(client)
    sign_in(client, fake)
    [user] = users(client)
    assert (user.name, user.oidc_issuer, user.oidc_sub) == ("theirs", ISSUER, SUB)
    assert user.google_sub is None and user.has_signed_in


@pytest.mark.postgres
def test_an_identity_is_whole_and_unique(client: TestClient) -> None:
    add(client, oidc_issuer=ISSUER, oidc_sub="s1")
    with pytest.raises(IntegrityError):
        add(client, email="b@example.com", oidc_issuer=ISSUER, oidc_sub="s1")
    with pytest.raises(IntegrityError):
        add(client, email="b@example.com", oidc_sub="s2")
    with pytest.raises(IntegrityError):
        add(client, email="b@example.com", oidc_issuer=ISSUER)
    with db(client).sessions() as s:
        local = s.scalars(select(User).where(User.is_local.is_(True))).one()
        local.oidc_issuer, local.oidc_sub = ISSUER, "s3"
        with pytest.raises(IntegrityError):
            s.flush()


# --- Google's accounts, with the previous release's rows ---------------------------------------


@pytest.fixture
def google(hosted: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:  # noqa: F811
    with TestClient(create_app(), headers=CSRF) as c:
        yield c


def test_a_row_the_previous_release_added_gets_the_new_columns(
    google: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProvider()
    fake.install(monkeypatch)
    add(google, email="old@example.com", google_sub=SUB)
    sign_in(google, fake)  # found by the subject: the email has changed since
    [user] = users(google)
    assert (user.oidc_issuer, user.oidc_sub, user.email) == (GOOGLE_ISSUER, SUB, EMAIL)


def test_a_google_subject_on_another_providers_row_is_refused(
    google: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the previous release, after a rollback, can leave one (it can't see the other account
    on the row)."""
    fake = FakeProvider()
    fake.install(monkeypatch)
    add(google, email="old@example.com", google_sub=SUB, oidc_issuer=ISSUER, oidc_sub="s1")
    failed_with(sign_in(google, fake), "account_mismatch")


# --- the provider's name -----------------------------------------------------------------------


def test_the_name_is_public(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    assert client.get("/api/auth/provider").json() == {"name": None}
    monkeypatch.setenv("TIK_OIDC_NAME", "  Home\n id ")
    with TestClient(create_app()) as c:
        assert c.get("/api/auth/provider").json() == {"name": "Home id"}


def test_google_is_named_and_a_local_install_names_none(google: TestClient) -> None:
    assert google.get("/api/auth/provider").json() == {"name": "Google"}


def test_a_local_install_names_no_provider() -> None:
    with TestClient(create_app()) as c:
        assert c.get("/api/auth/provider").json() == {"name": None}


# --- settings ----------------------------------------------------------------------------------

OIDC = {**GOOGLE, "TIK_AUTH": "oidc", "TIK_OIDC_ISSUER": ISSUER}


def test_google_is_oidc_with_googles_issuer() -> None:
    config = get_auth_config(GOOGLE)
    assert (config.issuer, config.provider_name) == (GOOGLE_ISSUER, "Google")
    for issuer in (GOOGLE_ISSUER, GOOGLE_ISSUER + "/"):
        assert get_auth_config({**GOOGLE, "TIK_OIDC_ISSUER": issuer}) == config
        assert get_auth_config({**OIDC, "TIK_OIDC_ISSUER": issuer}).provider_name == "Google"
    with pytest.raises(ConfigError, match="TIK_AUTH=oidc"):
        get_auth_config({**GOOGLE, "TIK_OIDC_ISSUER": ISSUER})


def test_another_provider_needs_its_issuer() -> None:
    config = get_auth_config({**OIDC, "TIK_MODE": "server"})
    assert config.sign_in and (config.issuer, config.provider_name) == (ISSUER, None)
    with pytest.raises(ConfigError, match="TIK_AUTH=oidc needs TIK_OIDC_ISSUER"):
        get_auth_config({**OIDC, "TIK_OIDC_ISSUER": " "})
    assert get_auth_config({"TIK_AUTH": "oidc"}, strict=False).sign_in  # a command, not the app


@pytest.mark.parametrize(
    "issuer",
    ["id.example", "https://", "https://[bad", "http://id.example", "ftp://id.example",
     "https://id.example/?a=b", "https://id.example/#a", "https://id.example/" + "x" * 255],
)  # fmt: skip
def test_an_issuer_that_is_no_https_address_is_refused(issuer: str) -> None:
    with pytest.raises(ConfigError, match="TIK_OIDC_ISSUER must be"):
        get_auth_config({**OIDC, "TIK_OIDC_ISSUER": issuer})


def test_http_is_for_a_provider_on_this_computer() -> None:
    env = {**OIDC, "TIK_OIDC_ISSUER": "http://localhost:8080/realms/home"}
    assert get_auth_config(env).issuer == "http://localhost:8080/realms/home"
    with pytest.raises(ConfigError, match="https on a server"):
        get_auth_config({**env, "TIK_MODE": "server"})


def test_an_http_provider_is_on_this_computer_whole() -> None:
    local = "http://localhost:8080"
    assert provider_url_ok("http://127.0.0.1:8080/token", like=local)
    assert provider_url_ok("https://id.example/token", like=local)
    assert not provider_url_ok("http://id.example/token", like=local)
    assert not provider_url_ok("http://localhost:8080/token", like=ISSUER)


def test_the_name_is_short() -> None:
    assert get_auth_config({**OIDC, "TIK_OIDC_NAME": "x" * 40}).provider_name == "x" * 40
    with pytest.raises(ConfigError, match="TIK_OIDC_NAME must be at most 40"):
        get_auth_config({**OIDC, "TIK_OIDC_NAME": "x" * 41})


# --- the requests themselves (no network: `_open`, or what it opens with, is replaced) ---------


class Answer(BytesIO):
    headers = Message()


def test_the_requests_read_json_and_the_cache_lifetime(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[urllib.request.Request] = []

    def answer(body: bytes, cache: str | None = None) -> None:
        def opened(request: urllib.request.Request) -> Answer:
            sent.append(request)
            found = Answer(body)
            found.headers = Message()
            if cache:
                found.headers["Cache-Control"] = cache
            return found

        monkeypatch.setattr(oidc, "_open", opened)

    answer(b'{"a": 1}', "public, max-age=60")
    assert oidc.get_json("https://id.example") == ({"a": 1}, 60)
    answer(b"[]", "no-cache")
    assert oidc.get_json("https://id.example") == ([], oidc.DEFAULT_LIFETIME)
    assert oidc.post_form("https://id.example", {"a": "b c"}, authorization="Basic x") == []
    assert sent[-1].data == b"a=b+c"
    # Not among the headers a redirect would carry to another address.
    assert sent[-1].unredirected_hdrs["Authorization"] == "Basic x"
    assert "Authorization" not in sent[-1].headers
    answer(b"<html>")
    for call in (lambda: oidc.get_json("https://id.example"),
                 lambda: oidc.post_form("https://id.example", {})):  # fmt: skip
        with pytest.raises(oidc.SignInError):
            call()


def test_a_redirect_never_leaves_https() -> None:
    handler = oidc._StayOnHttps()
    request = urllib.request.Request("https://id.example/keys")
    ask = (request, BytesIO(), 302, "Found", Message())
    followed = handler.redirect_request(*ask, "https://other.example/keys")
    assert followed is not None and followed.full_url == "https://other.example/keys"
    for url in ("http://id.example/keys", "ftp://id.example/keys"):
        with pytest.raises(urllib.error.URLError):
            handler.redirect_request(*ask, url)


def test_the_requests_stay_on_https(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real `_open`, so its opener is built with the redirect rule. Only the two handlers that
    would connect are replaced."""
    sent: list[str] = []
    target = ""

    def answer(_handler: object, request: urllib.request.Request) -> addinfourl:
        sent.append(request.full_url)
        headers = Message()
        if len(sent) == 1:
            headers["Location"] = target
        response = addinfourl(
            BytesIO(b"{}"), headers, request.full_url, 302 if len(sent) == 1 else 200
        )
        response.msg = ""  # urllib's own handlers set it
        return response

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", answer)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", answer)

    target = "https://other.example/keys"
    assert oidc.get_json("https://id.example/keys")[0] == {}
    assert sent == ["https://id.example/keys", target]

    sent.clear()
    target = "http://id.example/keys"
    with pytest.raises(oidc.SignInError):
        oidc.get_json("https://id.example/keys")
    assert sent == ["https://id.example/keys"]


@pytest.mark.parametrize("body", [[], "x", None, {}, {"id_token": 1}])
def test_an_answer_with_no_id_token_is_a_failed_sign_in(
    fake: FakeProvider, monkeypatch: pytest.MonkeyPatch, body: Any
) -> None:
    monkeypatch.setattr(oidc, "post_form", lambda *a, **k: body)
    with pytest.raises(oidc.SignInError):
        config = AuthConfig(mode="oidc", issuer=ISSUER)
        oidc.exchange_code(config, oidc.discover(config), code="c", verifier="v")


@pytest.mark.parametrize("body", [[], "x", None])
def test_a_discovery_document_that_is_no_object_is_refused(
    monkeypatch: pytest.MonkeyPatch, body: Any
) -> None:
    oidc.reset_cache()
    monkeypatch.setattr(oidc, "get_json", lambda _url: (body, 60))
    with pytest.raises(oidc.SignInError):
        oidc.discover(AuthConfig(mode="oidc", issuer=ISSUER))


def test_a_long_cache_lifetime_is_cut(fake: FakeProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    config = AuthConfig(mode="oidc", issuer=ISSUER)
    monkeypatch.setattr(oidc, "MAX_LIFETIME", 0)
    oidc.discover(config)
    oidc.discover(config)
    assert fake.discoveries == 2


def test_finishing_needs_the_pending_sign_in(client: TestClient, fake: FakeProvider) -> None:
    query = begin(client, fake)
    for state in ("forged", "é"):
        failed_with(finish(client, query, state=state), "sign_in_failed")
    assert fake.posted == []
