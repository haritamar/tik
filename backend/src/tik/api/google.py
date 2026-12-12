"""Google's OpenID Connect authorization code flow with PKCE, the parts that talk to Google or
check what it sent. Only the sign-in uses the network here (never market data's rules).

Nothing here logs a token, a code or an email: a failure is a `SignInError` with a stable code."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

import certifi
import jwt
from jwt import PyJWK

from tik.config import AuthConfig

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
TIMEOUT = 15  # seconds; a request through Firebase Hosting has 60 for everything
CLOCK_LEEWAY = 60  # seconds of clock difference allowed on exp and iat
DEFAULT_KEY_LIFETIME = 3600  # seconds, when Google's answer names no cache lifetime


class SignInError(Exception):
    """A sign-in that can't go on. `code` is what the sign-in page words."""

    def __init__(self, code: str = "sign_in_failed") -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Identity:
    sub: str
    email: str
    name: str


def new_pkce() -> tuple[str, str]:
    """A PKCE verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def authorization_url(config: AuthConfig, *, state: str, nonce: str, challenge: str) -> str:
    query = {
        "client_id": config.client_id,
        "redirect_uri": config.redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(query)}"


def _open(request: urllib.request.Request) -> Any:
    # certifi's CA bundle, like the market data fetches: some system stores lack a root.
    context = ssl.create_default_context(cafile=certifi.where())
    return urllib.request.urlopen(request, timeout=TIMEOUT, context=context)


def post_form(url: str, data: dict[str, str]) -> dict[str, Any]:
    """POST a form, answer its JSON. Replaced in tests."""
    request = urllib.request.Request(
        url, data=urllib.parse.urlencode(data).encode(), headers={"User-Agent": "tik"}
    )
    try:
        with _open(request) as response:
            body = json.load(response)
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        log.warning("google token request failed: %s", type(e).__name__)
        raise SignInError from None
    if not isinstance(body, dict):
        raise SignInError
    return body


def get_json(url: str) -> tuple[dict[str, Any], int]:
    """GET JSON, with how long the HTTP cache headers let it be kept. Replaced in tests."""
    request = urllib.request.Request(url, headers={"User-Agent": "tik"})
    try:
        with _open(request) as response:
            body = json.load(response)
            control = response.headers.get("Cache-Control", "")
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        log.warning("google keys request failed: %s", type(e).__name__)
        raise SignInError from None
    match = re.search(r"max-age=(\d+)", control)
    return body, int(match.group(1)) if match else DEFAULT_KEY_LIFETIME


_keys: tuple[list[dict[str, Any]], float] | None = None


def reset_key_cache() -> None:
    global _keys
    _keys = None


def _signing_keys(*, refresh: bool = False) -> list[dict[str, Any]]:
    """Google's current signing keys, kept in memory for the HTTP cache lifetime they came with."""
    global _keys
    now = time.monotonic()
    if refresh or _keys is None or _keys[1] <= now:
        body, lifetime = get_json(JWKS_URL)
        keys = body.get("keys")
        if not isinstance(keys, list):
            raise SignInError
        _keys = (keys, now + lifetime)
    return _keys[0]


def exchange_code(config: AuthConfig, *, code: str, verifier: str) -> str:
    """Trade the authorization code for Google's ID token."""
    body = post_form(
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "redirect_uri": config.redirect_uri,
            "code_verifier": verifier,
        },
    )
    token = body.get("id_token")
    if not isinstance(token, str):
        raise SignInError
    return token


def verify_id_token(config: AuthConfig, token: str, *, nonce: str) -> Identity:
    """Check the ID token's signature (against Google's keys), issuer, audience, expiry, nonce and
    verified email; answer who it is."""
    try:
        kid = jwt.get_unverified_header(token).get("kid")
        key = _key(kid)
        if key is None:  # a key Google rotated in since the cache was filled
            key = _key(kid, refresh=True)
        if key is None:
            raise SignInError
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            audience=config.client_id,
            leeway=CLOCK_LEEWAY,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except jwt.PyJWTError:
        raise SignInError from None
    if claims["iss"] not in ISSUERS:
        raise SignInError
    if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        raise SignInError
    verified = claims.get("email_verified")
    email = claims.get("email")
    if verified not in (True, "true") or not isinstance(email, str) or not email:
        raise SignInError("email_not_verified")
    name = claims.get("name")
    return Identity(
        sub=str(claims["sub"]),
        email=email.strip().lower(),
        name=name if isinstance(name, str) else "",
    )


def _key(kid: object, *, refresh: bool = False) -> PyJWK | None:
    for jwk in _signing_keys(refresh=refresh):
        if jwk.get("kid") == kid:
            try:
                return PyJWK(jwk)
            except jwt.PyJWTError:
                raise SignInError from None
    return None
