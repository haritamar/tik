"""Who calls a tool and what it may open, for the length of one request; and how a tool answers."""

from __future__ import annotations

from contextvars import ContextVar
from typing import NamedTuple

from mcp_types import CallToolResult, TextContent
from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from tik.config import Settings
from tik.connector.oauth import Caller
from tik.db.session import Database


class Calling(NamedTuple):
    who: Caller
    db: Database
    settings: Settings


# Set for each request by the endpoint; a tool runs in a thread that has a copy.
current: ContextVar[Calling] = ContextVar("connector_calling")


def caller() -> Caller:
    return current.get().who


def sessions() -> sessionmaker[Session]:
    return current.get().db.sessions


def settings() -> Settings:
    return current.get().settings


def data_page() -> str:
    """Where the person answers, adds files and approves."""
    return f"{settings().auth.public_url}/#/data"


def settings_page() -> str:
    """Where the person sees what an assistant changed at once, and undoes it."""
    return f"{settings().auth.public_url}/#/settings"


def answer(data: BaseModel, text: str) -> CallToolResult:
    """Every answer is both: the structured data, and a text that says all of it. A tool that
    returns this names its model: `Annotated[CallToolResult, Model]`."""
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=data.model_dump(mode="json"),
    )
