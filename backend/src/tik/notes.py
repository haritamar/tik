"""Messages that reach the UI: a code and parameters the frontend translates, with the English
text kept for the CLI and as the fallback for a code the frontend doesn't know.

A `Note` is a `str` (its English text), so code that prints or compares the text is unchanged;
the API sends it as `{code, params, text}`. Parameters are plain strings and integers: dates as
ISO strings, money and quantities as decimal strings, a security as `security_id` and
`security_name` (the UI links the name to the security's details). Never put a CLI command in a
parameter or in a message the UI shows (see "Product principles" in AGENTS.md)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

Param = str | int


def _plain(value: object) -> Param:
    if isinstance(value, bool):
        raise TypeError("a note parameter is a string or an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


class Note(str):
    """An English message with the code and parameters the UI translates it from."""

    code: str
    params: dict[str, Param]

    def __new__(cls, code: str, text: str, **params: object) -> Note:
        note = super().__new__(cls, text)
        note.code = code
        note.params = {k: _plain(v) for k, v in params.items() if v is not None}
        return note

    def with_params(self, **params: object) -> Note:
        """The same note with more parameters (a security's id, found at staging)."""
        return Note(self.code, str(self), **{**self.params, **params})


def note_of(error: BaseException, account: str | None = None) -> Note:
    """The note an analytics or market error carries (an uncoded one is a generic "problem"),
    with the account it concerns put in front of its text and in its parameters."""
    found = getattr(error, "note", None)
    note = found if isinstance(found, Note) else Note("problem", str(error))
    if account is None:
        return note
    return Note(note.code, f"{account}: {note}", **{**note.params, "account": account})
