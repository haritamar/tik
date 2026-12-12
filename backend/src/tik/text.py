"""String normalization shared by parsers and action mappings.

Institutions spell the same label with different quote marks and spacing, so every comparison
goes through `normalize_text` first.
"""

from __future__ import annotations

import re

_WHITESPACE = re.compile(r"\s+")
# Every character `normalize_text` turns into a plain space (what `\s` matches, besides the
# space itself), for the same spelling done in SQL.
SPACE_MARKS = tuple(c for c in map(chr, range(0x10000)) if c != " " and _WHITESPACE.fullmatch(c))
# Gershayim, typographic double quotes and a doubled apostrophe all mean a double quote.
DOUBLE_QUOTE_MARKS = "\u05f4\u201c\u201d\u201e\u201f\u2033"
_DOUBLE_QUOTES = re.compile(f"''|[{DOUBLE_QUOTE_MARKS}]")
# Geresh and typographic single quotes mean an apostrophe.
SINGLE_QUOTE_MARKS = "\u05f3\u2018\u2019\u201a\u201b\u2032"
_SINGLE_QUOTES = re.compile(f"[{SINGLE_QUOTE_MARKS}]")


def strip_nul(value: str) -> str:
    """Postgres text refuses NUL: a stray one in a cell or a request never reaches the database."""
    return value.replace("\x00", "")


def clean_file_name(name: str, limit: int = 500) -> str:
    """An upload's name as it is stored: no NUL, and cut to the column's length keeping the
    extension."""
    name = strip_nul(name)
    if len(name) <= limit:
        return name
    dot = name.rfind(".")
    ext = name[dot:] if dot > 0 and len(name) - dot <= 16 else ""
    return name[: limit - len(ext)] + ext


# The Capital Market Authority's track files write `&` as `1;` ("S1;P500" is S&P500).
# Only between letters: a digit before it may be a number that ends in 1.
_TRACK_AMPERSAND = re.compile(r"(?<=[^\W\d_])1;(?=[^\W\d_])")


def track_label(name: str) -> str:
    """A pension or gemel track's name as shown and compared; the stored one is the file's."""
    return _TRACK_AMPERSAND.sub("&", name)


def normalize_text(value: str) -> str:
    value = strip_nul(value)
    value = _DOUBLE_QUOTES.sub('"', value)
    value = _SINGLE_QUOTES.sub("'", value)
    return _WHITESPACE.sub(" ", value).strip()
