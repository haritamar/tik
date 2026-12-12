"""Where in a file a parser was when it failed. Parsers set one around their row and line loops;
the readers in this package use it to choose what to excerpt. Positions are 0-based."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from xml.etree import ElementTree as ET


@dataclass(frozen=True)
class GridLocation:
    """A row of a sheet. `row` is the raw 0-based index of the row as `csv.reader`, the xlsx
    reader or xlrd return it, blank rows included (the index into `Sheet.rows`). `member` names
    the file inside a zip (required to get any rows out of a zip); `sheet` the worksheet (None:
    the first; a name that isn't found gives no rows)."""

    row: int
    sheet: str | None = None
    column: int | None = None
    member: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "grid",
            "member": self.member,
            "sheet": self.sheet,
            "row": self.row,
            "column": self.column,
        }


@dataclass(frozen=True)
class PdfLocation:
    """A line on a page of a PDF, 0-based, in one of two numberings (`basis`) that match what
    the parsers read:

    - "cells": `line` indexes that page's rows as `importers.base.page_text` returns them
      (what `ReportFile.pdf_cells` flattens across pages): the pieces of text grouped by
      `round(y, 1)`, in the order their lines first appear, pieces kept when `pdf_text` keeps
      them. The excerpt shows those pieces masked, with their x and y positions.
    - "lines": `line` indexes that page's non-empty `extract_text().splitlines()` after
      `pdf_text` (what `ReportFile.pdf_lines` flattens across pages). The excerpt shows those
      lines masked, with no positions.

    `pdf_cells` and `pdf_lines` are global across pages: a parser holding a global index maps
    it with `from_global` and the per-page counts (`len(rows)` or the number of non-empty lines
    of each page, in page order).
    """

    page: int
    line: int
    basis: Literal["cells", "lines"] = "cells"

    @classmethod
    def from_global(
        cls, basis: Literal["cells", "lines"], index: int, per_page: Sequence[int]
    ) -> PdfLocation | None:
        """The page and line of a global index, or None when it is beyond the pages."""
        if index < 0:
            return None
        for page, count in enumerate(per_page):
            if index < count:
                return cls(page, index, basis)
            index -= count
        return None

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "pdf", "page": self.page, "line": self.line, "basis": self.basis}


@dataclass(frozen=True)
class XmlLocation:
    """An element as the child indexes leading to it from the root (see `of`)."""

    path: tuple[int, ...]

    @classmethod
    def of(cls, root: ET.Element, element: ET.Element) -> XmlLocation | None:
        """The location of `element` below `root`, or None when it isn't below it."""
        parents = {child: parent for parent in root.iter() for child in parent}
        path: list[int] = []
        node = element
        while node is not root:
            parent = parents.get(node)
            if parent is None:
                return None
            path.append(list(parent).index(node))
            node = parent
        return cls(tuple(reversed(path)))

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "xml", "path": list(self.path)}


@dataclass(frozen=True)
class JsonLocation:
    """Keys and list indexes leading to a value."""

    path: tuple[str | int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "json", "path": list(self.path)}


Location = GridLocation | PdfLocation | XmlLocation | JsonLocation
