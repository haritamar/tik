"""`send_file`: an address to which the assistant's own tools send one original file, for tik to
read with its own parsers and a person to approve on Data
(docs/plan/21-connector-for-ai-assistants.md, "An original file"). The address is answered
by `tik.api.routes.sent_files`."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import Field

from tik import sent_files
from tik.connector import FILES_PATH
from tik.connector.calling import ToolAnswer, answer, batch_page, caller, sessions, settings
from tik.connector.rows import assistant_name, open_service
from tik.ingest.raw_store import raw_store
from tik.text import clean_file_name

NO_WAY = (
    "If your tools can't run it, or it can't reach the address, ask the person to add the file on "
    "Data in tik themselves. In Claude's apps they can first turn on “Use the internet while "
    "making files” in Claude's settings, if it is off, and ask again; an organization's owner may "
    "limit it. Never write the file out as text or retype it instead."
)


class UploadAddress(ToolAnswer):
    id: str = Field(description="names the file in list_prepared, once it was sent")
    address: str = Field(description="takes this one file, once. Give it to nobody")
    until: datetime = Field(description="when the address stops working")
    most_bytes: int = Field(description="the largest file it takes")
    command: str = Field(description="sends the file: put its path in place of PATH_OF_THE_FILE")
    otherwise: str = Field(description="what to do when that can't be run or doesn't get through")
    approve_at: str = Field(description="the page in tik where the person approves the file")


def send_file(
    file_name: Annotated[
        str,
        Field(
            min_length=1,
            max_length=200,
            description="the file's own name, with its ending, as the institution or the person "
            "named it",
        ),
    ],
) -> Annotated[CallToolResult, UploadAddress]:
    who, now = caller(), datetime.now(UTC)
    name = clean_file_name(file_name)
    with sessions()() as session:
        sent_files.end_stale(session, raw_store(settings()), who.portfolio_id, now)
        open_service(session, who)
        if sent_files.is_full(session, who.portfolio_id, now):
            raise ToolError(
                f"No address was given: {sent_files.MOST} files that assistants sent, or addresses "
                "for one, already wait for this portfolio. The person checks or discards them "
                f"first, at {batch_page(None)}"
            )
        sent, secret = sent_files.give_address(
            session, portfolio_id=who.portfolio_id, user_id=who.user_id,
            connection_id=who.connection_id, assistant=assistant_name(session, who),
            file_name=name, now=now,
        )  # fmt: skip
        session.commit()
        address = f"{settings().auth.public_url}{FILES_PATH}/{secret}"
        found = UploadAddress(
            id=sent_files.file_id(sent),
            address=address,
            until=sent.until,
            most_bytes=sent_files.most_bytes(settings()),
            command="curl -sS -X POST -H 'Content-Type: application/octet-stream' "
            f"--data-binary @'PATH_OF_THE_FILE' '{address}'",
            otherwise=NO_WAY,
            approve_at=batch_page(None),
        )
    minutes = int(sent_files.LASTS.total_seconds() // 60)
    return answer(
        found,
        f"Nothing was sent yet. Send the file, unchanged, within {minutes} minutes, with your own "
        f"tools (at most {found.most_bytes // (1024 * 1024)} MB):\n\n{found.command}\n\n"
        f"The address takes one file, once. tik's answer to it says whether it has the file; then "
        f"list_prepared says of {found.id} what tik made of it.\n\n{NO_WAY}\n\n"
        f"Tell the person to check and approve it at {found.approve_at}",
    )
