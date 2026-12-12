"""Whether a security's number is TASE's.

A broker gives a foreign-currency security a number of its own (Otsar's 8 digits, old#547), which
may happen to equal a real TASE number. Only a shekel security's number (or one whose currency
is unknown) is read as TASE's: in the TASE catalogs, Maya and the TASE site.
"""

from __future__ import annotations

from tik.db.models import Security


def is_tase_number(number: str | None, currency: str | None) -> bool:
    """True when `number` (a security's number, with its currency) is a TASE number."""
    return (number or "").isdigit() and currency in (None, "ILS")


def tase_number(security: Security) -> str | None:
    """The security's TASE number, or None when it has none or its number is a broker's own."""
    number = security.tase_number
    return number if is_tase_number(number, security.currency) else None
