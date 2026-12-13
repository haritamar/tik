"""The security headers (old#635): on every answer in both modes, one policy for the app and
Firebase Hosting, the inline script allowed by its hash, and the hosted app's refusal of a change
with no session before it reads the body."""
# ruff: noqa: F811 (fixtures are used by name)

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tik.api import security_headers
from tik.api.main import create_app

from .test_auth import CSRF, FakeProvider, fake, hosted, sign_in  # noqa: F401
from .test_routes import error

ROOT = Path(__file__).parents[3]
INDEX = ROOT / "frontend" / "index.html"
FIREBASE = ROOT / "firebase.json"
SECURITY = {
    "content-security-policy": security_headers.CSP,
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
}


def check(headers: Any, path_is_api: bool = False) -> None:
    for name, value in SECURITY.items():
        assert headers[name] == value, name
    if path_is_api:
        assert headers["cache-control"] == "no-store"


@pytest.fixture
def local() -> Iterator[TestClient]:
    with TestClient(create_app(), base_url="http://localhost") as c:
        yield c


@pytest.fixture
def hosted_client(hosted: None, fake: FakeProvider) -> Iterator[TestClient]:
    with TestClient(create_app(), headers=CSRF) as c:
        yield c


# --- the policy --------------------------------------------------------------------------------


def directives(policy: str) -> dict[str, list[str]]:
    return {(p := d.split())[0]: p[1:] for d in policy.split("; ")}


def test_the_policy_has_what_the_issue_asks_for() -> None:
    d = directives(security_headers.CSP)
    assert d["frame-ancestors"] == ["'none'"] and d["object-src"] == ["'none'"]
    assert d["default-src"] == ["'self'"] and d["base-uri"] == ["'self'"]
    assert d["form-action"] == ["'self'"]
    assert "'unsafe-inline'" not in d["script-src"] and "'unsafe-eval'" not in d["script-src"]
    assert "https://storage.googleapis.com" in d["connect-src"]


def inline_script(page: Path = INDEX) -> str:
    found = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", page.read_text(), re.S)
    assert len(found) == 1, "index.html has exactly one inline script"
    return found[0]


def test_the_built_page_has_the_same_inline_script() -> None:
    built = ROOT / "frontend" / "dist" / "index.html"
    if not built.exists():
        pytest.skip("the frontend isn't built (the e2e run checks the built page in a browser)")
    assert inline_script(built) == inline_script()


def test_the_inline_script_is_allowed_by_its_hash() -> None:
    digest = base64.b64encode(hashlib.sha256(inline_script().encode()).digest()).decode()
    assert f"sha256-{digest}" == security_headers.INLINE_SCRIPT_HASH
    assert f"'sha256-{digest}'" in directives(security_headers.CSP)["script-src"]


def firebase_headers() -> dict[str, dict[str, str]]:
    rules = json.loads(FIREBASE.read_text())["hosting"]["headers"]
    return {r["source"]: {h["key"]: h["value"] for h in r["headers"]} for r in rules}


def test_firebase_json_carries_the_same_policy_and_keeps_its_cache_control() -> None:
    found = firebase_headers()
    assert set(found) >= {"/", "/*", "/assets/**"}
    for source, headers in found.items():
        for key, value in security_headers.SECURITY_HEADERS.items():
            assert headers[key] == value, (source, key)
    assert found["/assets/**"]["Cache-Control"] == "public, max-age=31536000, immutable"
    assert found["/"]["Cache-Control"] == "no-cache" == found["/*"]["Cache-Control"]


# --- every answer ------------------------------------------------------------------------------


def test_local_answers_carry_the_headers(local: TestClient) -> None:
    check(local.get("/api/health").headers, path_is_api=True)
    check(local.get("/api/nothing-here").headers, path_is_api=True)  # a 404
    check(local.get("/privacy", follow_redirects=False).headers)


def test_the_local_guard_s_refusals_carry_them_too(local: TestClient) -> None:
    refused = local.get("/api/health", headers={"host": "evil.example"})
    assert refused.status_code == 403
    check(refused.headers, path_is_api=True)
    refused = local.post("/api/portfolios", json={}, headers={"X-Tik-Csrf": ""})
    assert refused.status_code == 403
    check(refused.headers, path_is_api=True)


def test_a_route_s_own_cache_control_is_kept(local: TestClient) -> None:
    app = local.app

    @app.get("/api/cached")  # type: ignore[attr-defined]
    def cached() -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse({}, headers={"Cache-Control": "private, max-age=5"})

    assert local.get("/api/cached").headers["cache-control"] == "private, max-age=5"


def test_a_crash_carries_them_too(tmp_path: Path) -> None:
    app = create_app()

    @app.get("/api/boom")
    def boom() -> None:
        raise RuntimeError("x")

    with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as c:
        resp = c.get("/api/boom")
    assert resp.status_code == 500
    check(resp.headers, path_is_api=True)


def test_static_files_carry_them(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "sw.js").write_text("//")
    with TestClient(create_app(static_dir=tmp_path), base_url="http://localhost") as c:
        for path in ("/", "/sw.js", "/missing.js"):
            resp = c.get(path)
            check(resp.headers)
            assert (
                "cache-control" not in resp.headers or resp.headers["cache-control"] != "no-store"
            )


def test_the_local_docs_get_a_looser_policy_and_nothing_else_does(local: TestClient) -> None:
    for path in ("/docs", "/redoc"):
        resp = local.get(path)
        assert resp.status_code == 200
        assert resp.headers["content-security-policy"] == security_headers.DOCS_CSP
        assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
        assert resp.headers["x-frame-options"] == "DENY"
    assert local.get("/openapi.json").headers["content-security-policy"] == security_headers.CSP


def test_hosted_answers_carry_them_and_have_no_docs(hosted_client: TestClient) -> None:
    check(hosted_client.get("/api/health").headers, path_is_api=True)
    check(hosted_client.get("/privacy", follow_redirects=False).headers)
    docs = hosted_client.get("/docs")
    assert docs.status_code == 404
    assert docs.headers["content-security-policy"] == security_headers.CSP


def test_hosted_refusals_carry_them(hosted_client: TestClient) -> None:
    refused = hosted_client.post("/api/portfolios", json={}, headers={"X-Tik-Csrf": ""})
    error(refused, 403, "csrf")
    check(refused.headers, path_is_api=True)
    refused = hosted_client.post("/api/portfolios", json={})
    error(refused, 401, "signed_out")
    check(refused.headers, path_is_api=True)


# --- hosted: a change with no session is refused before its body is read ------------------------


async def call(app: Any, method: str, path: str, headers: dict[str, str]) -> tuple[int, bytes]:
    """The ASGI app called by hand with a `receive` that fails if it is ever called."""
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        raise AssertionError("the request body was read")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1),
        "scheme": "http",
        "root_path": "",
        "state": {},
    }
    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], body


SIGNED_OUT_BODY = {"code": "signed_out", "message": "sign in first", "details": {}}


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("cookie", [None, "__session=garbage", "__session=a.b.c"])
async def test_a_change_without_a_valid_session_never_reads_the_body(
    hosted: None, fake: FakeProvider, method: str, cookie: str | None
) -> None:
    with TestClient(create_app()) as c:
        headers = {"host": "testserver", "x-tik-csrf": "1", "content-length": "1000000"}
        if cookie:
            headers["cookie"] = cookie
        status, body = await call(c.app, method, "/api/portfolios", headers)
    assert status == 401 and json.loads(body) == SIGNED_OUT_BODY


@pytest.mark.anyio
async def test_the_csrf_check_still_comes_first(hosted: None, fake: FakeProvider) -> None:
    with TestClient(create_app()) as c:
        status, body = await call(c.app, "POST", "/api/portfolios", {"host": "testserver"})
    assert status == 403 and json.loads(body)["code"] == "csrf"


@pytest.mark.anyio
async def test_logout_still_works_signed_out(hosted: None, fake: FakeProvider) -> None:
    with TestClient(create_app()) as c:
        status, _ = await call(
            c.app, "POST", "/api/auth/logout", {"host": "testserver", "x-tik-csrf": "1"}
        )
    assert status == 204


def test_a_signed_in_change_goes_through(hosted_client: TestClient, fake: FakeProvider) -> None:
    sign_in(hosted_client, fake)
    assert hosted_client.post("/api/portfolios", json={"name": "X"}).status_code == 201


def test_an_expired_session_is_refused_before_the_body(
    hosted_client: TestClient, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(hosted_client, fake)
    monkeypatch.setattr("tik.api.session.MAX_AGE", -1)
    error(hosted_client.post("/api/portfolios", json={"name": "X"}), 401, "signed_out")


def test_the_only_change_that_works_signed_out_is_logout(hosted_client: TestClient) -> None:
    """Every change route but `POST /api/auth/logout` answers a signed-out caller 401 (the CSRF
    header sent): the middleware's exemption list is that one path."""
    from tik.api.main import SIGNED_OUT_CHANGES

    assert {"/api/auth/logout"} == SIGNED_OUT_CHANGES
    schema = hosted_client.app.openapi()  # type: ignore[attr-defined]
    for path, ops in schema["paths"].items():
        for method in ops:
            if method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
                continue
            resp = hosted_client.request(method, path.format_map(_Any()), json={})
            if path == "/api/auth/logout":
                assert resp.status_code == 204
            else:
                assert resp.status_code == 401, f"{method} {path}"


class _Any(dict[str, str]):
    def __missing__(self, key: str) -> str:
        return "1"
