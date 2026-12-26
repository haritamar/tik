"""Sign-in: the login redirect, the callback's checks, the session cookie, CSRF, the admin role and
the settings that decide whether the app starts. No provider is ever reached: its discovery
document, token endpoint and signing keys are replaced, and the ID tokens are signed with a key made
here. Most tests sign in with Google (`TIK_AUTH=google`); `test_oidc.py` has what differs with
another provider. Invented values only."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.api import oidc, session
from tik.api.main import create_app
from tik.config import (
    GOOGLE_ISSUER,
    REPO_ROOT,
    AuthConfig,
    ConfigError,
    HostingNote,
    get_auth_config,
    get_hosting_note,
    get_settings,
    is_server,
)
from tik.db.enums import JobKind, JobStatus, Role
from tik.db.migrate import SchemaBehindError, migrate
from tik.db.models import Job, Membership, Portfolio, User
from tik.db.session import Database

from .test_routes import error

URL = "http://testserver"
CLIENT_ID = "client-123.apps.example"
SECRET = "client-secret"
KEY = base64.urlsafe_b64encode(b"k" * 40).decode()
SUB = "sub-noa"
EMAIL = "noa@example.com"
CSRF = {"X-Tik-Csrf": "1"}


def make_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = make_key()
OTHER_KEY = make_key()


def jwk(key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    found = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return {**found, "kid": kid, "alg": "RS256", "use": "sig"}


class FakeProvider:
    """Stands in for a provider: its discovery document, token endpoint and key set."""

    def __init__(self, issuer: str = GOOGLE_ISSUER) -> None:
        self.issuer = issuer
        self.auth_url = "https://login.example/authorize"
        self.token_url = "https://login.example/token"
        self.keys_url = "https://keys.example/certs"
        self.document: dict[str, Any] = {
            "issuer": issuer,
            "authorization_endpoint": self.auth_url,
            "token_endpoint": self.token_url,
            "jwks_uri": self.keys_url,
            "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
        }
        self.keys = [jwk(SIGNING_KEY, "k1")]
        self.discoveries = 0
        self.authorization: str | None = None
        self.down = False  # its discovery document can't be read
        self.claims: dict[str, Any] = {}
        self.key: Any = SIGNING_KEY
        self.kid, self.algorithm = "k1", "RS256"
        self.posted: list[dict[str, str]] = []
        self.key_fetches = 0
        self.nonce = ""
        self.token_error = False

    def token(self) -> str:
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "sub": SUB,
            "email": EMAIL,
            "email_verified": True,
            "name": "Noa Example",
            "nonce": self.nonce,
            "exp": int(time.time()) + 600,
            "iat": int(time.time()),
            **self.claims,
        }
        headers = {"kid": self.kid} if self.kid else {}
        # Not `jwt.encode`, which refuses to make some of the wrong tokens the tests need.
        payload = json.dumps(claims).encode()
        return jwt.PyJWS().encode(payload, self.key, algorithm=self.algorithm, headers=headers)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def post_form(
            url: str, data: dict[str, str], *, authorization: str | None = None
        ) -> dict[str, Any]:
            assert url == self.token_url
            self.posted.append(data)
            self.authorization = authorization
            if self.token_error:
                raise oidc.SignInError
            return {"id_token": self.token()}

        def get_json(url: str) -> tuple[Any, int]:
            if url == self.issuer.rstrip("/") + "/.well-known/openid-configuration":
                self.discoveries += 1
                if self.down:
                    raise oidc.SignInError
                return self.document, 3600
            assert url == self.keys_url
            self.key_fetches += 1
            return {"keys": self.keys}, 3600

        monkeypatch.setattr(oidc, "post_form", post_form)
        monkeypatch.setattr(oidc, "get_json", get_json)
        oidc.reset_cache()


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    f = FakeProvider()
    f.install(monkeypatch)
    return f


@pytest.fixture
def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The database migrated (the deploy does that), then the app with Google sign-in."""
    migrate(get_settings())
    for name, value in {
        "TIK_AUTH": "google",
        "TIK_OAUTH_CLIENT_ID": CLIENT_ID,
        "TIK_OAUTH_CLIENT_SECRET": SECRET,
        "TIK_SESSION_KEY": KEY,
        "TIK_PUBLIC_URL": URL,
        "TIK_ALLOWED_EMAILS": f" {EMAIL.upper()} , dan@example.com,",
        "TIK_ADMIN_EMAILS": "boss@example.com",
    }.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def client(hosted: None, fake: FakeProvider) -> Iterator[TestClient]:
    with TestClient(create_app(), headers=CSRF) as c:
        yield c


def db(client: TestClient) -> Database:
    database: Database = client.app.state.database  # type: ignore[attr-defined]
    return database


def begin(client: TestClient, fake: FakeProvider, next: str | None = None) -> dict[str, list[str]]:
    resp = client.get(
        "/api/auth/login", params={"next": next} if next else {}, follow_redirects=False
    )
    assert resp.status_code == 303
    query = parse_qs(urlparse(resp.headers["location"]).query)
    fake.nonce = query["nonce"][0]
    return query


def finish(client: TestClient, query: dict[str, list[str]], **over: str):  # type: ignore[no-untyped-def]
    params = {"code": "the-code", "state": query["state"][0], **over}
    return client.get("/api/auth/callback", params=params, follow_redirects=False)


def sign_in(client: TestClient, fake: FakeProvider, next: str | None = None):  # type: ignore[no-untyped-def]
    return finish(client, begin(client, fake, next))


def users(client: TestClient) -> list[User]:
    with db(client).sessions() as s:
        return list(s.scalars(select(User).where(User.is_local.is_(False)).order_by(User.id)))


def put_cookie(client: TestClient, value: str) -> None:
    client.cookies.clear()
    client.cookies.set("__session", value)


def failed_with(resp, code: str) -> None:  # type: ignore[no-untyped-def]
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/?error={code}#/signin"


# --- the redirect to Google -------------------------------------------------------------------


def test_login_sends_the_browser_to_google_with_pkce(
    client: TestClient, fake: FakeProvider
) -> None:
    resp = client.get("/api/auth/login", params={"next": "/#/returns"}, follow_redirects=False)
    target = urlparse(resp.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == fake.auth_url
    q = {k: v[0] for k, v in parse_qs(target.query).items()}
    assert q["client_id"] == CLIENT_ID
    assert q["redirect_uri"] == f"{URL}/api/auth/callback"
    assert q["response_type"] == "code" and q["scope"] == "openid email profile"
    assert q["prompt"] == "select_account" and q["code_challenge_method"] == "S256"
    assert q["state"] and q["nonce"] and q["state"] != q["nonce"]
    cookie = resp.headers["set-cookie"].lower()
    assert cookie.startswith("__session=") and "httponly" in cookie and "samesite=lax" in cookie
    assert "path=/" in cookie
    # The pending state rides in the signed cookie: that is all Firebase Hosting forwards.
    pending = session.read(get_settings().auth, client)["p"]  # type: ignore[arg-type]
    assert (
        pending["s"] == q["state"] and pending["n"] == q["nonce"] and pending["x"] == "/#/returns"
    )
    digest = hashlib.sha256(pending["v"].encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == q["code_challenge"]


@pytest.mark.parametrize(
    "target", ["//evil.example", "/\\evil.example", "https://evil.example/", "evil", "/a\nb", None]
)
def test_next_must_stay_on_this_site(
    client: TestClient, fake: FakeProvider, target: str | None
) -> None:
    resp = sign_in(client, fake, target)
    assert resp.status_code == 303 and resp.headers["location"] == "/"


def test_next_is_where_the_user_lands(client: TestClient, fake: FakeProvider) -> None:
    assert sign_in(client, fake, "/?x=1#/costs").headers["location"] == "/?x=1#/costs"


def test_a_local_install_has_no_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(create_app()) as c:
        assert c.get("/api/auth/login", follow_redirects=False).status_code == 404
        assert c.get("/api/auth/me").json()["is_local"] is True
        assert c.get("/api/auth/me").json()["is_admin"] is True


# --- the callback ------------------------------------------------------------------------------


@pytest.mark.postgres
def test_the_happy_path_signs_a_new_user_in(client: TestClient, fake: FakeProvider) -> None:
    query = begin(client, fake, "/#/returns")
    resp = finish(client, query)
    assert resp.status_code == 303 and resp.headers["location"] == "/#/returns"
    sent = fake.posted[0]
    assert sent["code"] == "the-code" and sent["client_secret"] == SECRET
    assert sent["redirect_uri"] == f"{URL}/api/auth/callback"
    challenge = hashlib.sha256(sent["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(challenge).rstrip(b"=").decode() == query["code_challenge"][0]
    [user] = users(client)
    assert (user.oidc_issuer, user.oidc_sub) == (GOOGLE_ISSUER, SUB)
    assert (user.google_sub, user.email, user.name) == (SUB, EMAIL, "Noa Example")
    me = client.get("/api/auth/me").json()
    assert me["email"] == EMAIL and me["is_local"] is False and me["is_admin"] is False
    assert "p" not in session.read(get_settings().auth, client)  # type: ignore[arg-type]


@pytest.mark.postgres
def test_the_same_account_signs_in_again_without_a_second_user(
    client: TestClient, fake: FakeProvider
) -> None:
    sign_in(client, fake)
    client.post("/api/auth/logout")
    sign_in(client, fake)
    assert len(users(client)) == 1


def test_an_admin_is_allowed_without_being_listed(client: TestClient, fake: FakeProvider) -> None:
    fake.claims = {"sub": "sub-boss", "email": "Boss@Example.com"}
    sign_in(client, fake)
    assert client.get("/api/auth/me").json()["is_admin"] is True


@pytest.mark.parametrize(
    "claims",
    [
        {"nonce": "not-it"},
        {"aud": "another-client"},
        {"exp": int(time.time()) - 600},
        {"iss": "https://evil.example"},
        {"email_verified": False},
        {"email_verified": None},
    ],
    ids=["nonce", "audience", "expired", "issuer", "unverified", "no verification"],
)
def test_an_id_token_that_fails_a_check_signs_nobody_in(
    client: TestClient, fake: FakeProvider, claims: dict[str, Any]
) -> None:
    query = begin(client, fake)
    fake.claims = claims
    resp = finish(client, query)
    assert resp.status_code == 303 and resp.headers["location"].startswith("/?error=")
    assert users(client) == []
    error(client.get("/api/auth/me"), 401, "signed_out")


def test_google_may_write_the_verified_flag_as_text(client: TestClient, fake: FakeProvider) -> None:
    fake.claims = {"email_verified": "true", "iss": "accounts.google.com"}
    assert sign_in(client, fake).headers["location"] == "/"


def test_an_unverified_email_is_said_so(client: TestClient, fake: FakeProvider) -> None:
    query = begin(client, fake)
    fake.claims = {"email_verified": False}
    failed_with(finish(client, query), "email_not_verified")


def test_a_token_signed_with_another_key_is_refused(client: TestClient, fake: FakeProvider) -> None:
    query = begin(client, fake)
    fake.key, fake.kid = OTHER_KEY, "k1"
    failed_with(finish(client, query), "sign_in_failed")
    fake.kid = "unknown"  # a key id Google doesn't list, even after fetching the keys again
    failed_with(finish(client, query), "sign_in_failed")
    assert users(client) == []


def test_the_keys_are_kept_until_their_cache_lifetime_ends(
    client: TestClient, fake: FakeProvider
) -> None:
    sign_in(client, fake)
    client.post("/api/auth/logout")
    sign_in(client, fake)
    assert fake.key_fetches == 1


def test_a_wrong_state_or_none_fails(client: TestClient, fake: FakeProvider) -> None:
    query = begin(client, fake)
    failed_with(finish(client, query, state="forged"), "sign_in_failed")
    assert fake.posted == []  # nothing is exchanged for a state that isn't ours
    failed_with(client.get("/api/auth/callback", params={"code": "c"}, follow_redirects=False),
                "sign_in_failed")  # fmt: skip
    client.cookies.clear()
    failed_with(finish(client, query), "sign_in_failed")  # no cookie: no pending sign-in
    failed_with(client.get("/api/auth/callback", params={"error": "access_denied"},
                           follow_redirects=False), "sign_in_failed")  # fmt: skip


def test_a_sign_in_that_took_too_long_fails(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    query = begin(client, fake)
    monkeypatch.setattr(session, "PENDING_AGE", -1)
    failed_with(finish(client, query), "sign_in_failed")


def test_the_pending_sign_in_is_used_once(client: TestClient, fake: FakeProvider) -> None:
    query = begin(client, fake)
    assert finish(client, query).headers["location"] == "/"
    failed_with(finish(client, query), "sign_in_failed")


def test_a_failed_exchange_with_google_is_a_failed_sign_in(
    client: TestClient, fake: FakeProvider
) -> None:
    query = begin(client, fake)
    fake.token_error = True
    failed_with(finish(client, query), "sign_in_failed")


def test_someone_not_invited_gets_nothing_created(client: TestClient, fake: FakeProvider) -> None:
    fake.claims = {"sub": "sub-eve", "email": "eve@example.com"}
    failed_with(sign_in(client, fake), "not_invited")
    assert users(client) == []
    error(client.get("/api/auth/me"), 401, "signed_out")


@pytest.mark.postgres
def test_an_added_email_is_claimed_by_the_first_sign_in(
    client: TestClient, fake: FakeProvider
) -> None:
    with db(client).sessions() as s:
        s.add(User(email=EMAIL, name="added"))
        s.commit()
    sign_in(client, fake)
    [user] = users(client)
    assert (user.oidc_issuer, user.oidc_sub) == (GOOGLE_ISSUER, SUB)
    assert (user.google_sub, user.name) == (SUB, "added")


@pytest.mark.postgres
def test_an_existing_google_account_is_never_overwritten(
    client: TestClient, fake: FakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    with db(client).sessions() as s:
        s.add(User(email=EMAIL, name="theirs", google_sub="sub-other"))
        s.commit()
    failed_with(sign_in(client, fake), "account_mismatch")
    [user] = users(client)
    assert user.google_sub == "sub-other"
    error(client.get("/api/auth/me"), 401, "signed_out")
    assert EMAIL not in caplog.text and "belongs to another account" in caplog.text


def test_the_local_user_cannot_be_claimed(client: TestClient, fake: FakeProvider) -> None:
    from tik.db.models import LOCAL_USER_EMAIL

    fake.claims = {"email": LOCAL_USER_EMAIL}
    monkeypatch_allowed = get_settings().auth  # the allow-list names the address
    assert monkeypatch_allowed.allowed_by_settings(LOCAL_USER_EMAIL) is False
    failed_with(sign_in(client, fake), "not_invited")


# --- the session -------------------------------------------------------------------------------


def test_nobody_is_signed_out_by_default(client: TestClient) -> None:
    error(client.get("/api/auth/me"), 401, "signed_out")
    error(client.get("/api/me"), 401, "signed_out")


def test_a_tampered_cookie_is_signed_out(client: TestClient, fake: FakeProvider) -> None:
    sign_in(client, fake)
    put_cookie(client, client.cookies["__session"][:-3] + "abc")
    error(client.get("/api/auth/me"), 401, "signed_out")


def test_a_cookie_for_another_key_is_signed_out(client: TestClient, fake: FakeProvider) -> None:
    from itsdangerous import URLSafeTimedSerializer

    forged = URLSafeTimedSerializer("another-key", salt=session.SALT).dumps({"u": 1})
    put_cookie(client, forged)
    error(client.get("/api/auth/me"), 401, "signed_out")


def test_a_session_expires(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(client, fake)
    assert client.get("/api/auth/me").status_code == 200
    monkeypatch.setattr(session, "MAX_AGE", -1)
    error(client.get("/api/auth/me"), 401, "signed_out")


def test_a_session_ends_30_days_after_its_sign_in_however_often_it_is_signed_again(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(client, fake)
    start, day = time.time(), 24 * 3600
    now = [start]
    monkeypatch.setattr(time, "time", lambda: now[0])
    for days in (10, 20, 29):  # a sign-in started, and one failed, each write the cookie again
        now[0] = start + days * day
        failed_with(finish(client, begin(client, fake), state="forged"), "sign_in_failed")
        assert client.get("/api/me").status_code == 200
    now[0] = start + 30 * day + 60
    error(client.get("/api/me"), 401, "signed_out")
    query = begin(client, fake)
    error(client.get("/api/me"), 401, "signed_out")
    fake.claims = {"iat": int(start), "exp": int(start) + 600}  # PyJWT reads the real clock
    assert finish(client, query).headers["location"] == "/"  # a new sign-in works, for 30 days
    now[0] += 29 * day
    assert client.get("/api/me").status_code == 200


def test_a_cookie_without_a_sign_in_time_counts_from_its_signature(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One given before the time was kept: still valid, and not renewed either."""
    sign_in(client, fake)
    uid = users(client)[0].id
    put_cookie(client, cookie_of({"u": uid, "v": 0}))
    start, day = time.time(), 24 * 3600
    now = [start + 29 * day]
    monkeypatch.setattr(time, "time", lambda: now[0])
    begin(client, fake)
    assert client.get("/api/me").status_code == 200
    now[0] = start + 31 * day
    error(client.get("/api/me"), 401, "signed_out")
    for bad in (None, "0", True):
        put_cookie(client, cookie_of({"u": uid, "v": 0, "i": bad}))
        error(client.get("/api/me"), 401, "signed_out")


def test_a_sign_in_begun_just_before_the_session_ends_still_finishes(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(client, fake)
    start = time.time()
    now = [start + session.MAX_AGE - 60]
    monkeypatch.setattr(time, "time", lambda: now[0])
    query = begin(client, fake)
    now[0] += 120
    error(client.get("/api/me"), 401, "signed_out")
    fake.claims = {"iat": int(start), "exp": int(start) + 600}  # PyJWT reads the real clock
    assert finish(client, query).headers["location"] == "/"
    assert client.get("/api/me").status_code == 200


@pytest.mark.postgres
def test_removing_an_email_revokes_access_on_the_next_request(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(client, fake)
    assert client.get("/api/portfolios").status_code == 200
    monkeypatch.setenv("TIK_ALLOWED_EMAILS", "dan@example.com")
    error(client.get("/api/portfolios"), 401, "signed_out")


def test_a_deleted_user_is_signed_out(client: TestClient, fake: FakeProvider) -> None:
    sign_in(client, fake)
    with db(client).sessions() as s:
        s.delete(s.get_one(User, users(client)[0].id))
        s.commit()
    error(client.get("/api/auth/me"), 401, "signed_out")


def test_the_cookie_never_makes_the_local_user(client: TestClient, fake: FakeProvider) -> None:
    from itsdangerous import URLSafeTimedSerializer

    with db(client).sessions() as s:
        local_id = s.scalars(select(User.id).where(User.is_local.is_(True))).one()
    forged = URLSafeTimedSerializer(KEY, salt=session.SALT).dumps({"u": local_id})
    put_cookie(client, forged)
    error(client.get("/api/auth/me"), 401, "signed_out")


def test_logout_clears_the_session(client: TestClient, fake: FakeProvider) -> None:
    sign_in(client, fake)
    resp = client.post("/api/auth/logout")
    assert resp.status_code == 204 and "__session=" in resp.headers["set-cookie"]
    error(client.get("/api/auth/me"), 401, "signed_out")


def cookie_of(payload: dict[str, Any]) -> str:
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(KEY, salt=session.SALT).dumps(payload)


@pytest.mark.postgres
def test_signing_out_on_all_devices_refuses_every_earlier_cookie_of_that_user(
    client: TestClient, fake: FakeProvider
) -> None:
    sign_in(client, fake)
    phone = client.cookies["__session"]
    client.cookies.clear()
    fake.claims = {"sub": "sub-dan", "email": "dan@example.com"}
    sign_in(client, fake)
    dan = client.cookies["__session"]
    client.cookies.clear()
    fake.claims = {}
    sign_in(client, fake)
    laptop = client.cookies["__session"]

    resp = client.post("/api/auth/logout-all")
    assert resp.status_code == 204 and '__session=""' in resp.headers["set-cookie"]
    error(client.get("/api/me"), 401, "signed_out")  # this browser's cookie is gone
    for old in (phone, laptop, cookie_of({"u": users(client)[0].id})):
        put_cookie(client, old)
        error(client.get("/api/me"), 401, "signed_out")
        error(client.get("/api/portfolios"), 401, "signed_out")
        error(client.post("/api/auth/logout-all"), 401, "signed_out")
    put_cookie(client, dan)
    assert client.get("/api/me").json()["email"] == "dan@example.com"

    client.cookies.clear()
    sign_in(client, fake)  # signing in again works, and the old cookies stay refused
    assert client.get("/api/me").json()["email"] == EMAIL
    put_cookie(client, phone)
    error(client.get("/api/me"), 401, "signed_out")


def test_a_refused_cookie_is_not_revived_by_starting_a_sign_in(
    client: TestClient, fake: FakeProvider
) -> None:
    """Starting (or failing) a sign-in writes the cookie's payload again: with its old version."""
    sign_in(client, fake)
    copied = client.cookies["__session"]
    client.post("/api/auth/logout-all")
    put_cookie(client, copied)
    query = begin(client, fake)
    error(client.get("/api/me"), 401, "signed_out")
    failed_with(finish(client, query, state="forged"), "sign_in_failed")
    error(client.get("/api/me"), 401, "signed_out")


def test_a_normal_sign_out_leaves_the_other_devices(client: TestClient, fake: FakeProvider) -> None:
    sign_in(client, fake)
    phone = client.cookies["__session"]
    client.post("/api/auth/logout")
    put_cookie(client, phone)
    assert client.get("/api/me").status_code == 200


def test_a_cookie_from_before_there_were_versions_still_works(
    client: TestClient, fake: FakeProvider
) -> None:
    sign_in(client, fake)
    uid = users(client)[0].id
    put_cookie(client, cookie_of({"u": uid}))
    assert client.get("/api/me").json()["email"] == EMAIL
    for version in (1, -1, None, "0", False):
        put_cookie(client, cookie_of({"u": uid, "v": version}))
        error(client.get("/api/me"), 401, "signed_out")


def test_signing_out_on_all_devices_needs_the_csrf_header(
    client: TestClient, fake: FakeProvider
) -> None:
    sign_in(client, fake)
    error(client.post("/api/auth/logout-all", headers={"X-Tik-Csrf": ""}), 403, "csrf")
    assert client.get("/api/me").status_code == 200


def test_a_local_install_has_no_sessions_to_end() -> None:
    with TestClient(create_app()) as local:
        error(local.post("/api/auth/logout-all"), 404, "not_found")
        assert local.get("/api/me").json()["is_local"] is True


@pytest.mark.postgres
def test_a_signed_in_user_opens_only_their_portfolios(
    client: TestClient, fake: FakeProvider
) -> None:
    with db(client).sessions() as s:
        mine, theirs = Portfolio(name="Mine"), Portfolio(name="Theirs")
        s.add_all([mine, theirs])
        s.flush()
        s.add(User(email=EMAIL, name="n"))
        s.flush()
        uid = s.scalars(select(User.id).where(User.email == EMAIL)).one()
        s.add(Membership(user_id=uid, portfolio_id=mine.id, role=Role.VIEW))
        s.commit()
        ids = (mine.id, theirs.id)
    sign_in(client, fake)
    assert [p["name"] for p in client.get("/api/portfolios").json()] == ["Mine"]
    error(client.get("/api/accounts", headers={"X-Tik-Portfolio": str(ids[1])}), 404,
          "portfolio_not_found")  # fmt: skip


@pytest.mark.postgres
def test_every_route_needs_a_session_but_the_public_ones(client: TestClient) -> None:
    """With sign-in no route answers a signed-out caller with data: each goes through the
    user (`identify`), directly or through `current_portfolio`."""
    public = {"/api/health", "/api/auth/logout", "/api/auth/provider", "/api/hosting-note"}
    checked = 0
    for path, ops in client.app.openapi()["paths"].items():  # type: ignore[attr-defined]
        if path in public:
            continue
        for method in ops:
            url = path.format_map(_Any())
            resp = client.request(method, url, json={})
            assert resp.status_code == 401, f"{method} {path}: {resp.status_code}"
            assert resp.json()["code"] == "signed_out"
            checked += 1
    assert checked > 40


class _Any(dict[str, str]):
    def __missing__(self, key: str) -> str:
        return "1"


@pytest.mark.parametrize(
    ("en", "he"),
    [(None, None), ("Kept at <b>Example</b>, in Utopia.", "נשמר אצל דוגמה."), ("Kept here.", None),
     (None, "נשמר כאן.")],
)  # fmt: skip
def test_the_hosting_note_is_public(
    hosted: None, monkeypatch: pytest.MonkeyPatch, en: str | None, he: str | None
) -> None:
    for name, value in (("TIK_HOSTING_NOTE_EN", en), ("TIK_HOSTING_NOTE_HE", he)):
        monkeypatch.setenv(name, value or " ")
    with TestClient(create_app()) as c:
        resp = c.get("/api/hosting-note")
    assert (resp.status_code, resp.json()) == (200, {"en": en, "he": he})


def test_the_hosting_note_is_one_line_of_limited_length(hosted: None) -> None:
    auth = get_auth_config()
    note = get_hosting_note(auth, {"TIK_HOSTING_NOTE_EN": " Kept\n  here. "})
    assert (note.en, note.he) == ("Kept here.", None)
    assert get_hosting_note(auth, {"TIK_HOSTING_NOTE_HE": "x" * 300}).he == "x" * 300
    with pytest.raises(ConfigError, match="TIK_HOSTING_NOTE_HE must be at most 300"):
        get_hosting_note(auth, {"TIK_HOSTING_NOTE_HE": "x" * 301})


def test_a_local_install_has_no_hosting_note() -> None:
    assert get_hosting_note(AuthConfig(), {"TIK_HOSTING_NOTE_EN": "Kept here."}) == HostingNote()


def test_the_privacy_page_is_public_and_the_health_check_too(client: TestClient) -> None:
    resp = client.get("/privacy", follow_redirects=False)
    assert resp.status_code == 302 and resp.headers["location"] == "/#/privacy"
    assert client.get("/api/health").status_code == 200


# --- CSRF ------------------------------------------------------------------------------------


def test_a_change_without_the_header_is_refused(client: TestClient, fake: FakeProvider) -> None:
    sign_in(client, fake)
    resp = client.post("/api/portfolios", json={"name": "X"}, headers={"X-Tik-Csrf": ""})
    error(resp, 403, "csrf")
    for method in ("put", "patch", "delete"):
        error(getattr(client, method)("/api/me", headers={"X-Tik-Csrf": ""}), 403, "csrf")
    assert client.get("/api/portfolios").json() == []


def test_a_change_from_another_origin_is_refused(client: TestClient, fake: FakeProvider) -> None:
    sign_in(client, fake)
    body = {"name": "X"}
    resp = client.post("/api/portfolios", json=body, headers={"Origin": "https://evil.example"})
    error(resp, 403, "csrf")
    assert client.post("/api/portfolios", json=body, headers={"Origin": URL}).status_code == 201
    assert client.post("/api/portfolios", json={"name": "Y"}).status_code == 201  # no Origin


def test_reads_need_no_header(client: TestClient, fake: FakeProvider) -> None:
    sign_in(client, fake)
    resp = client.get("/api/me", headers={"X-Tik-Csrf": "", "Origin": "https://evil.example"})
    assert resp.status_code == 200


def test_no_site_is_let_in_by_cors(client: TestClient) -> None:
    resp = client.options(
        "/api/me",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in resp.headers


# --- the admin role ----------------------------------------------------------------------------


def as_admin(client: TestClient, fake: FakeProvider, email: str) -> None:
    fake.claims = {"sub": f"sub-{email}", "email": email}
    sign_in(client, fake)
    with db(client).sessions() as s:
        uid = s.scalars(select(User.id).where(User.email == email)).one()
        pid = s.scalars(select(Portfolio.id)).first()
        if pid is None:
            p = Portfolio(name="Mine")
            s.add(p)
            s.flush()
            pid = p.id
        s.add(Membership(user_id=uid, portfolio_id=pid, role=Role.MANAGE))
        s.commit()


@pytest.mark.postgres
def test_refresh_and_rebuild_are_for_admins(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tik.api.routes.marketdata.run_refresh", lambda *a, **k: None)
    monkeypatch.setattr("tik.api.routes.admin.run_rebuild", lambda *a: None)
    as_admin(client, fake, EMAIL)
    error(client.post("/api/marketdata/refresh"), 403, "admin_only")
    error(client.post("/api/admin/rebuild"), 403, "admin_only")
    client.post("/api/auth/logout")
    as_admin(client, fake, "boss@example.com")
    assert client.post("/api/marketdata/refresh").status_code == 202
    assert client.post("/api/admin/rebuild").status_code in (202, 409)


@pytest.mark.postgres
def test_a_rebuild_is_seen_by_admins_only(client: TestClient, fake: FakeProvider) -> None:
    """Also in the portfolio it was started from: its counts cover every portfolio."""
    as_admin(client, fake, "boss@example.com")
    with db(client).sessions() as s:
        pid = s.scalars(select(Portfolio.id)).one()
        job = Job(
            kind=JobKind.REBUILD, status=JobStatus.SUCCEEDED, created_at=datetime.now(UTC),
            result_json={"portfolio_id": pid},
        )  # fmt: skip
        s.add(job)
        s.commit()
        job_id = job.id
    url, listed = f"/api/marketdata/jobs/{job_id}", "/api/marketdata/jobs"
    assert client.get(url).status_code == 200
    assert [j["id"] for j in client.get(listed).json()] == [job_id]
    client.post("/api/auth/logout")
    as_admin(client, fake, EMAIL)  # manages the same portfolio, not an admin
    error(client.get(url), 404, "job_not_found")
    assert client.get(listed).json() == []


def test_shared_public_data_is_committed_by_admins_only(
    client: TestClient, fake: FakeProvider
) -> None:
    from tik.db.models import PensionTrackMonth, PensionTrackMonthHistory
    from tik.marketdata import pension_tracks as pt

    from ..synthetic import make_synthetic as ms

    first = ms.tracks_csv("pensia", ms.PENSIA_2023)
    restated = dict(ms.PENSIA_2023)
    restated[(1002, 202312)] = ("0.2", "805", "0.3", "1.2", "402.5", "100.25", "50")
    second = ms.tracks_csv("pensia", restated)
    settings = get_settings()
    keys = [pt.stage(settings, first), pt.stage(settings, second)]
    nothing = "0" * 64

    as_admin(client, fake, EMAIL)  # a manager of a portfolio, not an admin
    error(client.post(f"/api/imports/tracks/{keys[0]}/commit"), 403, "admin_only")
    error(client.post(f"/api/imports/prices/{nothing}/commit"), 403, "admin_only")
    error(client.delete(f"/api/imports/prices/{nothing}"), 403, "admin_only")
    with db(client).sessions() as s:
        assert s.scalars(select(PensionTrackMonth)).first() is None
    client.post("/api/auth/logout")

    as_admin(client, fake, "boss@example.com")
    error(client.post(f"/api/imports/prices/{nothing}/commit"), 404, "price_file_not_found")
    error(client.delete(f"/api/imports/prices/{nothing}"), 404, "price_file_not_found")
    assert client.post(f"/api/imports/tracks/{keys[0]}/commit").status_code == 200
    assert client.post(f"/api/imports/tracks/{keys[1]}/commit").json()["differing"] == 1
    with db(client).sessions() as s:
        boss = s.scalars(select(User.id).where(User.email == "boss@example.com")).one()
        (kept,) = s.scalars(select(PensionTrackMonthHistory)).all()
        assert kept.user_id == boss and kept.file_sha256 == keys[1]


@pytest.mark.postgres
def test_a_database_write_cannot_make_an_admin(client: TestClient, fake: FakeProvider) -> None:
    as_admin(client, fake, EMAIL)
    with db(client).sessions() as s:
        s.execute(User.__table__.update().values(name="boss@example.com"))  # type: ignore[attr-defined]
        s.commit()
    assert client.get("/api/me").json()["is_admin"] is False


# --- starting up -------------------------------------------------------------------------------

GOOGLE = {
    "TIK_AUTH": "google",
    "TIK_OAUTH_CLIENT_ID": "id",
    "TIK_OAUTH_CLIENT_SECRET": "secret",
    "TIK_SESSION_KEY": KEY,
    "TIK_PUBLIC_URL": "https://tik.example/",
}


# Server mode: said by TIK_MODE, or (unset) by Cloud Run's own variable.
SERVERS = [{"TIK_MODE": "server"}, {"TIK_MODE": " Server "}, {"K_SERVICE": "tik"},
           {"K_SERVICE": "tik", "TIK_MODE": ""},
           {"K_SERVICE": "tik", "TIK_MODE": "server"}]  # fmt: skip
LOCALS = [{}, {"TIK_MODE": "local"}, {"TIK_MODE": "local", "K_SERVICE": "tik"}]


@pytest.mark.parametrize("server", SERVERS)
def test_server_mode_refuses_the_local_user_and_an_http_address(server: dict[str, str]) -> None:
    assert is_server(server)
    for env in (server, {**server, "TIK_AUTH": "local"}):
        with pytest.raises(ConfigError, match="TIK_AUTH=oidc or google"):
            get_auth_config(env)
        assert get_auth_config(env, strict=False).sign_in is False  # a command, not the app
    with pytest.raises(ConfigError, match="https"):
        get_auth_config({**GOOGLE, **server, "TIK_PUBLIC_URL": "http://tik.example"})
    assert get_auth_config({**GOOGLE, **server}).sign_in


@pytest.mark.parametrize("local", LOCALS)
def test_local_mode_allows_the_local_user_and_an_http_address(local: dict[str, str]) -> None:
    assert not is_server(local)
    assert get_auth_config(local).sign_in is False
    http = get_auth_config({**GOOGLE, **local, "TIK_PUBLIC_URL": "http://localhost:8000"})
    assert http.sign_in and not http.secure_cookies


@pytest.mark.parametrize("strict", [True, False])
def test_an_unknown_tik_mode_is_refused(strict: bool) -> None:
    with pytest.raises(ConfigError, match="TIK_MODE"):
        get_auth_config({**GOOGLE, "TIK_MODE": "hosted"}, strict=strict)


@pytest.mark.parametrize(("name", "value"), [("TIK_MODE", "server"), ("K_SERVICE", "tik")])
def test_the_app_does_not_start_on_a_server_without_google(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError):
        create_app()


def test_the_image_runs_in_server_mode() -> None:
    """It listens on every address, so it must not start without sign-in."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    runtime = dockerfile[dockerfile.rindex("\nFROM ") :]
    assert "--host 0.0.0.0" in runtime
    assert re.search(r"^\s+TIK_MODE=server\b", runtime, re.MULTILINE)


def test_google_mode_needs_every_setting() -> None:
    for missing in ("TIK_OAUTH_CLIENT_ID", "TIK_OAUTH_CLIENT_SECRET", "TIK_SESSION_KEY",
                    "TIK_PUBLIC_URL"):  # fmt: skip
        env = {k: v for k, v in GOOGLE.items() if k != missing}
        with pytest.raises(ConfigError, match=missing):
            get_auth_config(env)
    config = get_auth_config({**GOOGLE, "K_SERVICE": "tik"})
    assert config.sign_in and config.public_url == "https://tik.example"
    assert config.redirect_uri == "https://tik.example/api/auth/callback" and config.secure_cookies


def test_an_unknown_mode_is_refused() -> None:
    with pytest.raises(ConfigError, match="TIK_AUTH"):
        get_auth_config({"TIK_AUTH": "none"})


def test_the_cli_reads_google_settings_without_demanding_them() -> None:
    assert get_auth_config({"TIK_AUTH": "google"}, strict=False).sign_in


def test_the_email_lists_are_trimmed_and_lower_cased() -> None:
    config = get_auth_config(
        {**GOOGLE, "TIK_ALLOWED_EMAILS": " A@x.com,, b@X.com ", "TIK_ADMIN_EMAILS": "C@x.com"}
    )
    assert config.allowed_by_settings("a@X.COM ") and config.allowed_by_settings("c@x.com")
    assert not config.is_admin("a@x.com") and config.is_admin(" C@x.com")
    assert not config.allowed_by_settings("d@x.com")


def test_the_app_will_not_serve_a_database_behind_head(
    hosted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hosted, the app doesn't migrate: a fresh database means the deploy didn't."""
    from pathlib import Path

    fresh = Path(get_settings().data_dir) / "fresh.db"
    from tik.config import sqlite_url

    monkeypatch.setenv("TIK_DB_URL", sqlite_url(fresh))
    app = create_app()
    with pytest.raises(SchemaBehindError), TestClient(app):
        pass
    assert app.state.database is None
    from sqlalchemy import create_engine, inspect

    engine = create_engine(sqlite_url(fresh))
    try:
        assert not inspect(engine).has_table("users")  # nothing was built
    finally:
        engine.dispose()


def test_no_api_documentation_is_served_hosted(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
    assert "/api/health" in client.app.openapi()["paths"]  # type: ignore[attr-defined]


def test_the_session_key_must_be_long_enough() -> None:
    short = base64.urlsafe_b64encode(b"k" * 16).decode()
    with pytest.raises(ConfigError, match="32 bytes"):
        get_auth_config({**GOOGLE, "TIK_SESSION_KEY": short})
    with pytest.raises(ConfigError, match="32 bytes"):
        get_auth_config({**GOOGLE, "TIK_SESSION_KEY": "short key!"})
    assert get_auth_config({**GOOGLE, "TIK_SESSION_KEY": "x" * 32 + "!"}).sign_in


def test_a_token_a_little_past_its_expiry_is_accepted(
    client: TestClient, fake: FakeProvider
) -> None:
    query = begin(client, fake)
    fake.claims = {"exp": int(time.time()) - 30}
    assert finish(client, query).headers["location"] == "/"


def test_a_changed_google_email_follows_into_the_allowed_one(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(client, fake)
    monkeypatch.setenv("TIK_ALLOWED_EMAILS", "new@example.com")
    fake.claims = {"email": "New@Example.com"}
    assert sign_in(client, fake).headers["location"] == "/"
    assert users(client)[0].email == "new@example.com"
    assert client.get("/api/me").status_code == 200  # no sign-in loop


@pytest.mark.postgres
def test_a_changed_email_that_another_row_has_is_refused(
    client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(client, fake)
    with db(client).sessions() as s:
        s.add(User(email="new@example.com", name="other"))
        s.commit()
    monkeypatch.setenv("TIK_ALLOWED_EMAILS", "new@example.com")
    fake.claims = {"email": "new@example.com"}
    failed_with(sign_in(client, fake), "not_invited")
    assert users(client)[0].email == EMAIL
