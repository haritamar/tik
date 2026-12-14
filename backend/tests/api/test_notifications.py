"""Notifications on an admin's devices when someone waits for approval (old#357): who gets one, what
it says, the switches (old#360), a device that is gone, an address that isn't a push service's, and
what ends one. A hosted app with stand-ins for Google (see test_auth) and for the push services;
nothing is sent."""

from __future__ import annotations

import base64
import http.client
import json
import logging
import threading
from collections.abc import Iterator, Sequence
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik import notify, push
from tik.api.main import create_app
from tik.config import get_settings
from tik.db.enums import NotificationKind
from tik.db.models import AllowedPerson, PushDevice, User

from .test_auth import (  # noqa: F401 (fixtures)
    CSRF,
    EMAIL,
    URL,
    FakeProvider,
    db,
    fake,
    hosted,
)
from .test_people import ADMIN, MANAGER, NEW, Browser
from .test_routes import error

BASE = "/api/notifications"
DEVICE = f"{BASE}/device"
KEY = base64.urlsafe_b64encode(bytes(range(1, 33))).decode()
FCM = "https://fcm.googleapis.com/fcm/send/invented-1:a_b-c"
APPLE = "https://web.push.apple.com/invented-2"


class Phone:
    """A browser's end of a subscription: it reads what was encrypted for it."""

    def __init__(self, address: str) -> None:
        self.address = address
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = b"sixteen bytes ok"

    @property
    def body(self) -> dict[str, str]:
        return {
            "address": self.address,
            "p256dh": push._b64(push._point(self.key.public_key())),
            "auth": push._b64(self.auth),
        }

    def read(self, body: bytes) -> Any:
        salt, size, sender, sealed = body[:16], body[20], body[21:86], body[86:]
        assert size == 65
        point = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender)
        info = b"WebPush: info\0" + push._point(self.key.public_key()) + sender
        shared = self.key.exchange(ec.ECDH(), point)
        secret = push._hkdf(shared, salt=self.auth, info=info, length=32)
        key = push._hkdf(secret, salt=salt, info=b"Content-Encoding: aes128gcm\0", length=16)
        nonce = push._hkdf(secret, salt=salt, info=b"Content-Encoding: nonce\0", length=12)
        plain = AESGCM(key).decrypt(nonce, sealed, None)
        assert plain[-1] == 2
        return json.loads(plain[:-1])


class Services:
    """Stands in for the push services: what was posted, and what they answer."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes, dict[str, str]]] = []
        self.answers: dict[str, int | Exception] = {}
        self.pauses: list[float] = []

    def post(self, address: str, body: bytes, headers: dict[str, str]) -> int:
        self.sent.append((address, body, headers))
        answer = self.answers.get(address, 201)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def addresses(self) -> list[str]:
        return sorted(address for address, _, _ in self.sent)


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> Services:
    s = Services()
    monkeypatch.setattr(push, "post", s.post)
    monkeypatch.setattr(notify, "_pause", s.pauses.append)
    return s


@pytest.fixture
def b(
    hosted: None,  # noqa: F811
    fake: FakeProvider,  # noqa: F811
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Browser]:
    monkeypatch.setenv("TIK_PUSH_KEY", KEY)
    with TestClient(create_app(), headers=CSRF) as client:
        yield Browser(client, fake)


def devices(b: Browser) -> list[tuple[str, str]]:
    with db(b.client).sessions() as s:
        rows = s.execute(
            select(User.email, PushDevice.address)
            .join(User, User.id == PushDevice.user_id)
            .order_by(PushDevice.address)
        )
        return [(email, address) for email, address in rows]


def turn_on(
    b: Browser, *phones: Phone, as_: str = ADMIN, kinds: Sequence[str] = ("approvals",)
) -> None:
    b.enter(as_)
    for phone in phones:
        body = {**phone.body, "kinds": list(kinds)}
        assert b.client.post(DEVICE, json=body).status_code == 204


def test_the_rfcs_own_example() -> None:
    """RFC 8291, section 5 and appendix A. Its keys are published there, so they are no secret: the
    marked line is the only one the secret scan takes for one."""
    raw = int.from_bytes(push._unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big")
    body = push.encrypt(
        b"When I grow up, I want to be a watermelon",
        p256dh="BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
        auth="BTBZMqHH6r4Tts7J_aSIgg",  # gitleaks:allow (the RFC's example)
        sender=ec.derive_private_key(raw, ec.SECP256R1()),
        salt=push._unb64("DGv6ra1nlYgDCS1FRnbzlw"),
    )
    assert push._b64(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
        "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
        "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
    )


def test_a_request_is_told_to_the_admins_devices(b: Browser, services: Services) -> None:
    phone, laptop = Phone(APPLE), Phone(FCM)
    turn_on(b, phone, laptop)
    assert b.client.patch("/api/me", json={"locale": "en"}).status_code == 200
    public = b.client.get(BASE).json()["public_key"]
    b.enter(MANAGER)
    b.invite(b.portfolio("Secret name"), NEW)

    assert services.addresses() == [FCM, APPLE]
    for address, body, headers in services.sent:
        # A code and a language: no email, name or portfolio.
        device = phone if address == APPLE else laptop
        assert device.read(body) == {"code": "approval_waiting", "lang": "en"}
        assert headers["Content-Encoding"] == "aes128gcm" and int(headers["TTL"]) > 0
        token, sent_key = headers["Authorization"].removeprefix("vapid t=").split(", k=")
        assert sent_key == public
        key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), push._unb64(public))
        host = address.split("/")[2]
        claims = jwt.decode(token, key, algorithms=["ES256"], audience=f"https://{host}")
        assert claims["sub"] == URL  # the site, nobody's email


@pytest.mark.postgres
def test_one_person_waiting_is_told_once(b: Browser, services: Services) -> None:
    turn_on(b, Phone(FCM))
    b.enter(MANAGER)
    one, two = b.portfolio("One"), b.portfolio("Two")
    b.invite(one, NEW)
    b.invite(one, NEW, "view")  # a changed role
    b.invite(two, NEW)
    assert len(services.sent) == 1
    b.invite(one, "another@example.com")
    assert len(services.sent) == 2


def test_nobody_is_told_when_nobody_waits(b: Browser, services: Services) -> None:
    turn_on(b, Phone(FCM))
    b.invite(b.portfolio("Boss's"), NEW)  # an admin's lets them in at once
    b.enter(MANAGER)
    pid = b.portfolio()
    b.invite(pid, "dan@example.com")  # allowed already
    assert services.sent == []
    # The inviter waits as long as for someone new, so the time doesn't tell the two apart.
    b.invite(pid, "another@example.com")
    assert len(services.sent) == 1 and len(services.pauses) == 3
    assert all(0 < p <= notify.HOLD_SECONDS for p in services.pauses)


def test_only_todays_admins_are_told(
    b: Browser, services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn_on(b, Phone(FCM))
    monkeypatch.setenv("TIK_ADMIN_EMAILS", "someone.else@example.com")  # as after an apply
    monkeypatch.setenv("TIK_ALLOWED_EMAILS", f"{EMAIL},{ADMIN}")
    b.client.app.state.auth = get_settings().auth  # type: ignore[attr-defined]
    b.enter(MANAGER)
    b.invite(b.portfolio(), NEW)
    assert services.sent == []
    # No longer an admin, they can still turn it off.
    b.enter(ADMIN)
    assert "approvals" not in b.client.get(BASE).json()["kinds"]
    assert b.client.post(f"{DEVICE}/remove", json={"address": FCM}).status_code == 204
    assert devices(b) == []


def test_a_gone_device_is_forgotten_and_a_failing_one_kept(
    b: Browser, services: Services, caplog: pytest.LogCaptureFixture
) -> None:
    gone, unknown = APPLE + "-gone", APPLE + "-unknown"
    turn_on(b, *(Phone(a) for a in (FCM, APPLE, gone, unknown)))
    services.answers = {FCM: 500, APPLE: OSError(f"no route to {APPLE}"), gone: 410, unknown: 404}
    b.enter(MANAGER)
    pid = b.portfolio()
    with caplog.at_level(logging.DEBUG):
        b.invite(pid, NEW)  # still answers 204
    assert len(services.sent) == 4
    assert devices(b) == [(ADMIN, FCM), (ADMIN, APPLE)]
    assert "500" in caplog.text and "OSError" in caplog.text
    assert "invented" not in caplog.text and NEW not in caplog.text


def test_a_slow_push_service_doesnt_hold_the_invitation(
    b: Browser, services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn_on(b, Phone(FCM))
    release, done = threading.Event(), threading.Event()

    def slow(*_: Any) -> int:
        release.wait(20)
        done.set()
        return 201

    monkeypatch.setattr(push, "post", slow)
    monkeypatch.setattr(notify, "HOLD_SECONDS", 0.05)
    monkeypatch.setattr(notify, "SEND_SECONDS", 0.05)
    b.enter(MANAGER)
    b.invite(b.portfolio(), NEW)
    assert not done.is_set()
    release.set()
    assert done.wait(20)


def test_sending_gets_its_time_after_a_slow_invitation(b: Browser, services: Services) -> None:
    turn_on(b, Phone(FCM))
    long_ago = push.time.monotonic() - 60  # the request waited for a lock
    for waiting in (True, False):
        notify.after_invitation(
            db(b.client),
            get_settings(),
            portfolio_id=1,
            email=NEW,
            waiting=waiting,
            started=long_ago,
        )
    assert services.addresses() == [FCM]
    assert all(0 < p <= notify.SEND_SECONDS for p in services.pauses) and len(services.pauses) == 2


@pytest.mark.parametrize(
    ("module", "broken"),
    [(notify, "_admin_devices"), (push, "ThreadPoolExecutor"), (push, "private_key")],
)
def test_a_bug_in_sending_never_fails_the_invitation(
    b: Browser, monkeypatch: pytest.MonkeyPatch, module: Any, broken: str
) -> None:
    turn_on(b, Phone(FCM))

    def fail(*_: Any, **__: Any) -> Any:
        raise RuntimeError("invented")

    b.enter(MANAGER)
    pid = b.portfolio()
    monkeypatch.setattr(module, broken, fail)
    b.invite(pid, NEW)
    b.enter(ADMIN)
    assert [r["email"] for r in b.requests()] == [NEW]


@pytest.mark.parametrize(
    "address",
    [
        "http://fcm.googleapis.com/fcm/send/x",
        "https://example.com/x",
        "https://fcm.googleapis.com.example.com/x",
        "https://evilpush.apple.com/x",
        "https://push.apple.com.evil.example/x",
        "https://example.com\\@fcm.googleapis.com/x",
        "https://user@fcm.googleapis.com/x",
        "https://fcm.googleapis.com:8443/x",
        "https://fcm.googleapis.com",
        "https://169.254.169.254/computeMetadata/v1/",
        "https://fcm.googleapis.com/x y",
        "https://fcm.googleapis.com/x\r\nHost: a",
        "https://fcm.googleapis.com/" + "x" * 1000,
    ],
)
def test_only_a_push_services_address_is_taken(b: Browser, address: str) -> None:
    b.enter(ADMIN)
    assert not push.is_push_address(address)
    assert b.client.post(DEVICE, json=Phone(address).body).status_code == 422
    assert devices(b) == []


@pytest.mark.parametrize(
    "address",
    [FCM, APPLE, "https://updates.push.services.mozilla.com/wpush/v2/gAAA",
     "https://wns2-par02p.notify.windows.com/w/?token=BQYA%2bx%3d"],
)  # fmt: skip
def test_the_browsers_push_services(address: str) -> None:
    assert push.is_push_address(address)


def test_a_saved_address_is_checked_again_before_sending(b: Browser, services: Services) -> None:
    phone = Phone(FCM)
    turn_on(b, phone)
    with db(b.client).sessions() as s:
        s.scalars(select(PushDevice)).one().address = "https://example.com/x"
        s.commit()
    b.enter(MANAGER)
    b.invite(b.portfolio(), NEW)
    assert services.sent == []


@pytest.mark.parametrize(
    "bad",
    [{"p256dh": "AAAA"}, {"p256dh": "not base64!"}, {"auth": "AAAA"}, {"auth": "א"}],
)
def test_keys_of_the_wrong_shape_are_refused(b: Browser, bad: dict[str, str]) -> None:
    b.enter(ADMIN)
    resp = b.client.post(DEVICE, json={**Phone(FCM).body, **bad})
    error(resp, 422, "unknown_push_service")
    assert devices(b) == []


@pytest.mark.postgres
def test_turning_it_on_again_and_off(b: Browser) -> None:
    status = lambda: b.client.post(f"{DEVICE}/status", json={"address": FCM}).json()  # noqa: E731
    on, off = {"on": True, "kinds": ["approvals"]}, {"on": False, "kinds": []}
    b.enter(ADMIN)
    assert status() == off
    turn_on(b, Phone(FCM), Phone(FCM))  # the same browser twice is one device
    assert devices(b) == [(ADMIN, FCM)] and status() == on
    b.enter(MANAGER)  # someone else neither sees nor removes it
    assert status() == off
    assert b.client.post(f"{DEVICE}/remove", json={"address": FCM}).status_code == 204
    b.enter(ADMIN)
    assert status() == on
    assert b.client.post(f"{DEVICE}/remove", json={"address": FCM}).status_code == 204
    assert devices(b) == [] and status() == off


@pytest.mark.postgres
def test_a_browser_is_the_last_ones_who_turned_it_on(b: Browser) -> None:
    b.enter(MANAGER)
    with db(b.client).sessions() as s:
        manager = s.scalars(select(User).where(User.email == MANAGER)).one()
        push.add_device(s, manager, **Phone(FCM).body, kinds=[NotificationKind.INVITATIONS])
        s.commit()
    turn_on(b, Phone(FCM))
    assert devices(b) == [(ADMIN, FCM)]


def test_signing_out_everywhere_and_being_removed_end_them(b: Browser) -> None:
    turn_on(b, Phone(FCM))
    with db(b.client).sessions() as s:
        s.add(AllowedPerson(email=NEW, created_at=push.datetime.now(push.UTC)))
        s.commit()
    turn_on(b, Phone(APPLE), as_=NEW, kinds=["invitations"])
    b.enter(ADMIN)
    assert devices(b) == [(ADMIN, FCM), (NEW, APPLE)]
    assert b.client.delete(f"/api/people/{b.people()[NEW]['id']}").status_code == 204
    assert devices(b) == [(ADMIN, FCM)]
    assert b.client.post("/api/auth/logout-all").status_code == 204
    assert devices(b) == []


def test_who_may_ask(b: Browser) -> None:
    b.client.cookies.clear()
    error(b.client.get(BASE), 401, "signed_out")
    error(b.client.post(f"{DEVICE}/status", json={"address": FCM}), 401, "signed_out")
    b.enter(ADMIN)
    anyones = ["report_due", "questions", "files_waiting", "invitations"]
    every = [*anyones, "approvals", "updates_failing"]
    assert b.client.get(BASE).json()["kinds"] == every
    b.enter(MANAGER)
    assert b.client.get(BASE).json()["kinds"] == anyones
    # A page from before the kinds sends none, and means approvals.
    error(b.client.post(DEVICE, json=Phone(FCM).body), 403, "admin_only")
    for admins in ("approvals", "updates_failing"):
        body = {**Phone(FCM).body, "kinds": ["invitations", admins]}
        error(b.client.post(DEVICE, json=body), 403, "admin_only")
    assert b.client.post(DEVICE, json={**Phone(FCM).body, "kinds": []}).status_code == 422
    assert devices(b) == []


def test_each_kind_has_its_own_switch(b: Browser) -> None:
    def switch(kind: str, on: bool) -> Any:
        return b.client.post(f"{DEVICE}/kind", json={"address": FCM, "kind": kind, "on": on})

    def kinds() -> list[str]:
        found: list[str] = b.client.post(f"{DEVICE}/status", json={"address": FCM}).json()["kinds"]
        return found

    def since() -> Any:
        with db(b.client).sessions() as s:
            return s.scalars(select(PushDevice.report_due_since)).one()

    b.enter(ADMIN)
    error(switch("report_due", True), 404, "device_not_found")
    assert b.client.post(DEVICE, json=Phone(FCM).body).status_code == 204
    assert kinds() == ["approvals"]
    for kind in ("updates_failing", "files_waiting", "report_due", "questions", "invitations"):
        assert switch(kind, True).status_code == 204
    assert kinds() == b.client.get(BASE).json()["kinds"]
    before = since()
    assert switch("report_due", True).status_code == 204 and since() == before  # on already
    for kind in ("approvals", "report_due", "questions"):
        assert switch(kind, False).status_code == 204
    assert kinds() == ["files_waiting", "invitations", "updates_failing"]
    b.enter(MANAGER)  # not theirs
    error(switch("invitations", False), 404, "device_not_found")
    error(switch("approvals", True), 403, "admin_only")


def test_an_admin_who_turned_approvals_off_isnt_told(b: Browser, services: Services) -> None:
    turn_on(b, Phone(FCM), kinds=["report_due", "invitations", "updates_failing"])
    b.enter(MANAGER)
    b.invite(b.portfolio(), NEW)
    assert services.sent == []


@pytest.mark.parametrize("key", ["", "c2hvcnQ", "not base64 at all!", "_" * 43])
def test_without_a_usable_key_there_are_none(
    b: Browser, services: Services, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    turn_on(b, Phone(FCM))
    monkeypatch.setenv("TIK_PUSH_KEY", key)
    assert b.client.get(BASE).json()["public_key"] is None
    error(b.client.post(DEVICE, json=Phone(APPLE).body), 409, "notifications_off")
    b.enter(MANAGER)
    b.invite(b.portfolio(), NEW)
    assert services.sent == []


def test_not_on_a_local_install() -> None:
    with TestClient(create_app()) as client:
        error(client.get(BASE), 404, "not_found")
        error(client.post(f"{DEVICE}/remove", json={"address": FCM}), 404, "not_found")


def test_the_key_is_never_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_PUSH_KEY", KEY)
    assert get_settings().push_key == KEY and KEY not in repr(get_settings())


@pytest.mark.parametrize("fails", [False, True])
def test_posting_to_a_push_service(monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    calls: list[Any] = []

    class Connection:
        def __init__(self, host: str, **kw: Any) -> None:
            calls.append(host)
            assert kw["timeout"] == push.TIMEOUT and kw["context"].check_hostname

        def request(self, *args: Any) -> None:
            calls.append(args)
            if fails:
                raise OSError

        def getresponse(self) -> Any:
            return type("Answer", (), {"status": 302})()  # answered as it is, never followed

        def close(self) -> None:
            calls.append("closed")

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    if fails:
        with pytest.raises(OSError):
            push.post(FCM, b"x", {"TTL": "1"})
    else:
        assert push.post(FCM, b"x", {"TTL": "1"}) == 302
    path = FCM.removeprefix("https://fcm.googleapis.com")
    assert calls == ["fcm.googleapis.com", ("POST", path, b"x", {"TTL": "1"}), "closed"]
