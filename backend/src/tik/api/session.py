"""The session cookie. Firebase Hosting forwards only a cookie named `__session`, so it carries
both the signed-in user and, for the few minutes of a sign-in, the pending OAuth state.

The payload is signed and timestamped (`TIK_SESSION_KEY`), never encrypted: it holds a user id,
their session version and when they signed in, and the one-time values of a sign-in, nothing about
a portfolio. The sign-in time is kept apart from the signature's, since a payload is signed again
when another sign-in starts or fails: the session still ends `MAX_AGE` after its own sign-in."""

from __future__ import annotations

import time
from typing import Any

from fastapi import Request, Response
from itsdangerous import BadData, URLSafeTimedSerializer

from tik.config import AuthConfig
from tik.db.models import User

COOKIE = "__session"
MAX_AGE = 30 * 24 * 3600  # seconds a session lasts from its sign-in
PENDING_AGE = (
    10 * 60
)  # seconds a sign-in may take, from the redirect to the provider to the callback
SALT = "tik-session"


def _serializer(config: AuthConfig) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(config.session_key, salt=SALT)


def read(config: AuthConfig, request: Request) -> dict[str, Any]:
    """The cookie's payload; empty when it is missing, forged or older than `MAX_AGE`. One whose
    sign-in is older than that keeps only a pending sign-in. A cookie from before the sign-in time
    was kept gets its signature's, which is carried on when the payload is written again."""
    raw = request.cookies.get(COOKIE)
    if not raw:
        return {}
    try:
        payload, signed = _serializer(config).loads(raw, max_age=MAX_AGE, return_timestamp=True)
    except BadData:
        return {}
    if not isinstance(payload, dict):
        return {}
    if "u" in payload:
        since = payload.setdefault("i", int(signed.timestamp()))
        if type(since) is not int or time.time() - since > MAX_AGE:
            return {"p": payload["p"]} if "p" in payload else {}
    return payload


def signed_in(config: AuthConfig, request: Request) -> tuple[int, int] | None:
    """The cookie's user id and session version, which the caller compares with the user's. A
    cookie from before there were versions has none: it is version 0, the column's default."""
    payload = read(config, request)
    uid, version = payload.get("u"), payload.get("v", 0)
    # `type`, not isinstance: a bool is an int too.
    return (uid, version) if type(uid) is int and type(version) is int else None


def sign_in(response: Response, config: AuthConfig, user: User) -> None:
    write(response, config, {"u": user.id, "v": user.session_version, "i": int(time.time())})


def write(response: Response, config: AuthConfig, payload: dict[str, Any]) -> None:
    response.set_cookie(
        COOKIE,
        _serializer(config).dumps(payload),
        max_age=MAX_AGE,
        path="/",
        secure=config.secure_cookies,
        httponly=True,
        samesite="lax",
    )


def clear(response: Response, config: AuthConfig) -> None:
    response.delete_cookie(
        COOKIE, path="/", secure=config.secure_cookies, httponly=True, samesite="lax"
    )
