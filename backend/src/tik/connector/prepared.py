"""`list_prepared`: what a person's assistants sent for this portfolio. Nothing can be sent yet, so
nothing is listed; the tools that prepare data add to it."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field

from tik.connector.calling import answer


class Prepared(BaseModel):
    id: str
    what: str = Field(description="what was sent, in words")
    sent_at: datetime
    status: Literal["waiting", "saved", "accepted", "declined", "ended"] = Field(
        description="waiting: for a person, in tik. Nothing that waits counts in any figure"
    )


class AllPrepared(BaseModel):
    prepared: list[Prepared]


def list_prepared() -> Annotated[CallToolResult, AllPrepared]:
    return answer(
        AllPrepared(prepared=[]),
        "Nothing was sent to tik by an assistant for this portfolio. tik can't take data or "
        "answers from an assistant yet: what you find out, tell the person, who enters it in tik.",
    )
