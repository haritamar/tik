"""Reading an assistant's document (`tik.connector.clients`): which addresses tik asks, and what it
takes from the answer. The server is one on this computer, with a certificate made here."""

from __future__ import annotations

import contextlib
import json
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from tik.connector import clients
from tik.connector.clients import DocumentError

HOST = "assistant.example"
ADDRESS = f"https://{HOST}/client.json?v=1"
DOCUMENT = {
    "client_id": ADDRESS,
    "client_name": "Helper",
    "redirect_uris": [f"https://{HOST}/callback"],
}


def certificate(folder: Path, host: str) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.now(UTC)
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert, private = folder / "cert.pem", folder / "key.pem"
    cert.write_bytes(made.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert, private


class Site:
    """An https server that sends `answer` (a slow one: a piece at a time) and keeps what it was
    asked."""

    def __init__(self, folder: Path, host: str = HOST) -> None:
        cert, key = certificate(folder, host)
        self.trust = cert
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert, key)
        self.listening = socket.create_server(("127.0.0.1", 0))
        self.answer = b""
        self.pause = 0.0
        self.asked: list[str] = []
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def say(self, body: Any, *headers: str, status: str = "200 OK") -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        lines = [f"HTTP/1.1 {status}", f"Content-Length: {len(data)}", *headers, "", ""]
        self.answer = "\r\n".join(lines).encode() + data

    def run(self) -> None:
        while True:
            try:
                raw, _ = self.listening.accept()
            except OSError:
                return
            with contextlib.suppress(OSError), self.context.wrap_socket(raw, True) as tls:
                self.asked.append(tls.recv(65536).decode())
                if not self.pause:
                    tls.sendall(self.answer)
                    continue
                for i in range(len(self.answer)):
                    tls.sendall(self.answer[i : i + 1])
                    time.sleep(self.pause)

    def close(self) -> None:
        # `close` alone leaves `accept` waiting on Linux.
        with contextlib.suppress(OSError):
            self.listening.shutdown(socket.SHUT_RDWR)
        self.listening.close()
        self.thread.join(5)


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    found = Site(tmp_path)
    found.say(DOCUMENT, "Cache-Control: public, max-age=600")
    port = found.listening.getsockname()[1]
    monkeypatch.setattr(clients, "look_up", lambda _host: ["93.184.216.34"])
    monkeypatch.setattr(
        clients,
        "connect",
        lambda _a, seconds: socket.create_connection(("127.0.0.1", port), seconds),
    )
    monkeypatch.setattr(
        clients, "tls_context", lambda: ssl.create_default_context(cafile=str(found.trust))
    )
    yield found
    found.close()


def test_a_document_is_read(site: Site) -> None:
    found = clients.read(ADDRESS)
    assert (found.address, found.name, found.max_age) == (ADDRESS, "Helper", 600)
    assert found.redirect_uris == [f"https://{HOST}/callback"]
    [asked] = site.asked
    assert asked.startswith("GET /client.json?v=1 HTTP/1.1\r\n") and f"Host: {HOST}\r\n" in asked


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.8", "127.0.0.1", "169.254.169.254", "192.168.1.1", "172.16.0.1", "100.64.0.1",
        "0.0.0.0", "224.0.0.1", "240.0.0.1", "::1", "::", "fe80::1", "fc00::1", "ff02::1",
        "::ffff:10.0.0.8", "::ffff:93.184.216.34", "64:ff9b::a00:8", "2002:a00:8::1",
        "2001:0:a00:8::1", "2001:db8::1",
    ],
)  # fmt: skip
def test_a_private_address_is_never_asked(
    site: Site, monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    assert not clients.is_public(address)
    # One that is private is enough, wherever it is in the list.
    monkeypatch.setattr(clients, "look_up", lambda _host: ["93.184.216.34", address])
    with pytest.raises(DocumentError, match="public"):
        clients.read(ADDRESS)
    assert site.asked == []


def test_public_addresses_are_public() -> None:
    assert clients.is_public("93.184.216.34") and clients.is_public("2606:2800:220:1::1946")


def test_the_address_checked_is_the_one_connected_to(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name that points elsewhere the second time is looked up once."""
    lookups, connected = [], []
    real = clients.connect

    def look_up(host: str) -> list[str]:
        lookups.append(host)
        return ["93.184.216.34", "93.184.216.35"] if len(lookups) == 1 else ["127.0.0.1"]

    def connect(address: str, seconds: float) -> socket.socket:
        connected.append(address)
        if len(connected) == 1:
            raise ConnectionRefusedError
        return real(address, seconds)

    monkeypatch.setattr(clients, "look_up", look_up)
    monkeypatch.setattr(clients, "connect", connect)
    assert clients.read(ADDRESS).name == "Helper"
    assert lookups == [HOST] and connected == ["93.184.216.34", "93.184.216.35"]


@pytest.mark.parametrize("status", ["301 Moved", "302 Found", "307 Temporary Redirect"])
def test_a_redirect_is_not_followed(site: Site, status: str) -> None:
    site.say(DOCUMENT, f"Location: https://{HOST}/other.json", status=status)
    with pytest.raises(DocumentError, match=status[:3]):
        clients.read(ADDRESS)
    assert len(site.asked) == 1


def test_the_size_is_limited(site: Site) -> None:
    site.say({**DOCUMENT, "more": "x" * clients.MAX_BYTES})
    with pytest.raises(DocumentError, match="long"):
        clients.read(ADDRESS)


def test_a_slow_answer_is_cut_off(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each byte comes in time; the whole doesn't."""
    monkeypatch.setattr(clients, "TIMEOUT", 0.5)
    site.pause = 0.05
    start = time.monotonic()
    with pytest.raises(DocumentError):
        clients.read(ADDRESS)
    assert time.monotonic() - start < 3


def test_a_slow_lookup_is_given_up_on(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    done = threading.Event()
    monkeypatch.setattr(clients, "TIMEOUT", 0.1)
    monkeypatch.setattr(clients, "look_up", lambda _host: [str(done.wait(5))])
    with pytest.raises(DocumentError, match="found"):
        clients.read(ADDRESS)
    done.set()


def test_a_host_that_isnt_found_or_doesnt_answer(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: Any) -> Any:
        raise ConnectionRefusedError

    monkeypatch.setattr(clients, "connect", refuse)
    with pytest.raises(DocumentError, match="no connection"):
        clients.read(ADDRESS)

    def late(*_: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(clients, "connect", late)
    with pytest.raises(DocumentError, match="TimeoutError"):
        clients.read(ADDRESS)

    def unknown(_host: str) -> list[str]:
        raise socket.gaierror

    monkeypatch.setattr(clients, "look_up", unknown)
    with pytest.raises(DocumentError, match="found"):
        clients.read(ADDRESS)


def test_another_hosts_certificate_is_refused(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "other"
    folder.mkdir()
    other = Site(folder, "other.example")
    port = other.listening.getsockname()[1]
    monkeypatch.setattr(
        clients,
        "connect",
        lambda _a, seconds: socket.create_connection(("127.0.0.1", port), seconds),
    )
    monkeypatch.setattr(
        clients, "tls_context", lambda: ssl.create_default_context(cafile=str(other.trust))
    )
    with pytest.raises(DocumentError, match="SSL"):
        clients.read(ADDRESS)
    other.close()


@pytest.mark.parametrize(
    "address",
    [
        f"http://{HOST}/client.json", f"https://{HOST}:8443/client.json", f"https://{HOST}",
        f"https://{HOST}/", f"https://me@{HOST}/client.json", f"https://{HOST}/client.json#a",
        f"https://{HOST}/a/../client.json", "https://10.0.0.8/client.json",
        "https://[::1]/client.json", "https://localhost/client.json", "https://2130706433/c.json",
        f"https://{HOST}\\@evil.example/c.json", f"https://{HOST}/a b", "https://דוגמה.example/c",
        f"https://{HOST}:99999/c", "https:///c", "helper", f"https://{HOST}/{'x' * 500}",
        "https://[bad/c",
    ],
)  # fmt: skip
def test_addresses_tik_never_asks(site: Site, address: str) -> None:
    with pytest.raises(DocumentError):
        clients.read(address)
    assert site.asked == []


@pytest.mark.parametrize(
    "change",
    [
        {"client_id": f"https://{HOST}/other.json"},
        {"client_id": None},
        {"redirect_uris": []},
        {"redirect_uris": None},
        {"redirect_uris": [f"https://{HOST}/{i}" for i in range(21)]},
        {"redirect_uris": [1]},
        {"token_endpoint_auth_method": "client_secret_basic"},
        {"token_endpoint_auth_method": "private_key_jwt"},
        {"token_endpoint_auth_methods_supported": ["private_key_jwt"]},
    ],
)
def test_a_document_that_isnt_this_public_clients(site: Site, change: dict[str, Any]) -> None:
    site.say({**DOCUMENT, **change})
    with pytest.raises(DocumentError):
        clients.read(ADDRESS)


@pytest.mark.parametrize("body", [b"<html>", b"[]", b"[" * 5000, b"\xff\xfe"])
def test_an_answer_that_isnt_a_document(site: Site, body: bytes) -> None:
    site.say(body)
    with pytest.raises(DocumentError):
        clients.read(ADDRESS)


def test_a_client_that_can_also_sign_is_taken_as_a_public_one(site: Site) -> None:
    """As ChatGPT's document is: it lists both, and names the stronger one for older servers."""
    site.say(
        {
            **DOCUMENT,
            "token_endpoint_auth_method": "private_key_jwt",
            "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
        }
    )
    assert clients.read(ADDRESS).name == "Helper"


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("  Two\n words ", "Two words"),
        ("Help\u202eer\u200b", "Help er"),
        ("x" * 200, "x" * 100),
        ("", HOST),
        (None, HOST),
        ("\x00", HOST),
        ("עוזר", "עוזר"),
    ],
)
def test_the_name_is_one_plain_line(name: str | None, shown: str) -> None:
    assert clients.check_document(ADDRESS, {**DOCUMENT, "client_name": name})[0] == shown


@pytest.mark.parametrize(
    ("control", "seconds"),
    [
        ("", 0), ("max-age=60", 60), ("public, Max-Age=60, immutable", 60), ("no-store", 0),
        ("no-cache, max-age=60", 0), ("max-age=99999999", 24 * 3600), ("max-age=soon", 0),
        ("s-maxage=60", 0),
    ],
)  # fmt: skip
def test_how_long_it_is_kept(control: str, seconds: int) -> None:
    assert clients._max_age(control) == seconds


@pytest.mark.parametrize(
    ("listed", "asked", "same"),
    [
        ("https://a.example/cb", "https://a.example/cb", True),
        ("https://a.example/cb", "https://a.example:8443/cb", False),
        ("https://a.example/cb", "https://a.example/cb?x", False),
        ("http://localhost/cb", "http://localhost:5000/cb", True),
        ("http://127.0.0.1:1/cb?a", "http://127.0.0.1:2/cb?a", True),
        ("http://[::1]/cb", "http://[::1]:2/cb", True),
        ("http://localhost/cb", "http://localhost:5000/cb?x", False),
        ("http://localhost/cb", "http://127.0.0.1:5000/cb", False),
        ("http://localhost/cb", "http://localhost:80@evil.example/cb", False),
        ("http://localhost/cb", "https://localhost/cb", False),
        ("http://a.example/cb", "http://a.example:81/cb", False),
    ],
)
def test_only_the_port_may_differ_and_only_on_this_computer(
    listed: str, asked: str, same: bool
) -> None:
    assert clients.same_redirect(listed, asked) is same


def test_the_lookup_gives_each_address_once(monkeypatch: pytest.MonkeyPatch) -> None:
    six, four = socket.AF_INET6, socket.AF_INET
    found = [(six, 1, 6, "", ("2606::1", 443, 0, 0)), (four, 1, 6, "", ("93.184.216.34", 443)),
             (four, 1, 6, "", ("93.184.216.34", 443))]  # fmt: skip
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: found)
    assert clients.look_up(HOST) == ["93.184.216.34", "2606::1"]


def test_the_real_context_checks_certificates() -> None:
    context = clients.tls_context()
    assert context.check_hostname and context.verify_mode is ssl.CERT_REQUIRED


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai%2eevil.example/cb", "https://127.1/cb", "https://10.0.0.1/cb",
        "https://2130706433/cb", "https://a_b.example/cb", "https://intranet/cb",
        f"https://{'a.' * 150}example/cb",
    ],
)  # fmt: skip
def test_a_redirect_host_is_one_the_person_can_judge(uri: str) -> None:
    with pytest.raises(DocumentError, match="host"):
        clients.check_redirect(uri)
