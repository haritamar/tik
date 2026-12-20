"""What a person may allow an assistant to do: each a permission of its own, and an OAuth scope."""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum

from tik.db.enums import Role


class Permission(StrEnum):
    READ = "read"  # what preparing data needs: always part of a connection
    DETAILS = "details"  # balances, returns, transactions, account numbers
    PREPARE = "prepare"  # data and answers that a person approves in tik
    SETTINGS = "settings"  # an account's name, how often its report is expected


# What each role could ever allow. The consent page offers those of them that a tool needs today
# (`OFFERED`); the others come with the tools that need them.
OF_ROLE = {
    Role.VIEW: frozenset({Permission.READ, Permission.DETAILS}),
    Role.MANAGE: frozenset(Permission),
}
OFFERED = (Permission.READ, Permission.DETAILS, Permission.PREPARE)

# Asks for a refresh token. tik always gives one, so it is only accepted and named back: an
# assistant may look for it before it trusts that it stays connected.
OFFLINE = "offline_access"


def parse(text: str) -> frozenset[Permission]:
    """The permissions a text names; what this version doesn't know is left out (a later one's,
    after going back a release)."""
    known = {p.value: p for p in Permission}
    return frozenset(known[word] for word in text.split() if word in known)


def write(permissions: Iterable[Permission]) -> str:
    """As stored and as a token's answer names them, in one order."""
    given = set(permissions)
    return " ".join(p for p in Permission if p in given)
