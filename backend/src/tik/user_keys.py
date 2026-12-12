"""Users' API keys for fetching (Kraken, Interactive Brokers), kept per user in the database,
encrypted. Hosted only: locally the keys stay in `.env` (`ingest/fetch.py`).

Each source's fields are one JSON object, encrypted as one Fernet token with `TIK_ENCRYPTION_KEY`
(32 random bytes, URL-safe base64) and stored as `user_secrets.ciphertext`. Nothing here returns,
logs or puts a key in an error message: a failure to decrypt says only that the keys can't be
read (a different encryption key than the one that wrote them, or damaged data).
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.models import User, UserSecret

# The fields each source needs: the request body's names, in the order the form shows them.
FIELDS: dict[str, tuple[str, ...]] = {
    "kraken": ("api_key", "private_key"),
    "ibkr": ("flex_token", "query_id"),
}
MAX_FIELD = 512


class KeysError(Exception):
    """Base of the errors here; the message is safe to show."""


class KeysUnreadable(KeysError):
    """Stored keys can't be decrypted: the app's encryption key isn't the one that wrote them."""


class EncryptionNotConfigured(KeysError):
    """The server has no (valid) `TIK_ENCRYPTION_KEY`, so keys can be neither saved nor read."""


class InvalidKeys(KeysError):
    """A submitted field has the wrong shape; the message never repeats its value."""

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(f"{field}: {reason}")
        self.field = field
        self.reason = reason


def uses_stored_keys(user: User) -> bool:
    """Whether this user's fetch keys are the ones stored for them (a signed-in user hosted),
    not the machine's `.env` (the local user)."""
    return not user.is_local


def _fernet(settings: Settings) -> Fernet:
    if not settings.encryption_key:
        raise EncryptionNotConfigured("this server can't keep keys: no encryption key is set")
    try:
        return Fernet(settings.encryption_key.encode())
    except (ValueError, binascii.Error):
        raise EncryptionNotConfigured(
            "this server can't keep keys: the encryption key is invalid"
        ) from None


def validate(kind: str, values: dict[str, str]) -> dict[str, str]:
    """The fields of a source, trimmed, if they have the right shape (else `InvalidKeys`)."""
    names = FIELDS[kind]
    for name in values:
        if name not in names:
            raise InvalidKeys(name, "isn't used by this source")
    out: dict[str, str] = {}
    for name in names:
        value = values.get(name, "").strip()
        if not value:
            raise InvalidKeys(name, "required")
        if len(value) > MAX_FIELD:
            raise InvalidKeys(name, "too long")
        if re.search(r"\s", value) or not value.isprintable():
            raise InvalidKeys(name, "has spaces or hidden characters")
        out[name] = value
    if kind == "kraken":
        try:
            base64.b64decode(out["private_key"], validate=True)
        except (ValueError, binascii.Error):
            raise InvalidKeys("private_key", "isn't valid base64") from None
    if kind == "ibkr" and not out["query_id"].isdigit():
        raise InvalidKeys("query_id", "must be digits only")
    return out


def _row(session: Session, user_id: int, kind: str) -> UserSecret | None:
    return session.scalar(
        select(UserSecret).where(UserSecret.user_id == user_id, UserSecret.kind == kind)
    )


def save(
    session: Session, settings: Settings, user: User, kind: str, values: dict[str, str]
) -> None:
    """Store (or replace) the user's keys for a source. Doesn't commit."""
    clean = validate(kind, values)
    token = _fernet(settings).encrypt(json.dumps(clean).encode()).decode()
    now = datetime.now(UTC)
    row = _row(session, user.id, kind)
    if row is None:
        session.add(
            UserSecret(user_id=user.id, kind=kind, ciphertext=token, created_at=now, updated_at=now)
        )
    else:
        row.ciphertext, row.updated_at = token, now


def load(session: Session, settings: Settings, user_id: int, kind: str) -> dict[str, str] | None:
    """The user's keys for a source; None when they have none. `KeysUnreadable` when they can't
    be decrypted."""
    row = _row(session, user_id, kind)
    if row is None:
        return None
    try:
        found: Any = json.loads(_fernet(settings).decrypt(row.ciphertext.encode()))
    except (InvalidToken, ValueError):
        raise KeysUnreadable("your saved keys can't be read: add them again in Settings") from None
    if not isinstance(found, dict) or set(found) != set(FIELDS[kind]):
        raise KeysUnreadable("your saved keys can't be read: add them again in Settings")
    return {name: str(found[name]) for name in FIELDS[kind]}


def remove(session: Session, user_id: int, kind: str) -> bool:
    """Delete the user's keys for a source; whether there were any. Doesn't commit."""
    row = _row(session, user_id, kind)
    if row is None:
        return False
    session.delete(row)
    return True


def stored(session: Session, user_id: int) -> dict[str, datetime]:
    """Which sources the user has keys for, and when each was last saved (no key, no decrypting)."""
    rows = session.execute(
        select(UserSecret.kind, UserSecret.updated_at).where(UserSecret.user_id == user_id)
    )
    return {row[0]: row[1] for row in rows}
