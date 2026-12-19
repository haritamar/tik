"""The security headers every answer carries (old#635), in both modes: no other site may frame the
app (clickjacking), the browser may not guess a type, a page that leaves tik says nothing about
where it came from, and a Content-Security-Policy that lets the page run only its own scripts.

One policy for the app and for Firebase Hosting (`firebase.json` holds the same text for the
hosted page; `tests/api/test_security_headers.py` fails when they differ, or when the inline
script in `frontend/index.html` no longer matches its hash). Where each source is needed:

- `default-src 'self'`: the page, its bundles, the manifest and icons are tik's own files.
- `script-src 'self' 'sha256-...'`: the bundles, and the one inline script of `index.html` (the
  theme and language, set before the first paint so neither flashes), allowed by its hash.
  No `'unsafe-inline'`, no `'unsafe-eval'`.
- `style-src 'self' 'unsafe-inline'`: Mantine sets inline styles (style attributes and
  injected rules), and `index.html` has the first screen's own `<style>`.
- `img-src 'self' data: https://tile.openstreetmap.org`: the logo and icons are files; `data:` is
  for an SVG or image a library inlines; the map of a property is OpenStreetMap's tiles (#34).
- `connect-src 'self' https://storage.googleapis.com`: the API is the same origin; a hosted
  upload too big for a request goes with `fetch` PUT straight to a signed Cloud Storage URL
  (`storage.signed_upload_url`, the `storage.googleapis.com` host of any bucket: no bucket is
  named here).
- `worker-src 'self'` and `manifest-src 'self'`: the notifications' service worker (`/sw.js`)
  and the web app manifest.
- `object-src 'none'`, `base-uri 'self'`, `form-action 'self'`: no plugins, no re-pointed
  relative links, no form posting elsewhere. Sign-in is a link to `/api/auth/login`, which
  redirects to the provider: navigations are not limited by `connect-src`.
- `frame-ancestors 'none'` (and `X-Frame-Options: DENY` for older browsers): nobody frames us.

FastAPI's own `/docs` and `/redoc` (local mode only) load their page from a CDN: those two paths
get a looser policy (`DOCS_CSP`) and nothing else does.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from typing import Any

# sha256 of the text of the inline script in frontend/index.html, byte for byte.
INLINE_SCRIPT_HASH = "sha256-NExcz/if0PoVZmYF1VGXZUePf0XVmBvP3s7G/nlgMe4="

_DIRECTIVES = (
    "default-src 'self'",
    f"script-src 'self' '{INLINE_SCRIPT_HASH}'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: https://tile.openstreetmap.org",
    "connect-src 'self' https://storage.googleapis.com",
    "worker-src 'self'",
    "manifest-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
)
CSP = "; ".join(_DIRECTIVES)

# Swagger UI and ReDoc, from the CDN FastAPI points them to, with their own inline script.
DOCS_CSP = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com",
        "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly",
        "font-src 'self' https://fonts.gstatic.com",
        "worker-src 'self' blob:",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)

# The same set in firebase.json (`hosting.headers`), apart from Cache-Control, which is its own.
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
DOCS_PATHS = frozenset({"/docs", "/redoc"})

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


def is_api(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


def headers_for(path: str, *, docs_loose: bool = False) -> list[tuple[bytes, bytes]]:
    """The headers an answer to `path` carries, as ASGI pairs (lowercase names)."""
    policy = DOCS_CSP if docs_loose and path in DOCS_PATHS else CSP
    found = {**SECURITY_HEADERS, "Content-Security-Policy": policy}
    if is_api(path):
        found["Cache-Control"] = "no-store"
    return [(k.lower().encode(), v.encode()) for k, v in found.items()]


def with_headers(
    existing: Iterable[tuple[bytes, bytes]], extra: Iterable[tuple[bytes, bytes]]
) -> list[tuple[bytes, bytes]]:
    """`existing` plus the `extra` ones it doesn't carry: a route's own Cache-Control wins."""
    out = list(existing)
    have = {k.lower() for k, _ in out}
    out.extend((k, v) for k, v in extra if k not in have)
    return out


class SecurityHeaders:
    """A pure ASGI middleware, outermost, so a refusal from any other middleware, an error and a
    static file carry the headers too. `docs_loose`: local mode, where `/docs` and `/redoc` are."""

    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]], *, docs_loose: bool):
        self.app = app
        self.docs_loose = docs_loose

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        extra = headers_for(scope["path"], docs_loose=self.docs_loose)

        async def send_with(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = with_headers(message.get("headers", []), extra)
            await send(message)

        await self.app(scope, receive, send_with)
