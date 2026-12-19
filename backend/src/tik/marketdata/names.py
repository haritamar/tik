"""The name tik shows for a security, in each of the UI's languages.

See docs/plan/12-user-interface.md, "Security names". A report's name is often a truncated
abbreviation, so a security that TASE's lists have is shown by its official name there:

- an ETF by its full name, in Hebrew and in English;
- a share by its Hebrew name;
- a mutual fund or a foreign ETF by its Hebrew name only when that is longer than the report's:
  those lists cut the name at 25 characters.

Wherever the lists have no name in a language, the report's name is shown, never the other
language's. `Security.name` stays the report's: nothing here is stored, so a new catalog applies
by itself. Only a TASE number is looked up (`tase_number`), never a broker's own, a name or an
ISIN.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from tik.db.models import Security
from tik.marketdata import catalog, fund_catalog
from tik.marketdata.tase import tase_number
from tik.text import plain_name


@dataclass(frozen=True)
class DisplayNames:
    he: str
    en: str


def display_names(security: Security) -> DisplayNames:
    """The security's name to show in Hebrew and in English."""
    reported = security.name
    # An unknown currency may hide a broker's own number (a foreign security in Excellence's
    # holdings report), and a name of another security would mislead whoever answers for it.
    number = tase_number(security) if security.currency is not None else None
    if number is None:
        return DisplayNames(reported, reported)
    fund = fund_catalog.lookup(number)
    if fund is None:
        return DisplayNames(catalog.share_name(number) or reported, reported)
    if fund.kind == fund_catalog.ETF:
        return DisplayNames(fund.name_he or reported, fund.name_en or reported)
    name = fund.name_he or ""
    longer = len(plain_name(name)) > len(plain_name(reported))
    return DisplayNames(name if longer else reported, reported)


def shown_as(securities: Iterable[Security], needle: str) -> set[int]:
    """The securities one of whose shown names, or the report's, contains `needle` (a
    `plain_name`, lower case)."""
    return {
        s.id
        for s in securities
        for names in [display_names(s)]
        if any(needle in plain_name(n).lower() for n in (names.he, names.en, s.name))
    }
