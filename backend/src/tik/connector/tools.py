"""The tools an assistant may call.

A tool is a plain function of its arguments. It finds who calls it with `caller()` and opens a
session of its own with `sessions()` (`tik.connector.calling`); it answers with `answer()`, or
raises `ToolError` (from the MCP SDK) with a sentence for the assistant. What it needs is checked
before it runs (`tik.connector.server`)."""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from tik.connector import calling
from tik.connector.accounts import list_accounts
from tik.connector.instructions import get_instructions
from tik.connector.missing import list_missing
from tik.connector.oauth import Caller
from tik.connector.permissions import OF_ROLE, Permission
from tik.connector.prepared import list_prepared
from tik.connector.questions import list_open_questions
from tik.db.enums import ErrorKind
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


TOOLS: list[ConnectorTool] = [
    ConnectorTool(
        "get_instructions",
        "Read tik's instructions",
        "What tik needs about a kind of data, what to ask the person, and what tik checks. Call it "
        "before you look for or prepare that kind of data.",
        Permission.READ,
        get_instructions,
    ),
    ConnectorTool(
        "list_accounts",
        "List accounts and properties",
        "The portfolio's accounts and properties: names, kinds, institutions, the days their data "
        "covers, the days a row may be added on, and a property's address. It has no balances or "
        "returns, and account numbers only if the person allowed full details.",
        Permission.READ,
        list_accounts,
    ),
    ConnectorTool(
        "list_open_questions",
        "List tik's open questions",
        "What tik asks the person because no report says it, such as whether units moved to "
        "another account, with the answers each question takes and what they do. Only the person "
        "answers, in tik.",
        Permission.READ,
        list_open_questions,
    ),
    ConnectorTool(
        "list_missing",
        "List missing data",
        "What tik lacks to show the portfolio in full, and what would help: overdue reports, days "
        "no report covers, and securities without a price, a ticker, a fee or a class.",
        Permission.READ,
        list_missing,
    ),
    ConnectorTool(
        "list_prepared",
        "List what assistants sent",
        "What this person's assistants sent to tik for this portfolio, and where it stands: "
        "waiting for the person, saved, declined or ended.",
        Permission.READ,
        list_prepared,
    ),
]


def for_role(who: Caller, tool: ConnectorTool) -> bool:
    """Whether the person's role could allow the tool at all."""
    return tool.needs in OF_ROLE[who.role]


def checked(tool: ConnectorTool) -> Callable[..., Any]:
    """The tool's function as the SDK runs it: checked again (the endpoint's own check read the
    request before the SDK did), logged by name and result only, and an unexpected error kept in the
    error log, masked, with nothing of it in the answer."""

    @functools.wraps(tool.run)
    def run(**arguments: Any) -> Any:
        who, db, _ = calling.current.get()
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
