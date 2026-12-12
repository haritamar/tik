"""The local mode's Host and change checks (old#633): another website can't write to, or read from,
a local install through the user's browser."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from tik.api.local_guard import host_allowed, origin_is_own
from tik.api.main import create_app
from tik.config import ConfigError, get_allowed_hosts
from tik.db.models import Import, StagedTransaction

from .test_routes import database

OWN = "http://localhost"
SYNTHETIC = Path(__file__).parents[1] / "synthetic"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(), base_url=OWN) as c:
        yield c


def raw(client: TestClient, method: str, path: str, headers: dict[str, str], **kw: object):  # type: ignore[no-untyped-def]
    """A request whose headers are exactly `headers` (the client's defaults dropped)."""
    client.headers.clear()
    return client.request(method, path, headers=headers, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "localhost:5173",
        "127.0.0.1",
        "127.0.0.1:8000",
        "[::1]",
        "[::1]:8000",
        "LocalHost:80",
    ],
)
def test_loopback_hosts_are_answered(client: TestClient, host: str) -> None:
    assert raw(client, "GET", "/api/health", {"host": host}).status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        "localhost.evil.example",
        "127.0.0.1.evil.example",
        "localhost.",
        "localhost:",
        "localhost:99999",
        "user@localhost",
        "localhost@evil.example",
        "localhost:80@evil.example",
        "localhost evil",
        "[::2]",
        "::1",
        "",
        "*",
    ],
)
def test_other_hosts_are_refused(client: TestClient, host: str) -> None:
    for method, path in [
        ("GET", "/api/health"),
        ("GET", "/docs"),
        ("GET", "/"),
        ("OPTIONS", "/api/health"),
    ]:
        r = raw(client, method, path, {"host": host})
        assert r.status_code == 403, (host, method, path)
        assert r.json()["code"] == "host_not_allowed"


def test_a_missing_or_repeated_host_is_refused(client: TestClient) -> None:
    from starlette.types import Scope

    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        return {"type": "http.request"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    app = create_app()
    for headers in ([], [(b"host", b"localhost"), (b"host", b"localhost")]):
        sent.clear()
        scope: Scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/health",
            "headers": headers,
            "query_string": b"",
            "scheme": "http",
            "http_version": "1.1",
            "root_path": "",
        }
        import asyncio

        asyncio.run(app(scope, receive, send))
        assert sent[0]["status"] == 403


def test_a_foreign_host_is_refused_on_a_change_before_the_database_opens(
    client: TestClient,
) -> None:
    r = raw(
        client,
        "POST",
        "/api/portfolios",
        {"host": "evil.example", "x-tik-csrf": "1"},
        json={"name": "x"},
    )
    assert r.status_code == 403 and r.json()["code"] == "host_not_allowed"


def test_a_change_without_the_header_is_refused(client: TestClient) -> None:
    r = raw(client, "POST", "/api/portfolios", {"host": "localhost"}, json={"name": "x"})
    assert r.status_code == 403 and r.json()["code"] == "csrf"
    r = raw(
        client,
        "POST",
        "/api/portfolios",
        {"host": "localhost", "x-tik-csrf": "0"},
        json={"name": "x"},
    )
    assert r.status_code == 403
    assert raw(client, "GET", "/api/portfolios", {"host": "localhost"}).status_code == 200


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_every_changing_method_needs_the_header(client: TestClient, method: str) -> None:
    r = raw(client, method, "/api/portfolios/1", {"host": "localhost"})
    assert r.status_code == 403 and r.json()["code"] == "csrf"


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "https://evil.example",
        "null",
        "http://localhost.evil.example",
        "http://localhost:6000",
        "http://localhost@evil.example",
        "ftp://localhost",
        "localhost",
        "http://localhost/",
    ],
)
def test_a_foreign_origin_is_refused(client: TestClient, origin: str) -> None:
    headers = {"host": "localhost", "x-tik-csrf": "1", "origin": origin}
    r = raw(client, "POST", "/api/portfolios", headers, json={"name": "x"})
    assert r.status_code == 403 and r.json()["code"] == "csrf"


@pytest.mark.parametrize(
    ("host", "origin"),
    [
        ("localhost", "http://localhost"),
        ("localhost:5173", "http://localhost:5173"),
        ("127.0.0.1:8000", "http://127.0.0.1:8000"),
        ("[::1]:8000", "http://[::1]:8000"),
        ("localhost", "HTTP://LOCALHOST"),
        ("localhost", "https://localhost"),
    ],
)
def test_the_apps_own_origin_is_let_in(client: TestClient, host: str, origin: str) -> None:
    headers = {"host": host, "x-tik-csrf": "1", "origin": origin}
    r = raw(client, "POST", "/api/portfolios", headers, json={"name": f"own {host}"})
    assert r.status_code == 201, r.text


def test_a_change_without_an_origin_is_let_in(client: TestClient) -> None:
    r = raw(
        client,
        "POST",
        "/api/portfolios",
        {"host": "localhost", "x-tik-csrf": "1"},
        json={"name": "n"},
    )
    assert r.status_code == 201


def test_another_origin_gets_no_cors_answer(client: TestClient) -> None:
    headers = {
        "host": "localhost",
        "origin": "http://evil.example",
        "access-control-request-method": "POST",
        "access-control-request-headers": "x-tik-csrf",
    }
    r = raw(client, "OPTIONS", "/api/portfolios", headers)
    assert "access-control-allow-origin" not in r.headers
    assert (
        "access-control-allow-origin"
        not in raw(
            client, "GET", "/api/health", {"host": "localhost", "origin": "http://evil.example"}
        ).headers
    )


def test_an_upload_from_another_site_stages_nothing(client: TestClient) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    files = sorted(SYNTHETIC.glob("*.xls*"))
    assert files
    with files[0].open("rb") as f:
        r = raw(
            client,
            "POST",
            "/api/imports",
            {"host": "localhost", "x-tik-csrf": "1", "origin": "http://evil.example"},
            files={"files": (files[0].name, f)},
        )
    assert r.status_code == 403
    with database(client).sessions() as session:
        assert session.scalar(select(func.count()).select_from(Import)) == 0
        assert session.scalar(select(func.count()).select_from(StagedTransaction)) == 0
    with files[0].open("rb") as f:  # without the header, from the right host: also refused
        r = raw(
            client,
            "POST",
            "/api/imports",
            {"host": "localhost"},
            files={"files": (files[0].name, f)},
        )
    assert r.status_code == 403


def test_a_configured_host_is_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_ALLOWED_HOSTS", "Tik.Home.Lan, nas")
    with TestClient(create_app(), base_url="http://tik.home.lan:8000") as c:
        assert c.get("/api/health").status_code == 200
        assert (
            c.post(
                "/api/portfolios",
                json={"name": "n"},
                headers={"origin": "http://tik.home.lan:8000"},
            ).status_code
            == 201
        )
        assert raw(c, "GET", "/api/health", {"host": "nas"}).status_code == 200
        assert raw(c, "GET", "/api/health", {"host": "other.home.lan"}).status_code == 403


def test_the_allowed_hosts_setting() -> None:
    assert get_allowed_hosts({}) == frozenset()
    assert get_allowed_hosts({"TIK_ALLOWED_HOSTS": " A.b, ,c "}) == {"a.b", "c"}
    for bad in ["*", "a,*", "*.home.lan", "a:80", "http://a", "a/b", "a.", "[::1]"]:
        with pytest.raises(ConfigError):
            get_allowed_hosts({"TIK_ALLOWED_HOSTS": bad})


def test_the_setting_fails_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_ALLOWED_HOSTS", "*")
    with pytest.raises(ConfigError):
        create_app()


def test_the_helpers() -> None:
    assert host_allowed("localhost:1") and not host_allowed(None) and not host_allowed("a.b")
    assert host_allowed("a.b", {"a.b"})
    assert origin_is_own("http://localhost:1", "localhost:1")
    assert not origin_is_own("http://localhost:1", "localhost")


def test_a_refused_request_never_opens_the_database() -> None:
    app = create_app()
    c = TestClient(app, base_url=OWN)  # no lifespan: the database opens on a request that needs it
    for headers in (
        {"host": "evil.example", "x-tik-csrf": "1"},
        {"host": "localhost"},
        {"host": "localhost", "x-tik-csrf": "1", "origin": "http://evil.example"},
    ):
        c.headers.clear()
        assert c.post("/api/portfolios", headers=headers, json={"name": "x"}).status_code == 403
    assert app.state.database is None
    c.headers.update({"x-tik-csrf": "1"})
    assert c.get("/api/portfolios").status_code == 200
    assert app.state.database is not None
    app.state.database.close()


def test_two_origins_are_refused(client: TestClient) -> None:
    r = client.request(
        "POST",
        "/api/portfolios",
        headers=[("origin", OWN), ("origin", OWN)],  # type: ignore[arg-type]
        json={"name": "x"},
    )
    assert r.status_code == 403 and r.json()["code"] == "csrf"


def test_a_change_outside_api_is_not_the_checks_business(client: TestClient) -> None:
    r = raw(client, "POST", "/somewhere", {"host": "localhost"})
    assert r.status_code != 403


def _socket(headers: list[tuple[bytes, bytes]]) -> list[dict[str, object]]:
    import asyncio

    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        return {"type": "websocket.connect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope = {"type": "websocket", "path": "/api/ws", "headers": headers, "query_string": b""}
    asyncio.run(create_app()(scope, receive, send))  # type: ignore[arg-type]
    return sent


def test_a_websocket_needs_our_host_and_origin() -> None:
    refused = [
        [(b"host", b"evil.example")],
        [(b"host", b"localhost"), (b"origin", b"http://evil.example")],
        [(b"host", b"localhost"), (b"origin", b"null")],
        [
            (b"host", b"localhost"),
            (b"origin", b"http://localhost"),
            (b"origin", b"http://localhost"),
        ],
    ]
    for headers in refused:
        assert _socket(headers) == [{"type": "websocket.close", "code": 1008}], headers
    for headers in (
        [(b"host", b"localhost")],
        [(b"host", b"localhost:1"), (b"origin", b"http://localhost:1")],
    ):
        assert _socket(headers) != [{"type": "websocket.close", "code": 1008}], headers
