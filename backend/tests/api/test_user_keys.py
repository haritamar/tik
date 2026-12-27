"""Users' fetch keys, hosted: kept encrypted in the database, one set per user and source,
never returned or logged; a fetch uses the signed-in user's own keys and only into a portfolio
they manage. Locally nothing changes (`.env`)."""

from __future__ import annotations

import base64
import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik import user_keys
from tik.api.main import create_app
from tik.config import GOOGLE_ISSUER, AuthConfig, Settings, get_settings
from tik.db.enums import Role
from tik.db.models import Membership, User, UserSecret
from tik.ingest.fetch import FetchError

from ..synthetic import make_synthetic as ms
from .test_access import as_user
from .test_routes import database

API_KEY = "fake-kraken-key-one"
PRIVATE = base64.b64encode(b"private-bytes-0123456789").decode()
TOKEN = "fake-flex-token-one"
KRAKEN = {"api_key": API_KEY, "private_key": PRIVATE}
IBKR = {"flex_token": TOKEN, "query_id": "123456"}
SECRETS = (API_KEY, PRIVATE, TOKEN, "123456")
NAME = "kraken-spot-ledgers-2025-01-01-2025-06-30.csv"


@pytest.fixture(autouse=True)
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("TIK_ENCRYPTION_KEY", key)
    return key


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


ALLOWED = AuthConfig(allowed_emails=frozenset({"a@example.com", "b@example.com"}))


@pytest.fixture
def me(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> User:
    """A signed-in (non-local) user who manages the portfolio Dana."""
    portfolio = client.post("/api/portfolios", json={"name": "Dana"}).json()["id"]
    return as_user(client, monkeypatch, "a@example.com", {portfolio: Role.MANAGE})


def no_secret_in(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text


def test_keys_round_trip_encrypted(client: TestClient, me: User) -> None:
    assert client.get("/api/me/keys").json() == [
        {"kind": "kraken", "set": False, "updated_at": None, "readable": True},
        {"kind": "ibkr", "set": False, "updated_at": None, "readable": True},
    ]
    put = client.put("/api/me/keys/kraken", json=KRAKEN)
    assert put.status_code == 200 and put.json()["set"] and put.json()["updated_at"]
    no_secret_in(put.text)
    listed = client.get("/api/me/keys")
    assert [(k["kind"], k["set"]) for k in listed.json()] == [("kraken", True), ("ibkr", False)]
    no_secret_in(listed.text)

    with database(client).sessions() as session:
        (row,) = session.scalars(select(UserSecret)).all()
        no_secret_in(row.ciphertext)  # only the ciphertext is stored
        assert row.user_id == me.id and row.kind == "kraken"
        assert user_keys.load(session, get_settings(), me.id, "kraken") == KRAKEN

    first = put.json()["updated_at"]
    again = client.put("/api/me/keys/kraken", json={**KRAKEN, "api_key": "OTHERKEY"})
    assert again.json()["updated_at"] >= first
    with database(client).sessions() as session:
        assert len(session.scalars(select(UserSecret)).all()) == 1  # replaced, not added
        assert user_keys.load(session, get_settings(), me.id, "kraken")["api_key"] == "OTHERKEY"

    assert client.delete("/api/me/keys/kraken").status_code == 204
    assert client.delete("/api/me/keys/kraken").status_code == 204  # nothing left: fine
    assert client.get("/api/me/keys").json()[0]["set"] is False


@pytest.mark.parametrize(
    ("kind", "body", "field"),
    [
        ("kraken", {"api_key": API_KEY}, "private_key"),
        ("kraken", {**KRAKEN, "private_key": "not base64 !!"}, "private_key"),
        ("kraken", {**KRAKEN, "api_key": "has space"}, "api_key"),
        ("kraken", {**KRAKEN, "api_key": "x" * 600}, "api_key"),
        ("kraken", {**KRAKEN, "flex_token": TOKEN}, "flex_token"),
        ("ibkr", {**IBKR, "query_id": "12ab"}, "query_id"),
        ("ibkr", {"flex_token": "  ", "query_id": "1"}, "flex_token"),
    ],
)
def test_keys_are_checked_for_shape_and_never_echoed(
    client: TestClient, me: User, kind: str, body: dict[str, str], field: str
) -> None:
    resp = client.put(f"/api/me/keys/{kind}", json=body)
    assert resp.status_code == 422 and resp.json()["code"] == "invalid_keys"
    assert resp.json()["details"]["field"] == field
    no_secret_in(resp.text)
    assert client.get("/api/me/keys").json()[0]["set"] is False


def test_an_unknown_source_or_field_is_refused_without_echo(client: TestClient, me: User) -> None:
    assert client.put("/api/me/keys/binance", json=KRAKEN).status_code == 422
    resp = client.put("/api/me/keys/kraken", json={**KRAKEN, "extra": TOKEN})
    assert resp.status_code == 422
    no_secret_in(resp.text)


def test_a_wrong_encryption_key_is_a_clean_error(
    client: TestClient, me: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client.put("/api/me/keys/kraken", json=KRAKEN)
    monkeypatch.setenv("TIK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    caplog.set_level(logging.DEBUG)
    listed = client.get("/api/me/keys").json()
    assert listed[0] == {**listed[0], "set": True, "readable": False}
    with database(client).sessions() as session, pytest.raises(user_keys.KeysUnreadable) as e:
        user_keys.load(session, get_settings(), me.id, "kraken")
    assert e.value.__cause__ is None and e.value.__suppress_context__
    no_secret_in(str(e.value) + caplog.text)
    # Saving again with the key now in use makes them readable.
    assert client.put("/api/me/keys/kraken", json=KRAKEN).json()["readable"] is True


def test_a_server_without_an_encryption_key_keeps_no_keys(
    client: TestClient, me: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TIK_ENCRYPTION_KEY")
    resp = client.put("/api/me/keys/kraken", json=KRAKEN)
    assert resp.status_code == 409 and resp.json()["code"] == "encryption_not_configured"
    monkeypatch.setenv("TIK_ENCRYPTION_KEY", "not a fernet key")
    assert client.put("/api/me/keys/kraken", json=KRAKEN).status_code == 409
    assert "not a fernet key" not in repr(get_settings())


def test_the_local_user_has_no_stored_keys(client: TestClient) -> None:
    for resp in (
        client.get("/api/me/keys"),
        client.put("/api/me/keys/kraken", json=KRAKEN),
        client.delete("/api/me/keys/kraken"),
    ):
        assert resp.status_code == 409 and resp.json()["code"] == "keys_local"


# --- fetching with them ---------------------------------------------------------------------


def fake_fetch(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str] | None]:
    """Replace the network call; records the keys each fetch was given."""
    seen: list[dict[str, str] | None] = []

    def fetch(
        source: str, say: Callable[[str], None] = print, keys: dict[str, str] | None = None
    ) -> tuple[str, bytes]:
        seen.append(keys)
        return NAME, ms.kraken_csv().encode()

    monkeypatch.setattr("tik.api.routes.fetches.fetch_report", fetch)
    return seen


def job_of(client: TestClient, started: Any, **headers: str) -> dict[str, Any]:
    out: dict[str, Any] = client.get(
        f"/api/marketdata/jobs/{started.json()['id']}", headers=headers
    ).json()
    return out


def sources(client: TestClient, **headers: str) -> dict[str, dict[str, Any]]:
    resp = client.get("/api/imports/fetch/sources", headers=headers)
    return {s["source"]: s for s in resp.json()}


def test_a_fetch_uses_the_signed_in_users_keys(
    client: TestClient, me: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = fake_fetch(monkeypatch)
    assert sources(client)["kraken"]["connectable"] is False  # no keys yet
    refused = client.post("/api/imports/fetch/kraken")
    assert refused.status_code == 409 and refused.json()["code"] == "not_fetchable"

    client.put("/api/me/keys/kraken", json=KRAKEN)
    assert sources(client)["kraken"]["connectable"] is True
    assert sources(client)["ibkr"]["connectable"] is False
    started = client.post("/api/imports/fetch/kraken")
    assert started.status_code == 202
    job = job_of(client, started)
    assert job["status"] == "succeeded" and job["import_id"] is not None
    assert seen == [KRAKEN]
    no_secret_in(started.text + str(job))


def test_a_rejected_token_names_no_environment_variable(
    client: TestClient, me: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hosted, the token is replaced in Settings."""

    def expired(*_: Any, **__: Any) -> tuple[str, bytes]:
        raise FetchError("IBKR: Token has expired. (code 1012)", ("ibkr:1012",))

    monkeypatch.setattr("tik.api.routes.fetches.fetch_report", expired)
    client.put("/api/me/keys/ibkr", json={"flex_token": "123456", "query_id": "42"})
    job = job_of(client, client.post("/api/imports/fetch/ibkr"))
    assert (job["error_code"], job["error_names"]) == ("token_expired", [])


def test_missing_keys_name_no_environment_variables(
    client: TestClient, me: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = fake_fetch(monkeypatch)
    # An account fetched before, then the user removes their keys: the fetch itself says so.
    client.put("/api/me/keys/kraken", json=KRAKEN)
    started = client.post("/api/imports/fetch/kraken")
    job = job_of(client, started)
    client.post(f"/api/imports/{job['import_id']}/commit", json={})
    from sqlalchemy import update

    from tik.db.models import Import

    with database(client).sessions() as session:
        session.execute(
            update(Import).values(summary_json={"fetched": "kraken", "fetched_by": me.id})
        )
        session.commit()
    client.delete("/api/me/keys/kraken")
    started = client.post("/api/imports/fetch/kraken")
    assert started.status_code == 202
    failed = job_of(client, started)
    assert failed["status"] == "failed" and failed["error_code"] == "keys_missing"
    assert failed["error_names"] == [] and "KRAKEN" not in str(failed)
    assert seen == [KRAKEN]  # the second fetch never reached the broker


def test_unreadable_keys_fail_the_fetch_cleanly(
    client: TestClient,
    me: User,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen = fake_fetch(monkeypatch)
    client.put("/api/me/keys/kraken", json=KRAKEN)
    monkeypatch.setenv("TIK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    caplog.set_level(logging.DEBUG)
    started = client.post("/api/imports/fetch/kraken")
    assert started.status_code == 202  # connectable: keys are set (they just can't be read)
    job = job_of(client, started)
    assert job["status"] == "failed" and job["error_code"] == "keys_unreadable"
    assert seen == []
    no_secret_in(str(job) + caplog.text)
    assert "Traceback" not in caplog.text


def test_one_users_keys_are_never_another_users(
    client: TestClient, me: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seen = fake_fetch(monkeypatch)
    caplog.set_level(logging.DEBUG)
    mine = client.get("/api/portfolios").json()[0]["id"]
    with database(client).sessions() as session:
        theirs = [m.portfolio_id for m in session.scalars(select(Membership))]
    assert theirs == [mine]
    client.put("/api/me/keys/kraken", json=KRAKEN)

    # B manages their own portfolio and only views A's.
    from tik.db.models import Portfolio

    with database(client).sessions() as session:
        b_own = Portfolio(name="Bob")
        session.add(b_own)
        session.flush()
        b = User(email="b@example.com", name="b", oidc_issuer=GOOGLE_ISSUER, oidc_sub="sub-b")
        session.add(b)
        session.flush()
        session.add(Membership(user_id=b.id, portfolio_id=b_own.id, role=Role.MANAGE))
        session.add(Membership(user_id=b.id, portfolio_id=mine, role=Role.VIEW))
        session.commit()
        b_id, b_portfolio = b.id, b_own.id

    def identify(session: Any, request: Any = None) -> User:
        found = session.get(User, b_id)
        assert isinstance(found, User)
        return found

    monkeypatch.setattr("tik.api.deps.identify", identify)
    own, viewed = {"X-Tik-Portfolio": str(b_portfolio)}, {"X-Tik-Portfolio": str(mine)}

    assert [k["set"] for k in client.get("/api/me/keys").json()] == [False, False]  # not A's
    assert not any(s["connectable"] for s in sources(client, **own).values())
    assert not any(s["connectable"] for s in sources(client, **viewed).values())
    refused = client.post("/api/imports/fetch/kraken", headers=own)
    assert refused.status_code == 409  # no keys of their own: A's are not offered
    assert seen == []

    # With keys of their own, B fetches into their portfolio with those; the viewed one is closed.
    other = {"api_key": "BOBKEY", "private_key": base64.b64encode(b"bob-private-bytes").decode()}
    client.put("/api/me/keys/kraken", json=other)
    assert sources(client, **own)["kraken"]["connectable"] is True
    assert sources(client, **viewed)["kraken"]["connectable"] is False  # they only view it
    forbidden = client.post("/api/imports/fetch/kraken", headers=viewed)
    assert forbidden.status_code == 403
    started = client.post("/api/imports/fetch/kraken", headers=own)
    assert job_of(client, started, **own)["status"] == "succeeded"
    assert seen == [other]  # B's keys, never A's
    no_secret_in(caplog.text)
    assert "BOBKEY" not in caplog.text

    # An account B only views never reads as fetchable to them, even with fetched history there.
    accounts = client.get("/api/accounts", headers=viewed).json()
    assert all(a["fetchable"] is False for a in accounts)


def test_local_fetch_still_reads_the_machines_keys(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = fake_fetch(monkeypatch)
    client.post("/api/portfolios", json={"name": "Dana"})
    monkeypatch.setattr("tik.api.routes.fetches.configured", lambda _source: True)
    assert sources(client)["kraken"]["connectable"] is True
    started = client.post("/api/imports/fetch/kraken")
    assert job_of(client, started)["status"] == "succeeded"
    assert seen == [None]  # no stored keys: the fetch reads the environment / `.env` itself


def test_settings_never_show_the_encryption_key(encryption_key: str) -> None:
    settings: Settings = get_settings()
    assert settings.encryption_key == encryption_key
    assert encryption_key not in repr(settings)


def test_hosted_accounts_are_fetchable_only_for_a_manager_with_keys(
    client: TestClient, me: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import update

    from tik.db.models import Import

    fake_fetch(monkeypatch)
    client.put("/api/me/keys/kraken", json=KRAKEN)
    job = job_of(client, client.post("/api/imports/fetch/kraken"))
    client.post(f"/api/imports/{job['import_id']}/commit", json={})
    with database(client).sessions() as session:
        session.execute(
            update(Import).values(summary_json={"fetched": "kraken", "fetched_by": me.id})
        )
        session.commit()
    assert [a["fetchable"] for a in client.get("/api/accounts").json()] == [True]
    client.delete("/api/me/keys/kraken")
    assert [a["fetchable"] for a in client.get("/api/accounts").json()] == [False]  # no keys
    client.put("/api/me/keys/kraken", json=KRAKEN)
    with database(client).sessions() as session:
        for m in session.scalars(select(Membership).where(Membership.user_id == me.id)):
            m.role = Role.VIEW
        session.commit()
    assert [a["fetchable"] for a in client.get("/api/accounts").json()] == [False]  # a viewer


def test_odd_stored_data_and_jobs_fail_cleanly(
    client: TestClient, me: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.api.routes import fetches
    from tik.db.enums import JobKind, JobStatus
    from tik.db.models import Job

    client.put("/api/me/keys/kraken", json=KRAKEN)
    settings = get_settings()
    with database(client).sessions() as session:
        row = session.scalars(select(UserSecret)).one()
        row.ciphertext = Fernet(settings.encryption_key.encode()).encrypt(b"[1]").decode()  # type: ignore[union-attr]
        session.commit()
        with pytest.raises(user_keys.KeysUnreadable):  # decrypts, but isn't the key set
            user_keys.load(session, settings, me.id, "kraken")
    seen = fake_fetch(monkeypatch)
    portfolio = client.get("/api/portfolios").json()[0]["id"]
    db = database(client)
    with db.sessions() as session:
        job = Job(
            kind=JobKind.FETCH_KRAKEN,
            status=JobStatus.PENDING,
            created_at=datetime.now(UTC),
            result_json={"portfolio_id": portfolio, "stored_keys": True},  # no user at all
        )
        session.add(job)
        session.commit()
        job_id = job.id
    fetches.run_fetch(db, settings, job_id, "kraken")
    with db.sessions() as session:
        done = session.get_one(Job, job_id)
        assert (
            done.status is JobStatus.FAILED and (done.result_json or {})["code"] == "keys_missing"
        )
    assert seen == []


def test_an_account_is_fetchable_only_by_the_user_whose_keys_fetched_it(
    client: TestClient, me: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two managers of one portfolio: B's keys are never used on the account A connected, by
    the app or by the weekly job; A still fetches it."""
    from tik.api.routes.fetches import scheduled_targets

    seen = fake_fetch(monkeypatch)
    portfolio = client.get("/api/portfolios").json()[0]["id"]
    client.put("/api/me/keys/kraken", json=KRAKEN)
    job = job_of(client, client.post("/api/imports/fetch/kraken"))
    client.post(f"/api/imports/{job['import_id']}/commit", json={})
    with database(client).sessions() as session:
        from tik.db.models import Import

        assert (session.get_one(Import, job["import_id"]).summary_json or {})[
            "fetched_by"
        ] == me.id  # recorded on a hosted fetch
    assert [a["fetchable"] for a in client.get("/api/accounts").json()] == [True]

    other = {"api_key": "BOBKEY", "private_key": base64.b64encode(b"bob-private-bytes").decode()}
    with database(client).sessions() as session:
        b = User(email="b@example.com", name="b", oidc_issuer=GOOGLE_ISSUER, oidc_sub="sub-b")
        session.add(b)
        session.flush()
        session.add(Membership(user_id=b.id, portfolio_id=portfolio, role=Role.MANAGE))
        user_keys.save(session, get_settings(), b, "kraken", other)
        session.commit()
        b_id = b.id
        targets = [(u.id, p, s) for u, p, s in scheduled_targets(session, ALLOWED)]
    assert targets == [(me.id, portfolio, "kraken")]  # not B's keys on A's account

    def identify(session: Any, request: Any = None) -> User:
        found = session.get(User, b_id)
        assert isinstance(found, User)
        return found

    monkeypatch.setattr("tik.api.deps.identify", identify)
    assert [a["fetchable"] for a in client.get("/api/accounts").json()] == [False]
    assert sources(client)["kraken"]["account_id"] is None
    # B without keys of their own: refused (with them it is a first connection, as before).
    client.delete("/api/me/keys/kraken")
    assert client.post("/api/imports/fetch/kraken").json()["code"] == "not_fetchable"
    assert seen == [KRAKEN]  # B's keys never reached the broker


def test_the_weekly_job_saves_a_ready_report_of_a_connected_account(
    client: TestClient, me: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hosted: the first fetch waits for the user; the weekly one that only adds rows is saved,
    and one by another manager's keys never is."""
    from tik.api.routes import fetches
    from tik.db.models import Account, Import
    from tik.ingest.fetch import auto_saves

    fake_fetch(monkeypatch)
    client.put("/api/me/keys/kraken", json=KRAKEN)
    first = job_of(client, client.post("/api/imports/fetch/kraken"))
    assert first["saved"] is False
    client.post(f"/api/imports/{first['import_id']}/commit", json={})

    later = NAME.replace("2025-06-30", "2025-07-31")
    assert later != NAME
    monkeypatch.setattr(
        "tik.api.routes.fetches.fetch_report",
        lambda source, say=print, keys=None: (later, ms.kraken_csv().encode()),
    )
    db = database(client)

    def weekly() -> tuple[Import, bool]:
        with db.sessions() as session:
            [(user, portfolio_id, source)] = fetches.scheduled_targets(session, ALLOWED)
            job_id = fetches.claim_fetch(session, source, user, portfolio_id)[0].id
        fetches.run_fetch(db, get_settings(), job_id, source)
        with db.sessions() as session:
            job = client.get(f"/api/marketdata/jobs/{job_id}").json()
            return session.get_one(Import, job["import_id"]), job["saved"]

    with db.sessions() as session:
        session.scalars(select(Account)).one().auto_save_fetches = False
        session.commit()
    imp, saved = weekly()
    assert (imp.status.value, saved) == ("staged", False)
    with db.sessions() as session:
        session.scalars(select(Account)).one().auto_save_fetches = True
        session.commit()
        waiting = session.get_one(Import, imp.id)
        assert auto_saves(session, waiting, me.id)
        assert not auto_saves(session, waiting, me.id + 1) and not auto_saves(session, waiting)
    imp, saved = weekly()
    assert (imp.status.value, saved) == ("committed", True)
