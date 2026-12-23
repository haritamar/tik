"""The view of staged rows inside the chat (MCP Apps, docs/plan/21-connector-for-ai-assistants.md,
"The view of staged rows"): the page the assistant shows, and what the page shows. The page is
built with the frontend (`frontend/src/connector/view/`) into one file without outside parts. Its
data is in the answer's `_meta`, which is for the page and not for the assistant's model."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from pydantic import BaseModel, Field

from tik.connector.names import Names
from tik.db.enums import Locale
from tik.importers.base import SentRow
from tik.notes import Note, Param

ROWS_URI = "ui://tik/staged-rows.html"  # stable: an assistant may keep what it read of it
ROWS_FILE = Path("connector", "staged-rows.html")  # in the frontend's build
ROWS_KEY = "tik/rows"  # in an answer's `_meta`
# An assistant takes about 150,000 characters in one answer: the rows past this many are only
# counted.
MAX_ROWS_TEXT = 60_000


class ViewNote(BaseModel):
    """What tik says, for the page to word: as `NoteOut`, without what the answer leaves out."""

    code: str
    params: dict[str, Param]
    text: str


class ViewRow(BaseModel):
    """A row as the assistant sent it, with the names of `AddedRowOut`; empty fields are left
    out."""

    number: int
    day: str | None
    action: str | None
    security: str | None
    name: str | None
    quantity: str | None
    price: str | None
    amount: str | None
    currency: str | None
    fee: str | None
    tax: str | None
    through: str | None
    note: str | None
    source_text: str | None
    unclear: list[str] | None


class RowsView(BaseModel):
    language: Locale = Field(description="the person's, as in tik")
    source: str
    of_property: bool
    rows: list[ViewRow]
    more_rows: int = Field(description="how many more were sent and aren't in `rows`")
    to_settle: list[ViewNote]
    notes: list[ViewNote]


def _row(row: SentRow) -> ViewRow:
    said = row.cells.get
    return ViewRow(
        number=row.number, day=said("date"), action=said("action"), security=said("security"),
        name=said("name"), quantity=said("quantity"), price=said("price"), amount=said("amount"),
        currency=said("currency"), fee=said("fee"), tax=said("tax"), through=said("through"),
        note=said("note"), source_text=row.source_text, unclear=list(row.unclear) or None,
    )  # fmt: skip


def view_note(names: Names, note: Note, text: str) -> ViewNote:
    """`text`: the note as the answer says it. A parameter hides what the text does."""
    params = {
        k: names.note(v) if isinstance(v, str) and k != "rows" and not _is_day(v) else v
        for k, v in note.params.items()
    }
    return ViewNote(code=note.code, params=params, text=text)


def _is_day(value: str) -> bool:
    return len(value) == 10 and value[4] == value[7] == "-" and value.replace("-", "").isdigit()


def rows_meta(
    *, language: Locale, source: str, of_property: bool, sent: list[SentRow],
    to_settle: list[ViewNote], notes: list[ViewNote],
) -> dict[str, Any]:  # fmt: skip
    """An answer's `_meta` for the page."""
    rows: list[ViewRow] = []
    size = 0
    for row in map(_row, sent):
        size += len(json.dumps(row.model_dump(exclude_none=True), ensure_ascii=False))
        if size > MAX_ROWS_TEXT:
            break
        rows.append(row)
    view = RowsView(
        language=language, source=source, of_property=of_property, rows=rows,
        more_rows=len(sent) - len(rows), to_settle=to_settle, notes=notes,
    )  # fmt: skip
    return {ROWS_KEY: view.model_dump(mode="json", exclude_none=True)}


def apps(static_dir: Path | None) -> Apps | None:
    """The page as a resource of the server; None where the frontend isn't built (the API alone
    while developing), and then no tool names it. It loads nothing from outside, so it asks for
    none of the exceptions an assistant would have to allow."""
    file = None if static_dir is None else static_dir / ROWS_FILE
    if file is None or not file.is_file():
        return None
    found = Apps()
    found.add_html_resource(
        ROWS_URI, file.read_text("utf-8"), name="staged-rows",
        title="Rows waiting for approval", prefers_border=True,
    )  # fmt: skip
    return found
