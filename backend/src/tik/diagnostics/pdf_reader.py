"""A masked excerpt of a PDF: the text pieces near a failing line, each with its position.

pypdf's own pass with a visitor, so each piece keeps where it sits (x and y rounded to 0.1).
Only the neighbourhood of the location comes out (the line and two either side), every piece
masked; without a location, only the page count and each page's piece count. Never raises.
"""

from __future__ import annotations

import io
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from typing import Any

from tik.diagnostics.location import PdfLocation
from tik.diagnostics.mask import mask_text
from tik.importers.base import page_text, pdf_text

_AROUND = 2
_MAX_PIECES_PER_LINE = 60


@dataclass
class PdfPiece:
    x: float | None
    y: float | None
    text: str


@dataclass
class PdfLineExcerpt:
    line: int
    pieces: list[PdfPiece]
    failing: bool = False


@dataclass
class PdfExcerpt:
    pages: int = 0
    pieces_per_page: list[int] = field(default_factory=list)
    page: int | None = None
    basis: str | None = None
    lines: list[PdfLineExcerpt] = field(default_factory=list)
    failed: str | None = None
    reader: str = "pdf"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _cell_rows(positions: list[tuple[float, float, str]]) -> list[list[tuple[float, float, str]]]:
    """Positions grouped by line height in the order `page_text` makes its rows (dict order)."""
    rows: dict[float, list[tuple[float, float, str]]] = {}
    for piece in positions:
        rows.setdefault(piece[1], []).append(piece)
    return list(rows.values())


def read_pdf(
    data: bytes, vocabulary: Collection[str], location: PdfLocation | None = None
) -> PdfExcerpt:
    import pypdf  # heavy: only a PDF diagnosis needs it, not the API's start

    out = PdfExcerpt()
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            out.failed = "Encrypted"
            return out
        out.pages = len(reader.pages)
        for index, page in enumerate(reader.pages):
            positions: list[tuple[float, float, str]] = []
            text, rows = page_text(page, positions)
            out.pieces_per_page.append(len(positions))
            if location is None or index != location.page:
                continue
            out.page = index
            out.basis = location.basis
            if location.basis == "lines":
                lines = [t for line in text.splitlines() if (t := pdf_text(line))]
                nearby = range(
                    max(0, location.line - _AROUND), min(len(lines), location.line + _AROUND + 1)
                )
                out.lines = [
                    PdfLineExcerpt(
                        n,
                        [PdfPiece(None, None, mask_text(lines[n], vocabulary))],
                        n == location.line,
                    )
                    for n in nearby
                ]
                continue
            cell_rows = _cell_rows(positions)
            assert len(cell_rows) == len(rows)
            nearby = range(
                max(0, location.line - _AROUND),
                min(len(cell_rows), location.line + _AROUND + 1),
            )
            out.lines = [
                PdfLineExcerpt(
                    n,
                    [
                        PdfPiece(round(x, 1), y, mask_text(t, vocabulary))
                        for x, y, t in cell_rows[n][:_MAX_PIECES_PER_LINE]
                    ],
                    n == location.line,
                )
                for n in nearby
            ]
    except Exception as e:
        out.failed = type(e).__name__
    return out
