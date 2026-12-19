"""The tools an assistant may call. There are none yet: the issues that follow #299 add them here.

A tool is a plain function of its arguments. It finds who calls it with `caller()` and opens a
session of its own with `sessions()`; it answers data, or raises `ToolError` (from the MCP SDK) with
a sentence for the assistant. What it needs is checked before it runs (`tik.connector.server`)."""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.orm import Session, sessionmaker

from tik.connector.oauth import Caller
from tik.connector.permissions import OF_ROLE, Permission
from tik.db.enums import ErrorKind
from tik.db.session import Database
from tik.errorlog import record_error

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConnectorTool:
    name: str  # stable: a person's "always allow" goes by it
    title: str
    description: str
    needs: Permission
    run: Callable[..., Any]

    @property
    def read_only(self) -> bool:
        return self.needs in (Permission.READ, Permission.DETAILS)


TOOLS: list[ConnectorTool] = []

# Set for each request by the endpoint; a tool runs in a thread that has a copy.
_calling: ContextVar[tuple[Caller, Database]] = ContextVar("connector_calling")


def caller() -> Caller:
    return _calling.get()[0]


def sessions() -> sessionmaker[Session]:
    return _calling.get()[1].sessions


def for_role(who: Caller, tool: ConnectorTool) -> bool:
    """Whether the person's role could allow the tool at all."""
    return tool.needs in OF_ROLE[who.role]


def checked(tool: ConnectorTool) -> Callable[..., Any]:
    """The tool's function as the SDK runs it: checked again (the endpoint's own check read the
    request before the SDK did), logged by name and result only, and an unexpected error kept in the
    error log, masked, with nothing of it in the answer."""

    @functools.wraps(tool.run)
    def run(**arguments: Any) -> Any:
        who, db = _calling.get()
        result = "ok"
        try:
            if not for_role(who, tool):
                result = "role"
                raise ToolError(
                    "This person can view this portfolio but not change it, so this can't be done "
                    "for them. Someone who manages the portfolio can."
                )
            if tool.needs not in who.allowed:
                result = "insufficient_scope"
                raise ToolError("The person hasn't allowed this.")
            return tool.run(**arguments)
        except ToolError:
            result = result if result != "ok" else "refused"
            raise
        except Exception as e:
            result = "error"
            record_error(
                db, kind=ErrorKind.SERVER_ERROR, stage="connector", exc=e,
                route=f"connector:{tool.name}", user_id=who.user_id, portfolio_id=who.portfolio_id,
            )  # fmt: skip
            raise ToolError("Something went wrong in tik. Try again later.") from None
        finally:
            log.info("connector: %s, connection %d: %s", tool.name, who.connection_id, result)

    return run
