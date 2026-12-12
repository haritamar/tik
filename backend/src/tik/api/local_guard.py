"""The local mode's guard against other websites using the app through the user's browser.

A local install has no sign-in, so any page the user has open could otherwise talk to it: send
a change (CORS stops a page reading the answer, not sending the request), or re-point its own name
at 127.0.0.1 (DNS rebinding) and read everything. Two checks, both before anything else runs (no
body is read and no database opens for a refused request):

- Host, on every request: only the loopback names (`127.0.0.1`, `localhost`, `[::1]`, any port or
  none) and the names the user listed in `TIK_ALLOWED_HOSTS`.
- Change (POST, PUT, PATCH, DELETE under /api): the `X-Tik-Csrf: 1` header, which another site
  cannot send without a CORS preflight (the app answers none), and an `Origin`, if the browser
  sent one, that is the app's own: http or https plus exactly the (already checked) Host.

A pure ASGI middleware, installed outermost, so no other middleware answers first (OPTIONS
included). Hosted (Google sign-in) mode has its own check in `tik.api.main`.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from typing import Any

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

CSRF_HEADER = "x-tik-csrf"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})

# A host name or IPv4 address (no trailing dot, no empty label) or `[::1]`, then an optional port.
_NAME = r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*"
_HOST = re.compile(rf"(?P<host>{_NAME}|\[::1\])(?::(?P<port>[0-9]{{1,5}}))?", re.IGNORECASE)
_ORIGIN = re.compile(r"(?P<scheme>https?)://(?P<authority>[^/?#@\s]+)", re.IGNORECASE)


def valid_host_name(name: str) -> bool:
    """Whether `name` may be listed in `TIK_ALLOWED_HOSTS`: a plain host name or IPv4 address."""
    return re.fullmatch(_NAME, name, re.IGNORECASE) is not None


def _host_of(authority: str) -> str | None:
    """The lowercase host name of a `Host`-style authority, or None when it isn't well formed."""
    found = _HOST.fullmatch(authority)
    if found is None:
        return None
    if found["port"] is not None and not 0 < int(found["port"]) < 65536:
        return None
    return found["host"].lower()


def host_allowed(authority: str | None, extra: Iterable[str] = ()) -> bool:
    host = _host_of(authority) if authority is not None else None
    return host is not None and (host in LOOPBACK_HOSTS or host in extra)


def origin_is_own(origin: str, authority: str) -> bool:
    """`origin` is http(s) plus exactly the request's own (checked) Host."""
    found = _ORIGIN.fullmatch(origin)
    return found is not None and found["authority"].lower() == authority.lower()


class LocalGuard:
    def __init__(self, app: ASGIApp, allowed_hosts: Iterable[str] = ()) -> None:
        self.app = app
        self.extra = frozenset(h.lower() for h in allowed_hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        refusal = self._refusal(scope)
        if refusal is None:
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        else:
            body = b'{"code":"%s","message":"%s","details":{}}' % (
                refusal[0].encode(),
                refusal[1].encode(),
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})

    def _refusal(self, scope: Scope) -> tuple[str, str] | None:
        """(code, message) when the request is refused, else None."""
        headers: list[tuple[bytes, bytes]] = scope["headers"]

        def values(name: bytes) -> list[str]:
            return [v.decode("latin-1") for k, v in headers if k.lower() == name]

        hosts = values(b"host")
        if len(hosts) != 1 or not host_allowed(hosts[0], self.extra):
            return "host_not_allowed", "this address isn't one the app answers to"
        origins = values(b"origin")
        bad_origin = len(origins) > 1 or (bool(origins) and not origin_is_own(origins[0], hosts[0]))
        if scope["type"] == "websocket":  # a page's socket carries its Origin: it must be ours
            return ("csrf", "this request didn't come from the app") if bad_origin else None
        if scope["method"] not in UNSAFE_METHODS:
            return None
        path = scope["path"]
        if not (path == "/api" or path.startswith("/api/")):
            return None
        if values(CSRF_HEADER.encode()) != ["1"] or bad_origin:
            return "csrf", "this request didn't come from the app"
        return None
