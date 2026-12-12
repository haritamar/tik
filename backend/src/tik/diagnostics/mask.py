"""Masking text the way `inspect-real-report` does by hand: nothing a person typed or a report
printed survives unless it is known vocabulary.

Rules (`mask_text`):

- A date becomes its layout: `DD/MM/YYYY`, `D/M/YY`, ISO `YYYY-MM-DD` (with a time:
  `YYYY-MM-DDTHH:MM:SS`), IBKR `YYYYMMDD`. A date-shaped group that isn't a calendar date (a
  month 13, `12345678`) is a number.
- A time `HH:MM[:SS]` becomes its layout.
- A number becomes its shape: every digit is `9`; thousands separators and the decimal point stay
  (`9,999.99`). Signs, parentheses, `%` and currency marks are punctuation and stay as they are.
- A word that mixes letters and digits (an ISIN, an account number with letters, `Q1`) becomes
  its shape with every digit `9` and every letter `A` (`IL0011234567` -> `AA9999999999`);
  neither its letters nor its digits survive.
- Any other text is cut into runs at structural punctuation (`@ : ; | / \\ = < > [ ] { } # & + ~ ^
  ? ! ( )` and line breaks). A run keeps its text only when `normalize_text(core)` (the run
  without the non-word characters at its ends) is in the vocabulary, compared as a whole;
  otherwise it is the mark U+2039 n U+203A (n being the core's length in characters). Runs
  without a letter (punctuation, spaces) stay as they are.

An email, a name or an account number is therefore never printed: an email falls apart at `@`
into runs that are not vocabulary. The weak point is a vocabulary word that happens to be
someone's name: vocabularies hold labels and headers only, never data.
"""

from __future__ import annotations

import calendar
import re
import string
from collections.abc import Collection, Iterable, Iterator

from tik.text import normalize_text

_TOKEN = re.compile(
    r"""
    (?P<dt>(?<!\d)(?P<dty>\d{4})-(?P<dtm>\d{2})-(?P<dtd>\d{2})(?P<dts>[T\ ])
      \d{2}:\d{2}(?P<dtsec>:\d{2})?(?P<dtfrac>\.\d+)?
      (?P<dtz>Z|[+-]\d{2}:?\d{2})?(?!\d))
  | (?P<dmy>(?<!\d)(?P<dmyd>\d{1,2})(?P<dmys>[/.\-])(?P<dmym>\d{1,2})(?P=dmys)
      (?P<dmyy>\d{4}|\d{2})(?!\d))
  | (?P<ymd>(?<!\d)(?P<ymdy>\d{4})(?P<ymds>[/.\-])(?P<ymdm>\d{1,2})(?P=ymds)
      (?P<ymdd>\d{1,2})(?!\d))
  | (?P<compact>(?<!\d)\d{8}(?!\d))
  | (?P<time>(?<!\d)\d{1,2}:\d{2}(?P<timesec>:\d{2})?(?!\d))
  | (?P<word>\w+)
    """,
    re.VERBOSE,
)
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_SPLIT = re.compile(r"([@:;|/\\=<>\[\]{}#&+~^?!()\t\r\n]+)")
_PLACEHOLDER = re.compile(r"\{\{.*?\}\}")
_WORD = re.compile(r"\w")


def _valid_date(year: int | None, month: int, day: int) -> bool:
    if not 1 <= month <= 12:
        return False
    # A two-digit year has no century; allow February 29 for it.
    return 1 <= day <= calendar.monthrange(year if year is not None else 2000, month)[1]


def _width(text: str, one: str, two: str) -> str:
    return one if len(text) == 1 else two


def _shape(text: str) -> str:
    return "".join("9" if c.isdigit() else c for c in text)


def _mixed_shape(text: str) -> str:
    return "".join("9" if c.isdigit() else "A" for c in text)


def _token(m: re.Match[str]) -> str:
    """The mask of a date or time match."""
    text = m.group()
    if m["dt"] is not None:
        if not _valid_date(int(m["dty"]), int(m["dtm"]), int(m["dtd"])):
            return _shape(text)
        zone = m["dtz"] or ""
        if zone and zone != "Z":
            zone = zone[0] + ("HH:MM" if ":" in zone else "HHMM")
        frac = "." + "f" * (len(m["dtfrac"]) - 1) if m["dtfrac"] else ""
        sec = ":SS" if m["dtsec"] else ""
        return f"YYYY-MM-DD{m['dts']}HH:MM{sec}{frac}{zone}"
    if m["dmy"] is not None:
        year = int(m["dmyy"]) if len(m["dmyy"]) == 4 else None
        if not _valid_date(year, int(m["dmym"]), int(m["dmyd"])):
            return _shape(text)
        s = m["dmys"]
        return (
            f"{_width(m['dmyd'], 'D', 'DD')}{s}{_width(m['dmym'], 'M', 'MM')}{s}"
            f"{'YYYY' if len(m['dmyy']) == 4 else 'YY'}"
        )
    if m["ymd"] is not None:
        if not _valid_date(int(m["ymdy"]), int(m["ymdm"]), int(m["ymdd"])):
            return _shape(text)
        s = m["ymds"]
        return f"YYYY{s}{_width(m['ymdm'], 'M', 'MM')}{s}{_width(m['ymdd'], 'D', 'DD')}"
    if m["compact"] is not None:
        year, month, day = int(text[:4]), int(text[4:6]), int(text[6:])
        return (
            "YYYYMMDD" if 1900 <= year <= 2100 and _valid_date(year, month, day) else _shape(text)
        )
    if m["time"] is not None:
        return _width(text.split(":")[0], "H", "HH") + ":MM" + (":SS" if m["timesec"] else "")
    return _shape(text)  # pragma: no cover - `_tokens` passes only date and time matches here


def _core(run: str) -> tuple[str, str, str]:
    """(leading, core, trailing): the run without the non-word characters at its ends."""
    letters = [m.start() for m in _WORD.finditer(run)]
    if not letters:
        return run, "", ""
    start, end = letters[0], letters[-1] + 1
    return run[:start], run[start:end], run[end:]


# Raw characters that may be printed as they are: whitespace, ASCII punctuation, currency signs,
# percent, typographic quotes and dashes, and Hebrew punctuation (geresh, gershayim, maqaf, sof
# pasuq). Any other character that is not a word character (circled or emoji letters, Braille,
# a combining mark) is hidden in a mark of its own, since it can spell a name.
_RAW_OK = frozenset(
    string.punctuation
    + string.whitespace
    + "\u20aa\u20ac\u00a3\u00a5\u00a2\u00a0"  # ₪ € £ ¥ ¢ and a no-break space
    + "\u05be\u05c0\u05c3\u05f3\u05f4"  # maqaf, paseq, sof pasuq, geresh, gershayim
    + "\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f\u2013\u2014\u2026\u2022"
    + "\u2039\u203a"  # the mark's own quotes, so a mark in a vocabulary-less text stays a mark
)
_MAX_TEXT = 5000  # longer text: the rest is only counted


def _safe_raw(part: str) -> str:
    out: list[str] = []
    hidden = 0
    for c in part:
        if c in _RAW_OK:
            if hidden:
                out.append(f"\u2039{min(hidden, 9999)}\u203a")
                hidden = 0
            out.append(c)
        else:
            hidden += 1
    if hidden:
        out.append(f"\u2039{min(hidden, 9999)}\u203a")
    return "".join(out)


def _tokens(text: str) -> Iterator[tuple[int, int, str]]:
    """Dates, times, numbers and mixed words, as (start, end, masked), in order."""
    scan = 0
    while m := _TOKEN.search(text, scan):
        if m["word"] is None:
            yield m.start(), m.end(), _token(m)
            scan = m.end()
            continue
        word = m.group()
        has_digit = any(c.isdigit() for c in word)
        if not has_digit:
            scan = m.end()  # plain text, not a token
        elif word.isdigit():
            num = _NUMBER.match(text, m.start())
            end = max(num.end(), m.end()) if num else m.end()
            yield m.start(), end, _shape(text[m.start() : end])
            scan = end
        elif any(c.isalpha() for c in word):
            yield m.start(), m.end(), _mixed_shape(word)
            scan = m.end()
        else:  # digits with underscores or other numeric marks (Ⅻ, ½): nothing kept but `_`
            yield (
                m.start(),
                m.end(),
                "".join("9" if c.isdigit() else "_" if c == "_" else "A" for c in word),
            )
            scan = m.end()


def _pieces(text: str) -> Iterator[tuple[str, str, str]]:
    """Cut into ("raw", text, "") kept as is, ("run", core, original) text to check against
    the vocabulary, and ("tok", masked, "") masked tokens."""
    pos = 0
    for start, end, masked in [*_tokens(text), (len(text), len(text), None)]:
        for part in _SPLIT.split(text[pos:start]):
            if not part:
                continue
            if _SPLIT.fullmatch(part):
                yield "raw", part, ""
                continue
            lead, core, trail = _core(part)
            if lead:
                yield "raw", _safe_raw(lead), ""
            if core:
                yield "run", normalize_text(core), core
            if trail:
                yield "raw", _safe_raw(trail), ""
        if masked is None:
            break
        yield "tok", masked, ""
        pos = end


def mask_text(text: str, vocabulary: Collection[str]) -> str:
    rest = len(text) - _MAX_TEXT
    out = []
    for kind, value, original in _pieces(text[:_MAX_TEXT]):
        if kind == "run":
            out.append(value if value in vocabulary else f"\u2039{min(len(original), 9999)}\u203a")
        else:
            out.append(value)
    if rest > 0:
        out.append(f"\u2039{min(rest, 9999)}\u203a")
    return "".join(out)


def vocabulary(strings: Iterable[str]) -> frozenset[str]:
    """The runs of these strings, split exactly as `mask_text` splits, without any run holding a
    digit. `{{placeholder}}` parts of a locale string cut it like punctuation."""
    words: set[str] = set()
    for label in strings:
        for kind, value, _ in _pieces(_PLACEHOLDER.sub("|", label)):
            if kind == "run" and not any(c.isdigit() for c in value):
                words.add(value)
    return frozenset(words)
