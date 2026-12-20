"""`update_account`: an account's name and how often its report is expected, changed at once for a
person who allowed it, listed in Settings and undone there or here (docs/plan/21-connector-for-ai-
assistants.md, "Settings changed directly"). It changes those two fields and nowhere else."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from tik import account_changes
from tik.access import lock_portfolio
from tik.account_changes import ChangedSinceError, value_of
from tik.connections import lock_user
from tik.connector import calling
from tik.connector.calling import answer, caller, sessions, settings_page
from tik.connector.names import DATA_NOT_INSTRUCTIONS, HIDDEN, Names, listed, new_numbers
from tik.connector.oauth import Caller
from tik.connector.permissions import Permission
from tik.connector.proposing import still_allowed
from tik.db.enums import AccountKind, AccountSetting
from tik.db.models import Account, Connection, ConnectorChange, ConnectorClient, Portfolio
from tik.ingest.fetch import has_api
from tik.text import one_line

DETECTED = "detected"  # no report of its own set: tik goes by the account's source
Status = Literal["changed", "unchanged", "undone", "refused"]


class SettingChange(BaseModel):
    setting: AccountSetting
    status: Status = Field(description="refused: nothing about it changed")
    before: str = Field(description="what it was before this call")
    now: str = Field(description="what it is now")
    says: str = Field(description="what happened, or why not")


class UpdatedAccount(BaseModel):
    account_id: int
    name: str = Field(description="the account's name now")
    changes: list[SettingChange]
    listed_at: str = Field(description="the page in tik that lists the changes, to undo them")


WORDS = {AccountSetting.NAME: "name", AccountSetting.EXPECTED_REPORT: "expected report"}


def _said(names: Names, setting: AccountSetting, value: str | None) -> str:
    """A value as the caller may read it: a name without an account's number in it."""
    if value is None:
        return DETECTED
    return names.typed(value) if setting is AccountSetting.NAME else value


def _why_not(
    names: Names, account: Account, setting: AccountSetting, value: str | None
) -> str | None:
    """Why the account can't have this value, if so."""
    if setting is AccountSetting.NAME:
        assert value is not None
        if not value:
            return "A name can't be empty."
        if names.details:
            return None
        if HIDDEN in value:
            return (
                f"{HIDDEN} stands for a number that the person didn't let you see, so it can't be "
                "in a name. Ask them for the whole name."
            )
        # list_accounts hides what is a part of an account's number, so a guess put in a name
        # would be told apart from what isn't one.
        if new_numbers(value, names.account(account.id).name):
            return (
                "The person didn't let you see account numbers, so you can't put a number of four "
                "digits or more in a name. They can, in Settings in tik."
            )
        return None
    if account.account_kind is AccountKind.PROPERTY:
        return "No report is expected of a property."
    if value is not None and has_api(account.institution):
        return "tik fetches this account's reports itself, so it expects none from the person."
    return None


def _change(
    session: Session, who: Caller, account: Account, wanted: dict[AccountSetting, str | None],
    now: datetime,
) -> list[SettingChange]:  # fmt: skip
    names, out = Names(session, who), []
    left = account_changes.room(session, who.portfolio_id, now)
    connection = session.get_one(Connection, who.connection_id)
    assistant = session.get_one(ConnectorClient, connection.client_id).name
    for setting, value in wanted.items():
        before = value_of(account, setting)
        was = _said(names, setting, before)
        status: Status = "refused"
        says = _why_not(names, account, setting, value)
        if says is None and value == before:
            status, says = "unchanged", f"The {WORDS[setting]} is that already."
        elif says is None and left <= 0:
            says = (
                f"Assistants changed {account_changes.MOST_A_DAY} settings of this portfolio in "
                "the last day, the most they may. The person can change it in tik."
            )
        elif says is None:
            account_changes.put(session, account, setting, value)
            session.add(ConnectorChange(
                portfolio_id=who.portfolio_id, account_id=account.id, user_id=who.user_id,
                connection_id=who.connection_id, assistant=assistant, setting=setting,
                old_value=before, new_value=value, created_at=now,
            ))  # fmt: skip
            left -= 1
            status = "changed"
            says = f"The {WORDS[setting]} was {was} and is now {_said(names, setting, value)}."
        out.append(SettingChange(
            setting=setting, status=status, before=was,
            now=_said(names, setting, value_of(account, setting)), says=says,
        ))  # fmt: skip
    return out


def _undo(session: Session, who: Caller, account: Account, now: datetime) -> list[SettingChange]:
    names, out = Names(session, who), []
    last = account_changes.last_of(session, account.id, who.user_id)
    if not last:
        raise ToolError(
            "This person's assistants changed nothing of this account that still stands."
        )
    for change in last:
        was = _said(names, change.setting, value_of(account, change.setting))
        status: Status
        try:
            account_changes.undo(session, change, account, now)
            back = _said(names, change.setting, change.old_value)
            status, says = "undone", f"The {WORDS[change.setting]} is {back} again."
        except ChangedSinceError:
            status = "refused"
            says = (
                f"The {WORDS[change.setting]} changed again since then, so it stays {was}. The "
                "person can change it in tik."
            )
        out.append(SettingChange(
            setting=change.setting, status=status, before=was,
            now=_said(names, change.setting, value_of(account, change.setting)), says=says,
        ))  # fmt: skip
    return out


def update_account(
    account_id: Annotated[int, Field(description="the account's id in list_accounts")],
    name: Annotated[
        str | None, Field(max_length=200, description="the new name. Left out: it stays")
    ] = None,
    expected_report: Annotated[
        Literal["monthly", "quarterly", "yearly", "detected"] | None,
        Field(
            description="how often the person adds a report of this account. detected: what tik "
            "tells from its source. Left out: it stays"
        ),
    ] = None,
    undo: Annotated[
        bool,
        Field(
            description="take back what this person's assistants last changed in this account, "
            "with no name or expected_report beside it"
        ),
    ] = False,
) -> Annotated[CallToolResult, UpdatedAccount]:
    from tik.api.guard import rebuild_active  # the API imports the connector
    from tik.api.import_queue import kick_if_work

    who, now = caller(), datetime.now(UTC)
    wanted: dict[AccountSetting, str | None] = {}
    if name is not None:
        wanted[AccountSetting.NAME] = one_line(name)
    if expected_report is not None:
        wanted[AccountSetting.EXPECTED_REPORT] = (
            None if expected_report == DETECTED else expected_report
        )
    if undo and wanted:
        raise ToolError("Send either undo or what to change, not both.")
    if not undo and not wanted:
        raise ToolError("Say what to change: name or expected_report, or undo.")
    with sessions()() as session:
        if rebuild_active(session):
            raise ToolError("tik is rebuilding from the person's files. Try again later.")
        lock_portfolio(session, session.get_one(Portfolio, who.portfolio_id))
        lock_user(session, who.user_id)
        session.expire_all()
        still_allowed(session, who, Permission.SETTINGS)
        account = account_changes.held(session, who.portfolio_id, account_id)
        if account is None:
            raise ToolError("The portfolio has no account with this id. Call list_accounts.")
        changes = (
            _undo(session, who, account, now)
            if undo
            else _change(session, who, account, wanted, now)
        )
        session.flush()
        shown = Names(session, who).account(account.id).name
        session.commit()
    at = calling.current.get()
    kick_if_work(None, at.db, at.settings)
    data = UpdatedAccount(
        account_id=account_id, name=shown, changes=changes, listed_at=settings_page()
    )
    done = any(c.status in ("changed", "undone") for c in changes)
    how = (
        f"This counts at once. Tell the person what changed: they see it at {data.listed_at} and "
        "can undo it there."
        if done
        else "Nothing changed."
    )
    lines = [f"{WORDS[c.setting]}: {c.status}. {c.says}" for c in changes]
    text = f"{shown} (account {account_id}):\n{listed(lines)}\n\n{how}\n\n{DATA_NOT_INSTRUCTIONS}"
    return answer(data, text)
