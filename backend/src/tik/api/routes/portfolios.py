"""Portfolios and their accounts."""

from __future__ import annotations

import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks
from sqlalchemy import select
from sqlalchemy import text as sql
from sqlalchemy.orm import Session

from tik import access, account_changes, user_keys
from tik.access import lock_portfolio, name_taken, portfolios, role_in
from tik.analytics.classification import ira_accounts
from tik.api.deps import (
    DatabaseDep,
    PortfolioDep,
    SessionDep,
    SettingsDep,
    UserDep,
    WritablePortfolioDep,
    WritableSessionDep,
    WritableUserDep,
)
from tik.api.errors import ApiError, not_found
from tik.api.guard import NoRebuild
from tik.api.import_queue import kick_if_work
from tik.api.schemas import (
    AccountIn,
    AccountOut,
    AccountPatch,
    AssistantChangeOut,
    Id,
    PortfolioIn,
    PortfolioOut,
    PortfolioPatch,
)
from tik.db.enums import AccountSetting, Role
from tik.db.models import Account, ConnectorChange, Portfolio, Transaction, User
from tik.ingest.fetch import fetchable, has_api, may_fetch_hosted
from tik.ingest.queue import mark_previews_due
from tik.ingest.staging import ACCOUNT_DEFAULTS
from tik.reconcile.cadence import expected_cadence

router = APIRouter(tags=["portfolios"])

# A name is unique among the user's portfolios, which no database constraint can express, so the
# check and the write happen under one lock: a double click can't create two portfolios with one
# name. Locally one API process serves (a thread lock); hosted, the instance runs two processes
# (old#558), so on Postgres an advisory lock, held until the transaction ends, also holds them.
_names = threading.Lock()
NAMES_ADVISORY_KEY = 0x74696B6E  # "tikn"


@contextmanager
def _names_lock(session: Session) -> Iterator[None]:
    with _names:
        if session.get_bind().dialect.name == "postgresql":
            session.execute(sql("SELECT pg_advisory_xact_lock(:key)"), {"key": NAMES_ADVISORY_KEY})
        yield


def portfolio_out(portfolio: Portfolio, role: Role) -> PortfolioOut:
    return PortfolioOut(id=portfolio.id, name=portfolio.name, locale=portfolio.locale, role=role,
                        is_demo=portfolio.is_demo)  # fmt: skip


def account_out(session: Session, account: Account, user: User | None = None) -> AccountOut:
    return accounts_out(session, [account], user)[0]


def accounts_out(
    session: Session, accounts: Sequence[Account], user: User | None = None
) -> list[AccountOut]:
    iras = ira_accounts(session, accounts)
    return [_account_out(session, a, user, is_ira=a.id in iras) for a in accounts]


def _account_out(
    session: Session, account: Account, user: User | None, *, is_ira: bool
) -> AccountOut:
    if user is not None and user_keys.uses_stored_keys(user):
        # hosted: only with the user's own keys, into a portfolio they manage, and an account
        # their keys fetched (another manager's fetch is theirs to repeat)
        can_fetch = fetchable(
            session, account.id, account.institution, user.id
        ) and may_fetch_hosted(session, user, account.portfolio_id, account.institution.value)
    else:
        can_fetch = fetchable(session, account.id, account.institution)
    return AccountOut(
        id=account.id,
        institution=account.institution,
        external_account_no=account.external_account_no,
        display_name=account.display_name,
        account_kind=account.account_kind,
        is_ira=is_ira,
        cash_model=account.cash_model,
        base_currency=account.base_currency,
        group=account.group,
        group_is_default=account.portfolio_group is None,
        cadence=expected_cadence(session, account),
        cadence_is_default=account.report_cadence is None,
        fetchable=can_fetch,
        has_transactions=session.scalar(
            select(Transaction.id).where(Transaction.account_id == account.id).limit(1)
        )
        is not None,
        auto_save_fetches=account.auto_save_fetches if has_api(account.institution) else None,
    )


def _taken(name: str) -> ApiError:
    return ApiError(409, "portfolio_exists", f"a portfolio named {name!r} exists")


@router.get("/portfolios", operation_id="listPortfolios")
def list_portfolios(session: SessionDep, user: UserDep) -> list[PortfolioOut]:
    """The portfolios the user can open, with their role (the switcher reads this): their own and
    those shared with them, then the demo, if there is one, which everyone may view."""
    found = [portfolio_out(o, role) for o, role in portfolios(session, user)]
    demo = access.demo_portfolio(session)
    return found if demo is None else [*found, portfolio_out(demo, Role.VIEW)]


@router.post(
    "/portfolios", dependencies=[NoRebuild], operation_id="createPortfolio", status_code=201
)
def create_portfolio(body: PortfolioIn, session: WritableSessionDep, user: UserDep) -> PortfolioOut:
    """A new portfolio; its creator manages it."""
    with _names_lock(session):
        if name_taken(session, user, body.name):
            raise _taken(body.name)
        portfolio = access.create_portfolio(
            session, user, Portfolio(name=body.name, locale=body.locale)
        )
        session.commit()
    return portfolio_out(portfolio, Role.MANAGE)


@router.patch(
    "/portfolios/{portfolio_id}", dependencies=[NoRebuild], operation_id="updatePortfolio"
)
def update_portfolio(
    portfolio_id: Id, body: PortfolioPatch, session: WritableSessionDep, user: UserDep
) -> PortfolioOut:
    """Rename a portfolio or change its language. Needs the manage role."""
    role = role_in(session, user, portfolio_id)
    portfolio = session.get(Portfolio, portfolio_id) if role is not None else None
    if portfolio is None:
        raise not_found("portfolio", portfolio_id)
    if role is not Role.MANAGE:
        raise ApiError(403, "forbidden", "you can view this portfolio but not change it")
    with _names_lock(session):
        if body.name is not None and body.name != portfolio.name:
            if name_taken(session, user, body.name, besides=portfolio.id):
                raise _taken(body.name)
            portfolio.name = body.name
        if body.locale is not None:
            portfolio.locale = body.locale
        session.commit()
    return portfolio_out(portfolio, role)


@router.get("/accounts", operation_id="listAccounts")
def list_accounts(session: SessionDep, portfolio: PortfolioDep, user: UserDep) -> list[AccountOut]:
    accounts = session.scalars(
        select(Account).where(Account.portfolio_id == portfolio.id).order_by(Account.id)
    ).all()
    return accounts_out(session, accounts, user)


@router.post("/accounts", dependencies=[NoRebuild], operation_id="createAccount", status_code=201)
def create_account(
    body: AccountIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    user: WritableUserDep,
    db: DatabaseDep,
    settings: SettingsDep,
    tasks: BackgroundTasks,
) -> AccountOut:
    """An account with no report yet (a fully manual one, say). Importing a report creates its
    account on the way, so this is rarely needed."""
    kind, cash_model, currency = ACCOUNT_DEFAULTS[body.institution]
    if kind is None:
        if body.account_kind is None:
            raise ApiError(422, "account_kind_required", "choose the account kind")
        kind = body.account_kind
    elif body.account_kind not in (None, kind):
        raise ApiError(422, "account_kind_fixed", f"{body.institution} accounts are {kind}")
    number = body.external_account_no
    if number is not None:
        holder = session.scalar(
            select(Account).where(
                Account.portfolio_id == portfolio.id,
                Account.institution == body.institution,
                Account.external_account_no == number,
            )
        )
        if holder is not None:
            # Unique per portfolio: another portfolio's number answers as if it didn't exist.
            raise ApiError(409, "account_number_taken", f"account number {number} is in use")
    account = Account(portfolio_id=portfolio.id, institution=body.institution,
                      external_account_no=number,
                      display_name=body.display_name, account_kind=kind, cash_model=cash_model,
                      base_currency=currency)  # fmt: skip
    session.add(account)
    # The account question of the staged files with no account lists it now.
    mark_previews_due(session, portfolio.id, accountless=True)
    session.commit()
    kick_if_work(tasks, db, settings)
    return account_out(session, account, user)


@router.patch("/accounts/{account_id}", dependencies=[NoRebuild], operation_id="updateAccount")
def update_account(
    account_id: Id,
    body: AccountPatch,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    user: WritableUserDep,
    db: DatabaseDep,
    settings: SettingsDep,
    tasks: BackgroundTasks,
) -> AccountOut:
    account = session.get(Account, account_id)
    if account is None or account.portfolio_id != portfolio.id:
        raise not_found("account", account_id)
    if "display_name" in body.model_fields_set:
        if body.display_name is None:
            raise ApiError(422, "name_required", "a name can't be empty")
        account_changes.put(session, account, AccountSetting.NAME, body.display_name)
    if "portfolio_group" in body.model_fields_set:
        account.portfolio_group = body.portfolio_group
    if "report_cadence" in body.model_fields_set:
        account.report_cadence = body.report_cadence
    if "auto_save_fetches" in body.model_fields_set:
        if not has_api(account.institution):
            session.rollback()
            raise ApiError(422, "not_fetched", "this account's reports aren't fetched by tik")
        account.auto_save_fetches = body.auto_save_fetches is not False
    session.commit()
    kick_if_work(tasks, db, settings)
    return account_out(session, account, user)


@router.get("/assistant-changes", operation_id="listAssistantChanges")
def list_assistant_changes(
    session: SessionDep, portfolio: PortfolioDep, user: UserDep
) -> list[AssistantChangeOut]:
    """What members' assistants changed at once in the portfolio's accounts, the newest first (the
    last 100). Which assistant it was is said only to the person who connected it, and whose, while
    they are a member."""
    out = []
    changes = account_changes.newest(session, portfolio.id)
    standing = account_changes.standing(session, changes)
    people = {u.id: u for u, _ in access.members(session, portfolio)}
    for c in changes:
        account = session.get_one(Account, c.account_id)
        sender = people.get(c.user_id or 0)
        mine = sender is not None and sender.id == user.id
        out.append(AssistantChangeOut(
            id=c.id, account_id=account.id, account_name=account.display_name, setting=c.setting,
            old_value=c.old_value, new_value=c.new_value, changed_at=c.created_at,
            undone_at=c.undone_at, can_undo=c.id in standing, mine=mine,
            sender=None if sender is None else sender.name or sender.email,
            assistant=c.assistant if mine else None,
        ))  # fmt: skip
    return out


@router.post(
    "/assistant-changes/{change_id}/undo",
    dependencies=[NoRebuild],
    operation_id="undoAssistantChange",
    status_code=204,
)
def undo_assistant_change(
    change_id: Id,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    db: DatabaseDep,
    settings: SettingsDep,
    tasks: BackgroundTasks,
) -> None:
    """Put back what was there before. 409 `changed_since` when the account has another value now,
    or the change was undone already."""
    portfolio_id = portfolio.id
    lock_portfolio(session, portfolio)
    session.expire_all()
    change = session.get(ConnectorChange, change_id)
    if change is None or change.portfolio_id != portfolio_id:
        raise not_found("change", change_id)
    account = account_changes.held(session, portfolio_id, change.account_id)
    assert account is not None  # the change goes with it
    try:
        account_changes.undo(session, change, account, datetime.now(UTC))
    except account_changes.ChangedSinceError:
        raise ApiError(409, "changed_since", "it changed again since, or was undone") from None
    session.commit()
    kick_if_work(tasks, db, settings)
