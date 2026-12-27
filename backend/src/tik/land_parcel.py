"""Where a home in Israel is in the land registry: its block, parcel and sub-parcel (גוש, חלקה, תת
חלקה), as `10001-20-3`, or `10001-20` where there is no sub-parcel or it isn't known (#362).

Two homes with one block and parcel are in the same building (or on the same plot). `10001-20-3`
is one flat in it."""

from __future__ import annotations

import re

# As stored and as the API gives it: whole numbers above zero, with no zeros before them.
STORED = r"^[1-9][0-9]{0,5}-[1-9][0-9]{0,4}(-[1-9][0-9]{0,4})?$"

_WRITTEN = re.compile(
    r"0*([1-9][0-9]{0,5})\s*[-/]\s*0*([1-9][0-9]{0,4})(?:\s*[-/]\s*(0+|0*[1-9][0-9]{0,4}))?"
)


def read_parcel(text: str) -> str | None:
    """The parcel as stored, from how a list of deals or a person writes it (`10001-0020-003`); a
    sub-parcel of zeros is none. None when it isn't two or three whole numbers."""
    found = _WRITTEN.fullmatch(text.strip())
    if found is None:
        return None
    return "-".join(str(int(n)) for n in found.groups() if n is not None and int(n))


def same_building(a: str | None, b: str | None) -> bool:
    """Whether both are known, with the same block and parcel."""
    return a is not None and b is not None and a.split("-")[:2] == b.split("-")[:2]


def same_home(a: str | None, b: str | None) -> bool:
    """Whether both name the same sub-parcel. Without one it can't be told: some buildings have one
    parcel for all their homes."""
    return a is not None and a == b and a.count("-") == 2
