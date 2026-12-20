"""Reading an assistant's Client ID Metadata Document: the only request tik makes to an address a
stranger chose.

So it is made only for a signed-in person, to a public https address on port 443. The host is
looked up once and the address that was checked is the one connected to, so a name can't point
elsewhere in between. No redirect is followed, and the whole takes at most 5 seconds and 10 KB."""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import SplitResult, urlsplit

import certifi

from tik.config import is_loopback

log = logging.getLogger(__name__)

TIMEOUT = 5.0  # seconds, for everything
MAX_BYTES = 10 * 1024
MAX_AGE = 24 * 3600  # seconds a document is kept, however long its headers say
MAX_ADDRESS = 500
MAX_REDIRECT = 1000
MAX_REDIRECTS = 20
MAX_NAME = 100
_HOST = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]"
)
# The IPv6 addresses given out for general use, without those that carry an IPv4 address in them.
_IPV6_PUBLIC = ipaddress.ip_network("2000::/3")
_IPV6_CARRIERS = (ipaddress.ip_network("2002::/16"), ipaddress.ip_network("2001::/32"))


class DocumentError(Exception):
    """The document can't be used. Its text is for the log: a reason, never what was read."""


@dataclass(frozen=True)
class Document:
    address: str
    name: str
    redirect_uris: list[str]
    max_age: int


def _plain(url: str, limit: int) -> SplitResult:
    """The address split, once it is one that every parser reads alike: printable ASCII, no
    backslash, user name or fragment."""
    if len(url) > limit or not re.fullmatch(r"[!-~]+", url) or "\\" in url or "#" in url:
        raise DocumentError("not a plain address")
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        raise DocumentError("not an address") from None
    if not parts.hostname or "@" in parts.netloc:
        raise DocumentError("no host, or a user name")
    return parts


def check_address(url: str) -> SplitResult:
    """Whether a client id is an address tik reads: https on port 443, a host name (never a number),
    and a path."""
    parts = _plain(url, MAX_ADDRESS)
    if parts.scheme != "https" or parts.port not in (None, 443):
        raise DocumentError("not https on port 443")
    if not _HOST.fullmatch(parts.hostname or ""):
        raise DocumentError("not a public host name")
    segments = parts.path.split("/")
    if parts.path in ("", "/") or "." in segments or ".." in segments:
        raise DocumentError("no plain path")
    return parts


def check_redirect(uri: str) -> SplitResult:
    """Whether a person may be sent back there: https, or http on their own computer."""
    parts = _plain(uri, MAX_REDIRECT)
    host = parts.hostname or ""
    if parts.scheme != "https" and not (parts.scheme == "http" and is_loopback(host)):
        raise DocumentError("a redirect address that is neither https nor on this computer")
    # The consent page shows this host for the person to judge, so it is one a browser reads the
    # same way (`a%2eb.example` is another host there, and `127.1` is this computer).
    if not (is_loopback(host) or _HOST.fullmatch(host)):
        raise DocumentError("a redirect address without a plain host name")
    return parts


# Names that no public site has (RFC 2606, 6761, 6762, 8375 and what home routers use).
_PRIVATE_ENDINGS = ("local", "localhost", "internal", "intranet", "lan", "home", "corp", "arpa",
                    "test", "invalid", "onion")  # fmt: skip


def check_link(url: str) -> str:
    """The host of a link a person gives as a source, for another to open: https on a public host
    name, with no user name. tik itself never reads it."""
    before, mark, _ = url.partition("#")
    if len(url) > MAX_ADDRESS or (mark and not re.fullmatch(r"[!-~]+", url)):
        raise DocumentError("not a plain address")
    parts = _plain(before, MAX_ADDRESS)
    host = parts.hostname or ""
    if parts.scheme != "https" or parts.port not in (None, 443):
        raise DocumentError("not https on port 443")
    if not _HOST.fullmatch(host) or host.rpartition(".")[2] in _PRIVATE_ENDINGS:
        raise DocumentError("not a public host name")
    return host


def same_redirect(listed: str, asked: str) -> bool:
    """Whether the address asked for is one the document lists: exactly, but for the port of an http
    one on the person's own computer, which a program there can't know ahead."""
    if listed == asked:
        return True
    try:
        a, b = check_redirect(listed), check_redirect(asked)
    except DocumentError:
        return False
    return a.scheme == b.scheme == "http" and (
        (a.hostname, a.path, a.query) == (b.hostname, b.path, b.query)
    )


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and (
        ip not in _IPV6_PUBLIC or any(ip in carrier for carrier in _IPV6_CARRIERS)
    ):
        return False
    return ip.is_global and not ip.is_multicast


def look_up(host: str) -> list[str]:
    """The host's addresses, IPv4 first. Replaced in tests."""
    found = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ordered = sorted(found, key=lambda f: f[0] != socket.AF_INET)
    return list(dict.fromkeys(str(f[4][0]) for f in ordered))


def _look_up_in_time(host: str, seconds: float) -> list[str]:
    """`look_up`, given up on when it takes too long: the system's own limit can't be set, so it
    goes on in a thread of its own until that."""
    answer: list[list[str]] = []

    def ask() -> None:
        try:
            answer.append(look_up(host))
        except (OSError, UnicodeError):
            answer.append([])

    thread = threading.Thread(target=ask, name="connector-lookup", daemon=True)
    thread.start()
    thread.join(seconds)
    if not answer or not answer[0]:
        raise DocumentError("the host wasn't found")
    return answer[0]


def connect(address: str, seconds: float) -> socket.socket:
    """Replaced in tests."""
    return socket.create_connection((address, 443), timeout=seconds)


def tls_context() -> ssl.SSLContext:
    """Replaced in tests."""
    return ssl.create_default_context(cafile=certifi.where())


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _get(parts: SplitResult) -> tuple[bytes, str]:
    """The document's bytes and its Cache-Control header."""
    deadline = time.monotonic() + TIMEOUT
    host = parts.hostname or ""
    addresses = _look_up_in_time(host, TIMEOUT)
    if not all(is_public(a) for a in addresses):
        raise DocumentError("the host isn't a public one")
    raw: socket.socket | None = None
    for address in addresses:
        try:
            raw = connect(address, _left(deadline))
            break
        except TimeoutError:
            raise
        except OSError:
            continue
    if raw is None:
        raise DocumentError("no connection")
    tls = raw
    try:
        tls = tls_context().wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
        # Each read has the socket's own limit, which a server that sends a byte at a time never
        # meets: this ends the connection when the time is up, whatever it is doing.
        cut = threading.Timer(_left(deadline), _shut, (tls,))
        cut.daemon = True
        cut.start()
        try:
            return _ask(tls, host, parts, deadline)
        finally:
            cut.cancel()
    finally:
        tls.close()


def _ask(tls: ssl.SSLSocket, host: str, parts: SplitResult, deadline: float) -> tuple[bytes, str]:
    tls.do_handshake()
    connection = http.client.HTTPSConnection(host, timeout=TIMEOUT)
    # Given its socket, it never looks the name up again (nor goes through a proxy).
    connection.sock = tls
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    connection.request("GET", target, headers={"User-Agent": "tik", "Accept": "application/json"})
    response = connection.getresponse()
    if response.status != 200:  # a redirect too
        raise DocumentError(f"the answer was {response.status}")
    body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise DocumentError("too long")
    _left(deadline)  # cut off: what was read may be a part
    return body, response.headers.get("Cache-Control", "")


def _shut(tls: socket.socket) -> None:
    with contextlib.suppress(OSError):  # closed already
        socket.socket.shutdown(tls, socket.SHUT_RDWR)


def _max_age(control: str) -> int:
    """How long the headers let the answer be kept: not at all when they don't say."""
    if re.search(r"\bno-(store|cache)\b", control, re.IGNORECASE):
        return 0
    found = re.search(r"\bmax-age=(\d{1,10})", control, re.IGNORECASE)
    return min(int(found.group(1)), MAX_AGE) if found else 0


def _name(value: object, host: str) -> str:
    """The assistant's name on one line, with nothing that hides or turns text round; its host when
    it gives none."""
    if not isinstance(value, str):
        return host
    shown = "".join(c if not unicodedata.category(c).startswith("C") else " " for c in value)
    return " ".join(shown.split())[:MAX_NAME].strip() or host


def check_document(address: str, body: Any) -> tuple[str, list[str]]:
    """The document's name and redirect addresses, once it is this client's own."""
    host = check_address(address).hostname or ""
    if not isinstance(body, dict) or body.get("client_id") != address:
        raise DocumentError("it isn't this client's document")
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= MAX_REDIRECTS:
        raise DocumentError("no redirect addresses, or too many")
    for uri in uris:
        if not isinstance(uri, str):
            raise DocumentError("a redirect address that isn't text")
    # One that signs its requests would be known by that, which tik doesn't check: without `none`
    # among what it takes, treating it as a public client would be weaker than it expects.
    methods = body.get("token_endpoint_auth_methods_supported")
    if not isinstance(methods, list):
        methods = [body.get("token_endpoint_auth_method", "none")]
    if "none" not in methods:
        raise DocumentError("it isn't a public client")
    return _name(body.get("client_name"), host), uris


def read(address: str) -> Document:
    """The client's document, or DocumentError. Replaced in tests."""
    parts = check_address(address)
    try:
        raw, control = _get(parts)
        body = json.loads(raw)
    except (OSError, http.client.HTTPException, ValueError, RecursionError) as e:
        raise DocumentError(type(e).__name__) from None
    name, uris = check_document(address, body)
    return Document(address=address, name=name, redirect_uris=uris, max_age=_max_age(control))
