"""Making an account that no file makes: the function behind `createAccount`, which approving an
assistant's proposal calls too (docs/plan/21-connector-for-ai-assistants.md, "A new account"), and
which of the portfolio's accounts a new one may be."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import AccountKind, Institution
from tik.db.models import Account
from tik.ingest.queue import mark_previews_due
from tik.ingest.staging import ACCOUNT_DEFAULTS
from tik.text import normalize_text

LEAST_PART = 4  # characters of a number that say it may be the end of a longer one


class AccountError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def kind_at(institution: Institution, kind: AccountKind | None) -> AccountKind:
    """The kind an account there has: the only one, or the one that was chosen."""
    only = ACCOUNT_DEFAULTS[institution][0]
    if only is None:
        if kind is None:
            raise AccountError("account_kind_required", "choose the account kind")
        return kind
    if kind not in (None, only):
        raise AccountError("account_kind_fixed", f"{institution} accounts are {only}")
    return only


def holder_of(
    session: Session, portfolio_id: int, institution: Institution, number: str | None
) -> Account | None:
    """The portfolio's account with this number: another portfolio's is as if it didn't exist."""
    if number is None:
        return None
    return session.scalar(
        select(Account).where(
            Account.portfolio_id == portfolio_id,
            Account.institution == institution,
            Account.external_account_no == number,
        )
    )


def add_account(
    session: Session, portfolio_id: int, *, institution: Institution, name: str,
    kind: AccountKind | None, number: str | None,
) -> Account:  # fmt: skip
    """The caller holds the portfolio's lock."""
    is_kind = kind_at(institution, kind)
    if holder_of(session, portfolio_id, institution, number) is not None:
        raise AccountError("account_number_taken", f"account number {number} is in use")
    _, cash_model, currency = ACCOUNT_DEFAULTS[institution]
    account = Account(portfolio_id=portfolio_id, institution=institution,
                      external_account_no=number, display_name=name, account_kind=is_kind,
                      cash_model=cash_model, base_currency=currency)  # fmt: skip
    session.add(account)
    session.flush()
    # The account question of the staged files with no account lists it now.
    mark_previews_due(session, portfolio_id, accountless=True)
    return account


@dataclass(frozen=True)
class Alike:
    """An account of the portfolio's that a new one may be."""

    account_id: int
    name: str
    number: str | None
    same_name: bool
    like_number: bool  # the same but for its dashes, spaces or branch
    taken: bool  # exactly the same number, which two accounts of one institution can't have


def name_key(name: str) -> str:
    return normalize_text(name).casefold()


def _like(one: str | None, other: str | None) -> bool:
    """Whether two numbers can be one, written otherwise: a document may leave out the branch."""
    short, long = sorted(
        ("".join(c for c in (n or "").casefold() if c.isalnum()) for n in (one, other)), key=len
    )
    return bool(short) and (short == long or (len(short) >= LEAST_PART and long.endswith(short)))


def alike(
    session: Session, portfolio_id: int, *, institution: Institution, name: str, number: str | None
) -> list[Alike]:
    """The portfolio's accounts at the institution with the same name, or what may be the same
    number."""
    found = []
    for a in session.scalars(
        select(Account)
        .where(Account.portfolio_id == portfolio_id, Account.institution == institution)
        .order_by(Account.id)
    ):
        named = name_key(a.display_name) == name_key(name)
        taken = number is not None and a.external_account_no == number
        numbered = taken or _like(number, a.external_account_no)
        if named or numbered:
            found.append(Alike(a.id, a.display_name, a.external_account_no, named, numbered, taken))
    return found
