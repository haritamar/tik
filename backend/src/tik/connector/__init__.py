"""The connector for AI assistants (docs/plan/21-connector-for-ai-assistants.md): tik's own OAuth
server (`oauth`, with the assistants' documents in `clients`), what a connection may do
(`permissions`), the MCP endpoint (`server`) and its tools (`tools` lists them)."""

from __future__ import annotations

from tik.config import AuthConfig

MCP_PATH = "/api/connector/mcp"
AUTHORIZE_PATH = "/api/connector/authorize"
TOKEN_PATH = "/api/connector/token"
REVOKE_PATH = "/api/connector/revoke"
FILES_PATH = "/api/connector/files"  # and a secret after it: where `send_file`'s one file goes
# The only changes that the app's cross-site check leaves out: an assistant sends no such header.
# None of them reads a cookie.
OUTSIDE_ADDRESSES = frozenset({MCP_PATH, TOKEN_PATH, REVOKE_PATH})


def is_outside(path: str) -> bool:
    before, _, secret = path.rpartition("/")
    return path in OUTSIDE_ADDRESSES or (before == FILES_PATH and secret != "")


MAX_BODY = 1024 * 1024  # bytes of one request


def address(auth: AuthConfig) -> str:
    """What a person gives their assistant: the one resource a token is for (RFC 8707)."""
    return f"{auth.public_url}{MCP_PATH}"
