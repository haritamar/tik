"""Which account a staged file belongs to: decided without asking where tik can know, so the CLI
and the API ask the user only what's left."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik.db.enums import AccountKind, ImportStatus, Institution
from tik.db.models import Account, CashSnapshot, HoldingsSnapshot, Import, QuietPeriod, Transaction
from tik.importers.base import is_mortgage
from tik.importers.manual import MANUAL_PREFIX
from tik.ingest.account_match import Match, may_take_number, other_product
from tik.ingest.queue import mark_previews_due
from tik.ingest.staging import ACCOUNT_DEFAULTS, CREATED_ACCOUNT, ImportService, Preview

log = logging.getLogger(__name__)

DEFAULT_NAMES = {
    Institution.OTSAR: "Otsar Ha-Hayal",
    Institution.EXCELLENCE: "Excellence",
    Institution.SPARK: "Spark",
    Institution.KRAKEN: "Kraken",
    Institution.PHOENIX: "Phoenix",
    Institution.IBKR: "Interactive Brokers",
    Institution.CLAL: "Clal",
}
MATCH_REASONS = {
    "number": "its account number is this account's",
    "running balance": "its running balance continues this account's",
    "balances": "the balances it states meet this account's",
    "fingerprints": "it shares its overlapping rows with this account",
    "quantities": "its quantities are this account's",
}
# Matches that only look like the account: the user confirms them.
CONFIRM_REASONS = {
    "securities": "It holds the same securities.",
    "fund": "It's for the same fund, but starts at a balance none of its reports ended at.",
}


class Decision(StrEnum):
    ASSIGN = "assign"  # one confident match: this account
    CREATE = "create"  # nothing else could hold it: a new account
    CONFIRM = "confirm"  # looks like one account (the same securities or fund only): ask first
    CHOOSE = "choose"  # several candidates: the user picks one, or a new account


@dataclass
class Assignment:
    decision: Decision
    match: Match | None = None  # ASSIGN and CONFIRM
    # CONFIRM and CHOOSE: the institution's accounts, and each match's share of overlapping rows
    candidates: list[Account] = field(default_factory=list)
    scores: dict[int, float] = field(default_factory=dict)


def needs_kind(institution: Institution) -> bool:
    """Only Spark offers several kinds of account, and nothing in its files says which."""
    return institution in ACCOUNT_DEFAULTS and ACCOUNT_DEFAULTS[institution][0] is None


def may_create(imp: Import) -> bool:
    """Whether a file can make its account: a property is added with its details first."""
    return imp.institution in ACCOUNT_DEFAULTS and not is_mortgage(imp.parser_version)


def default_name(
    institution: Institution, kind: AccountKind | None, account_name: str | None = None
) -> str:
    """The file's own name for the account when it has one (a pension fund's name), else the
    institution's, with the kind when the institution offers several."""
    if account_name:
        return account_name
    name = DEFAULT_NAMES[institution]
    if needs_kind(institution) and kind is not None and kind is not AccountKind.BROKERAGE:
        name = f"{name} {kind.value.replace('_', ' ').title()}"
    return name


def decide(service: ImportService, imp_id: int, preview: Preview) -> Assignment:
    """For a file with no account yet. A numbered file whose number no account has gets a new
    one, unless an account there has no number, or a typed one like it: then the user chooses. For
    a file with no number, a single confident match is used, unless it only shares securities
    (accounts of different kinds often hold the same index fund); otherwise the user chooses."""
    session = service.session
    imp = service._import(imp_id)
    numbered = bool(service._summary(imp).get("external_account_no"))
    typed = (imp.parser_version or "").startswith(MANUAL_PREFIX)  # a number typed by hand
    of_kind = (
        Account.account_kind == AccountKind.PROPERTY
        if is_mortgage(imp.parser_version)  # a bank's report, of a property
        else Account.institution == preview.institution
    )
    accounts = list(
        session.scalars(
            select(Account)
            .where(Account.portfolio_id == service.portfolio_id, of_kind)
            .order_by(Account.id)
        )
    )
    if numbered and not (typed and accounts):
        # The number is authoritative. An account can have got it since the file was read.
        number = service._summary(imp)["external_account_no"]
        holder = next((a for a in accounts if a.external_account_no == number), None)
        if holder is not None:
            return Assignment(Decision.ASSIGN, Match(holder.id, 1.0, "number", confident=True))
        # One added by hand, or proposed by an assistant, before any report of it.
        accounts = [a for a in accounts if may_take_number(session, a, number)]
        if not accounts:
            return Assignment(Decision.CREATE)
        return Assignment(Decision.CHOOSE, candidates=accounts)
    # A managers' insurance policy and a pension fund of one company never share an account.
    accounts = [a for a in accounts if not other_product(session, a.id, preview.account_name)]
    scores = {m.account_id: m.score for m in preview.matches}
    confident = [m for m in preview.matches if m.confident]
    if len(confident) == 1:
        (match,) = confident
        if match.method not in CONFIRM_REASONS:
            return Assignment(Decision.ASSIGN, match)
        return Assignment(Decision.CONFIRM, match, accounts, scores)
    if not accounts and may_create(imp):
        return Assignment(Decision.CREATE)
    return Assignment(Decision.CHOOSE, candidates=accounts, scores=scores)


def drop_created_account(session: Session, imp: Import) -> None:
    """Remove the account made for a file that isn't imported, so the next try decides again (a
    kept empty account would look like a candidate, and `--yes` would stop on it). Only that
    account, and only while nothing else uses it: another session may have created others
    meanwhile, or put a file in this one."""
    account_id = (imp.summary_json or {}).get(CREATED_ACCOUNT)
    account = session.get(Account, account_id) if account_id else None
    if account is None:
        return
    others = select(Import.id).where(
        Import.account_id == account.id,
        Import.id != imp.id,
        Import.status != ImportStatus.DISCARDED,
    )
    if session.scalar(others) is not None:
        return  # another file uses it now
    for model in (Transaction, HoldingsSnapshot, CashSnapshot, QuietPeriod):
        if session.scalar(select(model.id).where(model.account_id == account.id).limit(1)):
            return  # something else hangs on it (a derived arrival, a quiet period)
    try:
        with session.begin_nested():
            for other in session.scalars(select(Import).where(Import.account_id == account.id)):
                other.account_id = None
            session.flush()
            session.delete(account)
        # The account question of the files with no account no longer lists it.
        mark_previews_due(session, imp.portfolio_id, accountless=True, except_id=imp.id)
    except IntegrityError:
        log.warning("kept account %s: other rows still refer to it", account.id)
