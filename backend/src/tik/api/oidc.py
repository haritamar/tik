"""Sign-in with an OpenID Connect provider (authorization code flow with PKCE): the parts that talk
to the provider or check what it sent. Where it is comes from its discovery document, found under
the issuer (`TIK_OIDC_ISSUER`). Only the sign-in uses the network here (never market data's rules).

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
from http.client import HTTPException
from typing import Any

import certifi
import jwt
from jwt import PyJWK

from tik.config import GOOGLE_ISSUER, AuthConfig, provider_url_ok

log = logging.getLogger(__name__)

DISCOVERY_PATH = "/.well-known/openid-configuration"
# Seconds. A callback makes at most 4 requests (discovery, the token, the keys twice), and Firebase
# Hosting gives it 60 for everything.
TIMEOUT = 10
CLOCK_LEEWAY = 60  # seconds of clock difference allowed on exp and iat
DEFAULT_LIFETIME = 3600  # seconds, when the provider's answer names no cache lifetime
MAX_LIFETIME = 24 * 3600  # seconds, however long the answer says
MAX_SUB = 255  # characters, the most the standard allows (and the column holds)
MAX_NAME = 200
# Public-key signatures only: never `none`, nor HMAC, whose key would be the client secret.
ALGORITHMS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384",
                        "ES512", "EdDSA"})  # fmt: skip


class SignInError(Exception):
    """A sign-in that can't go on. `code` is what the sign-in page words."""

    def __init__(self, code: str = "sign_in_failed") -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Identity:
    """Who signed in: `sub` is unique only together with `issuer`."""

    issuer: str
    sub: str
    email: str
    name: str


@dataclass(frozen=True)
class Provider:
    """What the discovery document says."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    secret_in_form: bool  # the client secret goes in the form, else in an Authorization header
    select_account: bool  # whether the provider takes `prompt=select_account`


def new_pkce() -> tuple[str, str]:
    """A PKCE verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def same(a: str, b: str) -> bool:
    """Compared in constant time; as bytes, since `compare_digest` refuses text beyond ASCII."""
    return secrets.compare_digest(a.encode("utf-8", "replace"), b.encode("utf-8", "replace"))


def authorization_url(config: AuthConfig, *, state: str, nonce: str, challenge: str) -> str:
    provider = discover(config)
    query = {
        "client_id": config.client_id,
        "redirect_uri": config.redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if provider.select_account:
        query["prompt"] = "select_account"
    endpoint = provider.authorization_endpoint
    return f"{endpoint}{'&' if '?' in endpoint else '?'}{urllib.parse.urlencode(query)}"


class _StayOnHttps(urllib.request.HTTPRedirectHandler):
    """Follows a redirect from https only to https: keys read over http could be anyone's."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if req.type == "https" and not newurl.lower().startswith("https://"):
            fp.close()
            raise urllib.error.URLError("a redirect that leaves https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(request: urllib.request.Request) -> Any:
    # certifi's CA bundle, like the market data fetches: some system stores lack a root.
    context = ssl.create_default_context(cafile=certifi.where())
    https = urllib.request.HTTPSHandler(context=context)
    return urllib.request.build_opener(https, _StayOnHttps).open(request, timeout=TIMEOUT)


def post_form(url: str, data: dict[str, str], *, authorization: str | None = None) -> Any:
    """POST a form, answer its JSON. Replaced in tests."""
    request = urllib.request.Request(
        url, data=urllib.parse.urlencode(data).encode(), headers={"User-Agent": "tik"}
    )
    if authorization is not None:
        # Unredirected: it holds the client secret, which no other address may get.
        request.add_unredirected_header("Authorization", authorization)
    try:
        with _open(request) as response:
            return json.load(response)
    except (OSError, HTTPException, ValueError) as e:
        log.warning("sign-in: the token request failed: %s", type(e).__name__)
        raise SignInError from None


def get_json(url: str) -> tuple[Any, int]:
    """GET JSON, with how long the HTTP cache headers let it be kept. Replaced in tests."""
    request = urllib.request.Request(url, headers={"User-Agent": "tik"})
    try:
        with _open(request) as response:
            body = json.load(response)
            control = response.headers.get("Cache-Control", "")
    except (OSError, HTTPException, ValueError) as e:
        log.warning("sign-in: reading the provider's settings failed: %s", type(e).__name__)
        raise SignInError from None
    match = re.search(r"max-age=(\d+)", control)
    return body, int(match.group(1)) if match else DEFAULT_LIFETIME


# Each with the address it was read from and when it goes stale.
_provider: tuple[str, Provider, float] | None = None
_keys: tuple[str, list[dict[str, Any]], float] | None = None


def reset_cache() -> None:
    global _provider, _keys
    _provider = _keys = None


def discover(config: AuthConfig) -> Provider:
    """The provider's discovery document, kept in memory for its HTTP cache lifetime."""
    global _provider
    url = config.issuer.rstrip("/") + DISCOVERY_PATH
    now = time.monotonic()
    if _provider is None or _provider[0] != url or _provider[2] <= now:
        body, lifetime = get_json(url)
        _provider = (url, _read_discovery(config, body), now + min(lifetime, MAX_LIFETIME))
    return _provider[1]


def _read_discovery(config: AuthConfig, body: Any) -> Provider:
    """The document's fields, refused when it isn't this issuer's: its name must be the configured
    one (a final slash aside, which people drop), else one provider could speak for another."""
    if not isinstance(body, dict):
        log.warning("sign-in: the discovery document is not a JSON object")
        raise SignInError
    issuer = body.get("issuer")
    if not isinstance(issuer, str) or issuer.rstrip("/") != config.issuer.rstrip("/"):
        log.warning("sign-in: the discovery document names another issuer than TIK_OIDC_ISSUER")
        raise SignInError

    def endpoint(name: str) -> str:
        url = body.get(name)
        if not isinstance(url, str) or not provider_url_ok(url, like=config.issuer):
            log.warning("sign-in: the discovery document has no usable %s", name)
            raise SignInError
        return url

    # The standard's default, for a document that doesn't say, is the header only.
    methods = body.get("token_endpoint_auth_methods_supported")
    prompts = body.get("prompt_values_supported")
    return Provider(
        issuer=issuer,
        authorization_endpoint=endpoint("authorization_endpoint"),
        token_endpoint=endpoint("token_endpoint"),
        jwks_uri=endpoint("jwks_uri"),
        secret_in_form=isinstance(methods, list) and "client_secret_post" in methods,
        select_account=not isinstance(prompts, list) or "select_account" in prompts,
    )


def _signing_keys(url: str, *, refresh: bool = False) -> list[dict[str, Any]]:
    """The provider's current signing keys, kept in memory like its discovery document."""
    global _keys
    now = time.monotonic()
    if refresh or _keys is None or _keys[0] != url or _keys[2] <= now:
        body, lifetime = get_json(url)
        keys = body.get("keys") if isinstance(body, dict) else None
        if not isinstance(keys, list):
            raise SignInError
        signing = [k for k in keys if isinstance(k, dict) and k.get("use", "sig") == "sig"]
        _keys = (url, signing, now + min(lifetime, MAX_LIFETIME))
    return _keys[1]


def exchange_code(config: AuthConfig, provider: Provider, *, code: str, verifier: str) -> str:
    """Trade the authorization code for the provider's ID token."""
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": config.redirect_uri,
        "code_verifier": verifier,
    }
    authorization = None
    if provider.secret_in_form:
        form |= {"client_id": config.client_id, "client_secret": config.client_secret}
    else:
        # Each part is form-encoded before they are joined (RFC 6749, 2.3.1).
        pair = ":".join(
            urllib.parse.quote_plus(v) for v in (config.client_id, config.client_secret)
        )
        authorization = "Basic " + base64.b64encode(pair.encode()).decode("ascii")
    body = post_form(provider.token_endpoint, form, authorization=authorization)
    token = body.get("id_token") if isinstance(body, dict) else None
    if not isinstance(token, str):
        raise SignInError
    return token


def verify_id_token(config: AuthConfig, provider: Provider, token: str, *, nonce: str) -> Identity:
    """Check the ID token's signature (against the provider's keys), issuer, audience, expiry, nonce
    and verified email; answer who it is."""
    try:
        kid = jwt.get_unverified_header(token).get("kid")
        key = _key(provider, kid)
        if key is None:  # a key the provider rotated in since the cache was filled
            key = _key(provider, kid, refresh=True)
        if key is None or key.algorithm_name not in ALGORITHMS:
            raise SignInError
        claims = jwt.decode(
            token,
            key,
            algorithms=[key.algorithm_name],
            audience=config.client_id,
            leeway=CLOCK_LEEWAY,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except (jwt.PyJWTError, TypeError, ValueError):  # the last two: a value of another type
        raise SignInError from None
    if not _issued_by(provider, claims["iss"]) or not _meant_for(config, claims):
        raise SignInError
    if not same(str(claims.get("nonce", "")), nonce):
        raise SignInError
    sub = str(claims["sub"])
    if not sub or len(sub) > MAX_SUB:
        raise SignInError
    verified = claims.get("email_verified")
    email = claims.get("email")
    if verified not in (True, "true") or not isinstance(email, str) or not email:
        raise SignInError("email_not_verified")
    name = claims.get("name")
    return Identity(
        issuer=provider.issuer,
        sub=sub,
        email=email.strip().lower(),
        name=name[:MAX_NAME] if isinstance(name, str) else "",
    )


def _issued_by(provider: Provider, iss: object) -> bool:
    # Google's tokens may name it without the scheme, which its document doesn't say.
    short = GOOGLE_ISSUER.removeprefix("https://") if provider.issuer == GOOGLE_ISSUER else None
    return iss == provider.issuer or (short is not None and iss == short)


def _meant_for(config: AuthConfig, claims: dict[str, Any]) -> bool:
    """The audience includes this client (PyJWT checked that). A token for several must also say
    it was issued to this one."""
    party = claims.get("azp")
    if party is None:
        return not isinstance(claims["aud"], list) or len(claims["aud"]) == 1
    return bool(party == config.client_id)


def _key(provider: Provider, kid: object, *, refresh: bool = False) -> PyJWK | None:
    keys = _signing_keys(provider.jwks_uri, refresh=refresh)
    if kid is None and len(keys) == 1:  # a token needs to name its key only among several
        return PyJWK(keys[0])
    return next((PyJWK(k) for k in keys if kid is not None and k.get("kid") == kid), None)
