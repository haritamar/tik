"""Sending to a person's devices through the browsers' push services (web push, old#357;
docs/plan/13-storage-backup-and-hosting-readiness.md, "Notifications on a device"). Who is told
what, and when, is `tik.notify`.

What is sent is a code, the reader's language and at most the id of the portfolio it is about and
how many things it counts, encrypted for the device; its service worker (`frontend/public/sw.js`)
has the words, and they name nobody.

The protocol, with `cryptography` and PyJWT instead of one more dependency: the message is encrypted
to the device's keys (RFC 8291, one `aes128gcm` record of RFC 8188), and the request is signed
with tik's own key pair (VAPID, RFC 8292), whose private half is `TIK_PUSH_KEY`.

A device's address comes from its browser, so it is only ever used when it is a known push
service's (`is_push_address`), and it is a secret (who has it can try to send): never logged."""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import re
import ssl
import time
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

import certifi
import jwt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from tik.config import AuthConfig, Settings
from tik.db.enums import Locale, NotificationKind
from tik.db.models import PushDevice, User
from tik.db.session import Database

log = logging.getLogger(__name__)

# The push services of the browsers: Chrome (and most others on Android), Safari, Firefox, Edge.
PUSH_HOSTS = frozenset({"fcm.googleapis.com", "updates.push.services.mozilla.com"})
PUSH_DOMAINS = (".push.apple.com", ".notify.windows.com")
MAX_ADDRESS = 1000
# No port, user or escaped host, so no two parsers can disagree on where it leads.
_ADDRESS = re.compile(r"https://([a-z0-9-]+(?:\.[a-z0-9-]+)+)/[A-Za-z0-9._~:/?@!$&'()*+,;=%-]+")

KEEP_SECONDS = 24 * 3600  # how long the push service keeps a message for a device that is off
SIGNED_SECONDS = 12 * 3600  # how long the signed request is valid (at most a day)
TIMEOUT = 10  # seconds per device
MAX_AT_ONCE = 8
GONE = {404, 410}


class InvalidDeviceError(ValueError):
    """What the browser sent isn't a push service's address with its two keys."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", text):
        raise ValueError("not URL-safe base64")
    return base64.urlsafe_b64decode(text.rstrip("=") + "=" * (-len(text.rstrip("=")) % 4))


# ---------------------------------------------------------------------------------------------
# tik's key pair


def private_key(settings: Settings) -> ec.EllipticCurvePrivateKey | None:
    """The key that signs the requests; None when none is set, or it isn't 32 bytes of base64 that
    make a P-256 key (said in the log: a bad key turns notifications off, never the app)."""
    if not settings.auth.sign_in or not settings.push_key:
        return None
    try:
        raw = _unb64(settings.push_key)
        if len(raw) != 32:
            raise ValueError("not 32 bytes")
        return ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())
    except ValueError:
        log.error("TIK_PUSH_KEY is not a valid key: notifications are off")
        return None


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def public_key(settings: Settings) -> str | None:
    """What a browser subscribes with; None when this tik sends no notifications."""
    key = private_key(settings)
    return _b64(_point(key.public_key())) if key else None


# ---------------------------------------------------------------------------------------------
# The devices that turned notifications on


def is_push_address(address: str) -> bool:
    """Whether the address is a known push service's, the only ones the server ever contacts."""
    match = _ADDRESS.fullmatch(address)
    if match is None or len(address) > MAX_ADDRESS:
        return False
    host = match.group(1)
    return host in PUSH_HOSTS or host.endswith(PUSH_DOMAINS)


# When each kind was turned on; approvals are only on or off.
SINCE = {
    NotificationKind.REPORT_DUE: PushDevice.report_due_since,
    NotificationKind.QUESTIONS: PushDevice.questions_since,
    NotificationKind.FILES_WAITING: PushDevice.files_waiting_since,
    NotificationKind.INVITATIONS: PushDevice.invitations_since,
    NotificationKind.UPDATES_FAILING: PushDevice.updates_failing_since,
}


def add_device(
    session: Session,
    user: User,
    *,
    address: str,
    p256dh: str,
    auth: str,
    kinds: Collection[NotificationKind],
) -> None:
    """Send this user's notifications of these kinds (and no others) to the device too. A browser
    that another user had turned them on in is this user's from now on: an address has one user."""
    try:
        point = _unb64(p256dh)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
        if len(point) != 65 or len(_unb64(auth)) != 16 or not is_push_address(address):
            raise InvalidDeviceError
    except ValueError:
        raise InvalidDeviceError from None
    postgres = session.get_bind().dialect.name == "postgresql"
    now = datetime.now(UTC)
    values = {
        "user_id": user.id,
        "p256dh": p256dh,
        "auth": auth,
        "created_at": now,
        "approvals": NotificationKind.APPROVALS in kinds,
        **{column.key: now if kind in kinds else None for kind, column in SINCE.items()},
    }
    session.execute(
        (postgresql_insert if postgres else sqlite_insert)(PushDevice)
        .values(address=address, **values)
        .on_conflict_do_update(index_elements=["address"], set_=values)
    )


def _own_device(session: Session, user: User, address: str) -> PushDevice | None:
    return session.scalar(
        select(PushDevice).where(PushDevice.user_id == user.id, PushDevice.address == address)
    )


def device_kinds(session: Session, user: User, address: str) -> list[NotificationKind] | None:
    """What the user's device is told; None when it isn't theirs, or isn't on."""
    device = _own_device(session, user, address)
    if device is None:
        return None
    return [
        kind
        for kind in NotificationKind
        if (getattr(device, SINCE[kind].key) is not None if kind in SINCE else device.approvals)
    ]


def set_kind(session: Session, user: User, address: str, kind: NotificationKind, on: bool) -> bool:
    """Turn one kind on or off on the user's device; False when it isn't theirs. One that is on
    already keeps its time."""
    device = _own_device(session, user, address)
    if device is None:
        return False
    if kind not in SINCE:
        device.approvals = on
    elif not on or getattr(device, SINCE[kind].key) is None:
        setattr(device, SINCE[kind].key, datetime.now(UTC) if on else None)
    return True


def remove_device(session: Session, user: User, address: str) -> None:
    """Only the user's own: another's is left alone, with the same answer."""
    session.execute(
        delete(PushDevice).where(PushDevice.user_id == user.id, PushDevice.address == address)
    )


def remove_devices_of(session: Session, user_id: int) -> None:
    session.execute(delete(PushDevice).where(PushDevice.user_id == user_id))


# ---------------------------------------------------------------------------------------------
# Sending


@dataclass(frozen=True)
class Device:
    """A row of `push_devices` with its user's language, apart from the database session, the
    portfolio a tap on the notification opens (None: the one last open there), and how many things
    it says wait (only the morning's summary does)."""

    address: str
    p256dh: str
    auth: str
    locale: Locale
    portfolio_id: int | None = None
    count: int | None = None


def _hkdf(secret: bytes, *, salt: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(secret)


def encrypt(
    message: bytes,
    *,
    p256dh: str,
    auth: str,
    sender: ec.EllipticCurvePrivateKey | None = None,
    salt: bytes | None = None,
) -> bytes:
    """The request body only the device can read (RFC 8291). The sender's key pair and the salt
    are new for every message (given only to check the RFC's own example)."""
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    theirs = _unb64(p256dh)
    ours = _point(sender.public_key())
    shared = sender.exchange(
        ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), theirs)
    )
    info = b"WebPush: info\0" + theirs + ours
    secret = _hkdf(shared, salt=_unb64(auth), info=info, length=32)
    key = _hkdf(secret, salt=salt, info=b"Content-Encoding: aes128gcm\0", length=16)
    nonce = _hkdf(secret, salt=salt, info=b"Content-Encoding: nonce\0", length=12)
    # One record: the message, then the mark of the last record.
    sealed = AESGCM(key).encrypt(nonce, message + b"\x02", None)
    return salt + (4096).to_bytes(4, "big") + bytes([len(ours)]) + ours + sealed


def _signature(key: ec.EllipticCurvePrivateKey, address: str, contact: str) -> str:
    """The VAPID header: who sends, for this push service only, for a limited time."""
    claims = {
        "aud": f"https://{urlsplit(address).netloc}",
        "exp": int(time.time()) + SIGNED_SECONDS,
        "sub": contact,  # the site itself: no one's email goes to the push services
    }
    token = jwt.encode(claims, key, algorithm="ES256")
    return f"vapid t={token}, k={_b64(_point(key.public_key()))}"


def post(address: str, body: bytes, headers: dict[str, str]) -> int:
    """POST to a push service, answer the HTTP status. It follows no redirect. Replaced in tests."""
    url = urlsplit(address)
    context = ssl.create_default_context(cafile=certifi.where())
    connection = http.client.HTTPSConnection(url.netloc, timeout=TIMEOUT, context=context)
    try:
        connection.request("POST", address.removeprefix(f"https://{url.netloc}"), body, headers)
        return connection.getresponse().status
    finally:
        connection.close()


def _send(
    key: ec.EllipticCurvePrivateKey, auth: AuthConfig, device: Device, code: str
) -> int | None:
    """Send one message; the push service's status, or None when it wasn't reached."""
    if not is_push_address(device.address):  # saved before the list of hosts changed
        return None
    service = urlsplit(device.address).netloc
    try:
        told: dict[str, str | int] = {"code": code, "lang": device.locale.value}
        if device.portfolio_id is not None:
            told["portfolio"] = device.portfolio_id
        if device.count is not None:
            told["count"] = device.count
        message = json.dumps(told).encode()
        status = post(
            device.address,
            encrypt(message, p256dh=device.p256dh, auth=device.auth),
            {
                "Authorization": _signature(key, device.address, auth.public_url),
                "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream",
                "TTL": str(KEEP_SECONDS),
                "Urgency": "high",
                # A newer one replaces one that still waits for the device.
                "Topic": code,
            },
        )
    except Exception as e:  # never its message: it may carry the address
        log.warning("a notification wasn't sent to %s: %s", service, type(e).__name__)
        return None
    if status >= 300 and status not in GONE:
        log.warning("%s refused a notification: status %s", service, status)
    return status


def deliver(
    db: Database,
    key: ec.EllipticCurvePrivateKey,
    auth: AuthConfig,
    devices: list[Device],
    code: str,
) -> set[str]:
    """Send to every device, and forget those the push service says are gone. The addresses of those
    whose push service took it; never raises."""
    taken: set[str] = set()
    try:
        with ThreadPoolExecutor(max_workers=MAX_AT_ONCE) as pool:
            statuses = list(pool.map(lambda d: _send(key, auth, d, code), devices))
        answers = list(zip(devices, statuses, strict=True))
        taken = {d.address for d, s in answers if s is not None and 200 <= s < 300}
        gone = [d.address for d, s in answers if s in GONE]
        if gone:
            with db.sessions() as session:
                session.execute(delete(PushDevice).where(PushDevice.address.in_(gone)))
                session.commit()
    except Exception as e:
        log.warning("couldn't finish sending notifications: %s", type(e).__name__)
    return taken
