"""Who calls a tool and what it may open, for the length of one request; and how a tool answers."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, NamedTuple

from mcp_types import CallToolResult, TextContent
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, sessionmaker

from tik.config import Settings
from tik.connector.oauth import Caller
from tik.db.session import Database


class Calling(NamedTuple):
    who: Caller
    db: Database
    settings: Settings


INVENTED = (
    "This is tik's demo portfolio. All of its data is invented: none of it is this person's own, "
    "so say so with anything you tell from it."
)


class ToolAnswer(BaseModel):
    """What every tool's answer is built on."""

    invented: str | None = Field(
        None, description="given when the data is the demo's: invented, and not the person's own"
    )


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


def batch_page(import_id: int | None) -> str:
    """The same page in the call's portfolio, at a batch that waits (None: it does not)."""
    file = "" if import_id is None else f"&file={import_id}"
    return f"{data_page()}?portfolio={caller().portfolio_id}{file}"


def settings_page() -> str:
    """Where the person sees what an assistant changed at once, and undoes it."""
    return f"{settings().auth.public_url}/#/settings"


def answer(data: ToolAnswer, text: str, view: dict[str, Any] | None = None) -> CallToolResult:
    """Every answer is both: the structured data, and a text that says all of it. A tool that
    returns this names its model: `Annotated[CallToolResult, Model]`. One about the demo starts by
    saying, in both, that the data is invented. `view`: what only a page inside the chat reads
    (`tik.connector.view`), never the one place that says something."""
    found = data.model_dump(mode="json", exclude={"invented"})
    if caller().demo:
        found, text = {"invented": INVENTED, **found}, f"{INVENTED}\n\n{text}"
    return CallToolResult(
        content=[TextContent(type="text", text=text)], structured_content=found, meta=view
    )
