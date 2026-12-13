"""The session cookie. Firebase Hosting forwards only a cookie named `__session`, so it carries
both the signed-in user and, for the few minutes of a sign-in, the pending OAuth state.

The payload is signed and timestamped (`TIK_SESSION_KEY`), never encrypted: it holds a user id
and their session version, and the one-time values of a sign-in, nothing about a portfolio."""

from __future__ import annotations

from typing import Any

from fastapi import Request, Response
from itsdangerous import BadData, URLSafeTimedSerializer

from tik.config import AuthConfig
from tik.db.models import User

COOKIE = "__session"
MAX_AGE = 30 * 24 * 3600  # seconds a session lasts
PENDING_AGE = (
    10 * 60
)  # seconds a sign-in may take, from the redirect to the provider to the callback
SALT = "tik-session"


def _serializer(config: AuthConfig) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(config.session_key, salt=SALT)


def read(config: AuthConfig, request: Request, *, max_age: int | None = None) -> dict[str, Any]:
    """The cookie's payload; empty when it is missing, forged or older than `max_age`."""
    raw = request.cookies.get(COOKIE)
    if not raw:
        return {}
    try:
        payload = _serializer(config).loads(raw, max_age=MAX_AGE if max_age is None else max_age)
    except BadData:
        return {}
    return payload if isinstance(payload, dict) else {}


def signed_in(config: AuthConfig, request: Request) -> tuple[int, int] | None:
    """The cookie's user id and session version, which the caller compares with the user's. A
    cookie from before there were versions has none: it is version 0, the column's default."""
    payload = read(config, request)
    uid, version = payload.get("u"), payload.get("v", 0)
    # `type`, not isinstance: a bool is an int too.
    return (uid, version) if type(uid) is int and type(version) is int else None


def sign_in(response: Response, config: AuthConfig, user: User) -> None:
    write(response, config, {"u": user.id, "v": user.session_version})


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
