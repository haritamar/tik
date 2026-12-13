"""Feedback: what a saved item may hold. Shared by the API and the CLI.

The user's note is theirs, kept as written. Everything else that came from the screen is
reduced here, whatever the browser already did: the element's text and label are masked, and
URL params are kept only when they are a known name with a valid value.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any

import tik
from tik.diagnostics import mask_text, vocabulary

log = logging.getLogger(__name__)
_OPEN, _CLOSE = "\u2039", "\u203a"  # the quotes around a length marker
# What masking itself prints and masking again must leave alone: a length marker, and exactly the
# date and time layouts `mask_text` can emit (day, month, year, hour, ... as letters).
_D, _M = "D{1,2}", "M{1,2}"
_DATE_TIME = (
    r"(?:YYYY-MM-DD[T ]HH:MM(?::SS)?(?:\.f+)?(?:Z|[+-]HH:MM|[+-]HHMM)?"  # the longest first
    rf"|{_D}(?P<s1>[/.-]){_M}(?P=s1)(?:YYYY|YY)"  # DD/MM/YYYY, D.M.YY, ...
    rf"|YYYY(?P<s2>[/.-]){_M}(?P=s2){_D}"  # YYYY-MM-DD, YYYY/M/D
    r"|YYYYMMDD"
    r"|HH?:MM(?::SS)?)"
)
_PROTECTED = re.compile(rf"{_OPEN}\d{{1,4}}{_CLOSE}|(?<!\w){_DATE_TIME}(?!\w)")
_I18N = Path(tik.__file__).resolve().parents[3] / "frontend" / "src" / "i18n"


def _strings(node: object) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)


@cache
def ui_vocabulary() -> frozenset[str]:
    """The app's own wording: the values of the frontend's locale files. Empty (so everything
    is masked) when they can't be read, as in an install without the frontend."""
    strings: list[str] = []
    for name in ("he.json", "en.json"):
        try:
            strings.extend(_strings(json.loads((_I18N / name).read_text(encoding="utf-8"))))
        except (OSError, ValueError):
            log.warning("locale file %s not found: screen text will be fully masked", name)
    # Runs of one or two characters (a name such as "Or", Hebrew initials) are never kept.
    return frozenset(w for w in vocabulary(strings) if len(w) > 2)


def _key_paths(node: object, prefix: str = "") -> Iterator[str]:
    if isinstance(node, dict):
        for name, value in node.items():
            yield from _key_paths(value, f"{prefix}.{name}" if prefix else str(name))
    elif prefix:
        yield prefix


_PLURAL = re.compile(r"_(zero|one|two|few|many|other)$")


@cache
def translation_keys() -> frozenset[str]:
    """The real translation keys: the flattened paths of the locale files (a plural form also
    under its base key). Empty when the files can't be read, so no key is accepted."""
    keys: set[str] = set()
    for name in ("he.json", "en.json"):
        try:
            tree = json.loads((_I18N / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for path in _key_paths(tree):
            keys.add(path)
            keys.add(_PLURAL.sub("", path))
    return frozenset(keys)


LONG_DIGITS = re.compile(r"\d{4}")  # an id, a year or an amount has no place in a path


def remask_ui_text(text: str) -> str:
    """Screen text reduced to its shape by `mask_text`: dates and numbers to their shape,
    anything that isn't the app's own wording to its length. Masking it again changes nothing."""

    # Combining marks (Hebrew points, accents) belong to their letter: drop them so a pointed
    # word is one run, as long as its plain form.
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    vocab = ui_vocabulary()
    out: list[str] = []
    pos = 0
    for m in _PROTECTED.finditer(text):
        out.append(mask_text(text[pos : m.start()], vocab))
        out.append(m.group())
        pos = m.end()
    out.append(mask_text(text[pos:], vocab))
    return "".join(out)


def mask_element(element: Mapping[str, Any] | None) -> dict[str, str] | None:
    """The picked element as stored: label and text re-masked; the key kept only when it is a
    real translation key and the path only without a run of four digits; the role as sent (an
    identifier, checked by the schema). Empty values are dropped."""
    if element is None:
        return None
    out: dict[str, str] = {}
    for name, value in element.items():
        if not isinstance(value, str) or not value:
            continue
        if name in ("label", "text"):
            out[name] = remask_ui_text(value)
        elif (name == "key" and value not in translation_keys()) or (
            name == "path" and LONG_DIGITS.search(value)
        ):
            continue
        else:
            out[name] = value
    return out or None


_RANGES = ("1y", "3y", "5y", "all")
_ID = re.compile(r"[1-9][0-9]{0,9}")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _id(value: str) -> int | None:
    return int(value) if _ID.fullmatch(value) else None


def _iso_date(value: str) -> str | None:
    if not _ISO_DATE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _enum(*allowed: str) -> Callable[[str], str | None]:
    return lambda value: value if value in allowed else None


# The URL params the frontend uses (pages/routeParams.ts): Home's chart range, Returns' scope,
# account, open security and its account, the growth chart's range, and `past` (one per page).
_PARAMS: dict[str, Callable[[str], str | int | None]] = {
    "range": _enum(*_RANGES),
    "from": _iso_date,
    "to": _iso_date,
    "growth": _enum(*_RANGES),
    "growthFrom": _iso_date,
    "growthTo": _iso_date,
    "scope": _enum("all", "investments", "retirement"),
    "account": _id,
    "security": _id,
    "in": _id,
    "past": _enum("1"),
}


# Set by tik, never by the sender (`clean_params` drops it), on what comes from the demo: its data
# is invented, and the link to the portfolio goes with the next build (`tik.demo.delete`).
FROM_DEMO = "demo"


def clean_params(raw: Mapping[str, str]) -> dict[str, str | int]:
    """The known params with valid values; anything else is dropped. The search text `q` is
    kept as its length only (it can name anything)."""
    out: dict[str, str | int] = {}
    for name, value in raw.items():
        if name == "q":
            out["q_len"] = len(value)
        elif (check := _PARAMS.get(name)) is not None and (clean := check(value)) is not None:
            out[name] = clean
    return out
