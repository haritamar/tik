"""What the connector's tests share: a tik on a server that takes assistants, an assistant that does
its side of the sign-in, and the person in their browser. Invented names and addresses."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

import pytest
from fastapi.testclient import TestClient

from tik.connector import clients

from .test_people import Browser

SITE = "https://testserver"
RESOURCE = f"{SITE}/api/connector/mcp"
ASSISTANT = "https://assistant.example/oauth/client.json"
BACK = "https://assistant.example/callback"
VERIFIER = "v" * 50
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
MODERN, LEGACY = "2026-07-28", "2025-11-25"


class Documents:
    """Stands in for the assistants' sites."""

    def __init__(self) -> None:
        self.documents: dict[str, dict[str, Any]] = {}
        self.reads: list[str] = []
        self.max_age = 3600
        self.add(ASSISTANT, "Helper", BACK)

    def add(self, address: str, name: str, *redirects: str) -> None:
        self.documents[address] = {
            "client_id": address, "client_name": name, "redirect_uris": list(redirects),
        }  # fmt: skip

    def read(self, address: str) -> clients.Document:
        clients.check_address(address)
        self.reads.append(address)
        if address not in self.documents:
            raise clients.DocumentError("the answer was 404")
        name, uris = clients.check_document(address, self.documents[address])
        return clients.Document(address, name, uris, self.max_age)


class Assistant:
    """An assistant's service: no cookie and none of the app's headers."""

    def __init__(self, browser: Browser, client_id: str = ASSISTANT, back: str = BACK) -> None:
        self.browser, self.client_id, self.back = browser, client_id, back
        self.access = self.refresh = ""

    @contextmanager
    def _alone(self) -> Iterator[TestClient]:
        client = self.browser.client
        cookies, headers = dict(client.cookies), dict(client.headers)
        client.cookies.clear()
        client.headers.pop("X-Tik-Csrf", None)
        try:
            yield client
        finally:
            client.cookies.clear()
            for name, value in cookies.items():
                client.cookies.set(name, value)
            client.headers.update(headers)

    # Signing in ----------------------------------------------------------------------------

    def request(self, **over: str | None) -> dict[str, str]:
        params: dict[str, str | None] = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.back,
            "scope": "read",
            "state": "a state",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
            **over,
        }
        return {k: v for k, v in params.items() if v is not None}

    def ask(self, **over: str | None) -> str:
        """The person goes to tik; where tik sends them."""
        resp = self.browser.client.get(
            f"/api/connector/authorize?{urlencode(self.request(**over))}", follow_redirects=False
        )
        assert resp.status_code == 303, resp.text
        assert resp.headers["cache-control"] == "no-store"
        return str(resp.headers["location"])

    def key(self, **over: str | None) -> str:
        to = self.ask(**over)
        assert to.startswith("/#/connect/"), to
        return to.removeprefix("/#/connect/")

    def agree(
        self, portfolio_id: int | None, *allow: str, renew: int | None = None, **over: Any
    ) -> str:
        """The person agrees, to a portfolio or to the demo (None); the code."""
        body = {"portfolio_id": portfolio_id, "allow": list(allow), "renew": renew}
        url = f"/api/connector/requests/{self.key(**over)}/agree"
        resp = self.browser.client.post(url, json=body)
        assert resp.status_code == 200, resp.text
        back = answer_of(resp.json()["address"])
        assert back["state"] == "a state" and back["iss"] == SITE
        return back["code"]

    def form(self, path: str, data: dict[str, str | None] | str) -> Any:
        body = (
            data
            if isinstance(data, str)
            else urlencode({k: v for k, v in data.items() if v is not None})
        )
        with self._alone() as client:
            resp = client.post(
                f"/api/connector/{path}",
                content=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        assert resp.headers["cache-control"] == "no-store" and "set-cookie" not in resp.headers
        return resp

    def exchange(self, code: str, /, **over: str | None) -> Any:
        resp = self.form("token", {
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.back,
            "client_id": self.client_id, "code_verifier": VERIFIER, "resource": RESOURCE, **over,
        })  # fmt: skip
        return self._keep(resp)

    def renew(self, refresh: str | None = None, **over: str | None) -> Any:
        resp = self.form("token", {
            "grant_type": "refresh_token", "refresh_token": refresh or self.refresh,
            "client_id": self.client_id, "resource": RESOURCE, **over,
        })  # fmt: skip
        return self._keep(resp)

    def _keep(self, resp: Any) -> Any:
        if resp.status_code == 200:
            self.access = resp.json()["access_token"]
            self.refresh = resp.json()["refresh_token"]
        return resp

    def connect(self, portfolio_id: int | None, *allow: str, renew: int | None = None) -> None:
        resp = self.exchange(self.agree(portfolio_id, *allow, renew=renew))
        assert resp.status_code == 200, resp.text

    # Calling -------------------------------------------------------------------------------

    def post(self, body: Any, *, access: str | None = None, **headers: str) -> Any:
        with self._alone() as client:
            return client.post("/api/connector/mcp", content=json.dumps(body), headers={
                "Authorization": f"Bearer {self.access if access is None else access}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **headers,
            })  # fmt: skip

    def rpc(
        self, method: str, params: dict[str, Any] | None = None, *, version: str = LEGACY,
        access: str | None = None,
    ) -> Any:  # fmt: skip
        sent = dict(params or {})
        headers = {"MCP-Protocol-Version": version}
        if version == MODERN:
            sent["_meta"] = {
                "io.modelcontextprotocol/protocolVersion": version,
                "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
            }
            headers["Mcp-Method"] = method
            if "name" in sent:
                headers["Mcp-Name"] = sent["name"]
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": sent}
        return self.post(body, access=access, **headers)

    def works(self, access: str | None = None) -> bool:
        """Whether the access token opens the endpoint."""
        resp = self.rpc("tools/list", access=access)
        assert resp.status_code in (200, 401), resp.text
        return bool(resp.status_code == 200)

    def call(self, tool: str, version: str = LEGACY, **arguments: Any) -> Any:
        return self.rpc("tools/call", {"name": tool, "arguments": arguments}, version=version)


def answer_of(address: str) -> dict[str, str]:
    """What an address that sends the person back to the assistant says."""
    return dict(parse_qsl(urlparse(address).query))


def refused(resp: Any, error: str, status: int = 400) -> None:
    assert (resp.status_code, resp.json()["error"]) == (status, error), resp.text


def challenge(resp: Any) -> dict[str, str]:
    """The parts of a refusal's WWW-Authenticate header."""
    scheme, _, rest = resp.headers["www-authenticate"].partition(" ")
    assert scheme == "Bearer"
    return {k: v.strip('"') for k, _, v in (p.partition("=") for p in rest.split(", "))}


def server_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "TIK_MODE": "server",
        "TIK_CONNECTOR": "1",
        "TIK_PUBLIC_URL": SITE,
    }.items():
        monkeypatch.setenv(name, value)
