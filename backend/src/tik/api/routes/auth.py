"""Sign in with the OpenID Connect provider (hosted), sign out, and who is signed in.

`/auth/login` sends the browser to the provider; `/auth/callback` is where it sends it back (the
redirect URI registered with the OAuth client). Locally there is no sign-in: the built-in user
is always signed in, and these two routes and `/auth/logout-all` answer 404."""

from __future__ import annotations

import logging
import secrets
import time
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import RedirectResponse

from tik import access, connections, people, push
from tik.api import oidc, session
from tik.api.deps import SettingsDep, UserDep, WritableSessionDep, WritableUserDep
from tik.api.errors import ApiError
from tik.api.routes.me import user_out
from tik.api.schemas import SignInProviderOut, UserOut
from tik.config import AuthConfig
from tik.db.models import User

log = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])

# The longest an assistant may send its request for access to come back to (`tik.api.routes.
# connector`). It waits in the session cookie, which a browser drops above 4 KB.
MAX_NEXT = 2000


def safe_next(target: str | None) -> str:
    """Where to go after signing in: a path on this site, else the home page. A `//host` or
    `/\\host` would leave the site; control characters could split a header."""
    if (
        not target
        or len(target) > MAX_NEXT
        or not target.isascii()  # an address has none, and the cookie writes each as 6 characters
        or not target.startswith("/")
        or target.startswith(("//", "/\\"))
        or "\\" in target
        or any(ord(c) < 32 or ord(c) == 127 for c in target)
    ):
        return "/"
    return target


def _sign_in_config(settings: SettingsDep) -> AuthConfig:
    if not settings.auth.sign_in:
        raise ApiError(404, "not_found", "there is no sign-in on a local install")
    return settings.auth


def _failed(config: AuthConfig, request: Request, code: str) -> RedirectResponse:
    """Back to the sign-in page with the reason. The pending sign-in is dropped; a session that
    was already there stays."""
    response = RedirectResponse(f"/?error={code}#/signin", status_code=303)
    payload = session.read(config, request)
    payload.pop("p", None)
    if payload:
        session.write(response, config, payload)
    else:
        session.clear(response, config)
    return response


@router.get("/login", include_in_schema=False)
def login(request: Request, settings: SettingsDep, next: str | None = None) -> RedirectResponse:
    config = _sign_in_config(settings)
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    verifier, challenge = oidc.new_pkce()
    payload = session.read(config, request)
    payload["p"] = {
        "s": state, "n": nonce, "v": verifier, "x": safe_next(next), "t": int(time.time()),
    }  # fmt: skip
    try:
        target = oidc.authorization_url(config, state=state, nonce=nonce, challenge=challenge)
    except oidc.SignInError as e:  # the provider's discovery document can't be read
        return _failed(config, request, e.code)
    response = RedirectResponse(target, status_code=303)
    session.write(response, config, payload)
    return response


@router.get("/provider", operation_id="getSignInProvider")
def provider(settings: SettingsDep) -> SignInProviderOut:
    """Public: the sign-in and privacy pages name the provider. Null on a local install."""
    return SignInProviderOut(name=settings.auth.provider_name)


@router.get("/callback", include_in_schema=False)
def callback(
    request: Request,
    settings: SettingsDep,
    db: WritableSessionDep,
    code: Annotated[str | None, Query()] = None,
    state: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    config = _sign_in_config(settings)
    pending: Any = session.read(config, request).get("p")
    if error or not code or not state or not isinstance(pending, dict):
        return _failed(config, request, "sign_in_failed")
    stored = str(pending.get("s", ""))
    fresh = time.time() - int(pending.get("t", 0)) <= session.PENDING_AGE
    if not fresh or not oidc.same(stored, state):
        return _failed(config, request, "sign_in_failed")
    try:
        at = oidc.discover(config)
        token = oidc.exchange_code(config, at, code=code, verifier=str(pending.get("v", "")))
        who = oidc.verify_id_token(config, at, token, nonce=str(pending.get("n", "")))
        if not people.is_allowed(db, config, who.email):
            # Nothing is created, and no session is given. The provider has verified the email, so
            # this tells people only about their own address.
            waiting = people.is_waiting(db, config, who.email)
            return _failed(config, request, "waiting_approval" if waiting else "not_invited")
        user = access.sign_in_user(
            db,
            issuer=who.issuer,
            sub=who.sub,
            email=who.email,
            name=who.name,
            stored_allowed=lambda email: people.is_allowed(db, config, email),
            is_admin=config.is_admin,
        )
    except oidc.SignInError as e:
        return _failed(config, request, e.code)
    except access.EmailNotAllowedError:
        db.rollback()
        return _failed(config, request, "not_invited")
    except access.AccountMismatchError:
        log.warning("sign-in refused: the email belongs to another account")
        db.rollback()
        return _failed(config, request, "account_mismatch")
    db.commit()
    response = RedirectResponse(safe_next(str(pending.get("x", "/"))), status_code=303)
    session.sign_in(response, config, user)
    return response


@router.post("/logout", status_code=204, operation_id="signOut")
def logout(settings: SettingsDep) -> Response:
    """Ends this browser's session only."""
    response = Response(status_code=204)
    if settings.auth.sign_in:
        session.clear(response, settings.auth)
    return response


@router.post("/logout-all", status_code=204, operation_id="signOutEverywhere")
def logout_all(settings: SettingsDep, user: WritableUserDep, db: WritableSessionDep) -> Response:
    """Ends every session of the signed-in user, this one included, the notifications on their
    devices and their connected assistants. 404 on a local install."""
    config = _sign_in_config(settings)
    user.session_version = User.session_version + 1  # in SQL, so two at once both count
    push.remove_devices_of(db, user.id)
    connections.end_all(db, user.id)
    db.commit()
    response = Response(status_code=204)
    session.clear(response, config)
    return response


@router.get("/me", operation_id="getAuthMe")
def auth_me(user: UserDep, settings: SettingsDep) -> UserOut:
    """Who is signed in: 401 `signed_out` when nobody is."""
    return user_out(user, settings)
