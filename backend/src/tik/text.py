"""String normalization shared by parsers and action mappings.

Institutions spell the same label with different quote marks and spacing, so every comparison
goes through `normalize_text` first.
"""

from __future__ import annotations

import html
import re
import unicodedata
from html.entities import html5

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


def one_line(value: str) -> str:
    """A name on one line, with nothing that hides or turns text round."""
    shown = "".join(" " if unicodedata.category(c).startswith("C") else c for c in value)
    return " ".join(shown.split())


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


# An HTML entity, closed by its semicolon: "AT&T" or "R&LT" without one is the name's own text. The
# digits are bounded, as the number comes from a file.
_ENTITY = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|([A-Za-z][A-Za-z0-9]{1,31}));")


def decode_entities(name: str) -> str:
    """A security's name with the HTML entities some reports leave in it as their characters
    ("R&amp;D" is R&D). One pass: what a decoded name says is never decoded again here."""

    def character(match: re.Match[str]) -> str:
        known = match[1] is None or f"{match[1]};" in html5
        return html.unescape(match[0]) if known else match[0]

    decoded = _ENTITY.sub(character, name)
    if decoded == name:
        return name
    return normalize_text(decoded) or name


def plain_name(name: str) -> str:
    """A security's name for comparing: normalized, without the invisible direction marks that
    TASE's Hebrew names carry (they are for showing only)."""
    return normalize_text("".join(c for c in name if unicodedata.category(c) != "Cf"))


RIGHT_TO_LEFT_MARK = "\u200f"


def hebrew_list_name(cell: str) -> str:
    """A name in one of TASE's or Maya's Hebrew lists, normalized as tik keeps and shows it. These
    names are typed to read well only in a right-to-left line ("(S&P 500 (4D" shows as a closed
    pair of brackets there), and some carry marks for it, which stay. One that starts with a
    Latin word gets a mark at its start, so it keeps that direction wherever it is isolated
    (`<bdi>` takes the direction of the first letter)."""
    name = re.sub(f"{RIGHT_TO_LEFT_MARK}+", RIGHT_TO_LEFT_MARK, normalize_text(cell))
    letters = [d for c in name if (d := unicodedata.bidirectional(c)) in ("L", "R", "AL")]
    plain = plain_name(name)
    if not any(unicodedata.bidirectional(c) == "R" for c in plain):
        return plain  # no Hebrew in it
    return name if letters[0] == "R" else RIGHT_TO_LEFT_MARK + name


def normalize_text(value: str) -> str:
    value = strip_nul(value)
    value = _DOUBLE_QUOTES.sub('"', value)
    value = _SINGLE_QUOTES.sub("'", value)
    return _WHITESPACE.sub(" ", value).strip()
