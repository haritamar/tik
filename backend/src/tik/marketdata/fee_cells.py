"""How fee cells in public fund files are read: one rule for Maya price files and the TASE
fund catalog. A fee is percent points (at most 3 integer digits); an empty cell or a
placeholder (a dash of any kind, "n/a") is unknown, never 0."""

from __future__ import annotations

import re

FEE_NUMBER = re.compile(r"\d{1,3}(\.\d{1,12})?")
FEE_PLACEHOLDER = re.compile(r"[-\u2010-\u2015\u2212]+|n/a", re.IGNORECASE)


def is_unknown(cell: str) -> bool:
    """An empty cell or a placeholder: a fee the file doesn't give."""
    cell = cell.strip()
    return not cell or FEE_PLACEHOLDER.fullmatch(cell) is not None
