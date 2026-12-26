"""The result of one uploaded file, whichever kind it is. A module of its own, as it holds the
results that `tik.api.schemas` and `tik.api.property_schemas` define."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from tik.api.errors import ErrorOut
from tik.api.property_schemas import SalesFileOut
from tik.api.schemas import ImportOut, PriceFileChoiceOut, PriceFileOut, TrackFileOut


class StagedFileOut(BaseModel):
    """One uploaded file: staged, or why not. A broker report has `staged`; a price file from
    Maya or TASE's site (`kind` "prices") has `prices`, or `price_choice` when the person has to say
    which security it is for, and a pension track file (`kind` "tracks") has `tracks`: each
    is committed on its own, not as an import. The Tax Authority's deals export (`kind` "sales")
    has `sales`, for the form of the property it is for; tik keeps nothing of it."""

    file_name: str
    staged: ImportOut | None
    error: ErrorOut | None
    kind: Literal["report", "prices", "tracks", "sales"] = "report"
    prices: PriceFileOut | None = None
    price_choice: PriceFileChoiceOut | None = None
    tracks: TrackFileOut | None = None
    sales: SalesFileOut | None = None
