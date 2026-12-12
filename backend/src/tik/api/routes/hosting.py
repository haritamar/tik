"""What the operator says about where the data is kept, for the privacy page. Public: the page is
shown to people who aren't signed in, so this route returns these two texts and nothing else."""

from __future__ import annotations

from fastapi import APIRouter, Request

from tik.api.schemas import HostingNoteOut
from tik.config import HostingNote

router = APIRouter(prefix="/hosting-note", tags=["auth"])


@router.get("", operation_id="getHostingNote")
def hosting_note(request: Request) -> HostingNoteOut:
    """The operator's note about where the data is kept, as plain text; nulls when there is none."""
    note: HostingNote = request.app.state.hosting_note
    return HostingNoteOut(en=note.en, he=note.he)
