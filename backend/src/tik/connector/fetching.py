"""`fetch_report`: tik fetches an account's report from its institution, with the keys the person
saved in tik, because their assistant asked (docs/plan/21-connector-for-ai-assistants.md, "Fetching
a report"). What it brings always waits on Data for a person, whatever the account's setting says
(`tik.ingest.fetch.auto_saves`). The keys never come near the assistant."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik import user_keys
from tik.connector import calling
from tik.connector.calling import ToolAnswer, answer, batch_page, caller, sessions, settings
from tik.connector.names import DATA_NOT_INSTRUCTIONS, Names, called
from tik.connector.new_accounts import INSTITUTIONS
from tik.connector.oauth import Caller
from tik.connector.rows import assistant_name, open_service
from tik.db.enums import Institution, JobKind, JobStatus
from tik.db.models import Account, Job, User
from tik.ingest.fetch import can_fetch, has_api

MOST_A_DAY = 5  # fetches of one institution that a person's assistants may start: each asks for all
KIND = {Institution.KRAKEN: JobKind.FETCH_KRAKEN, Institution.IBKR: JobKind.FETCH_IBKR}


def fetch_id(job: Job) -> str:
    return f"fetch-{job.id}"


def institution_of(job: Job) -> Institution:
    return next(i for i, kind in KIND.items() if kind is job.kind)


def _by_assistants(session: Session, user_id: int) -> list[Job]:
    """The fetches this person's assistants started, in any portfolio, the newest first."""
    from tik.api.routes.fetches import BY_ASSISTANT  # the API imports the connector

    mine = (
        select(Job)
        .where(Job.kind.in_(KIND.values()), Job.result_json["user_id"].as_integer() == user_id)
        .order_by(Job.id.desc())
    )
    return [job for job in session.scalars(mine) if (job.result_json or {}).get(BY_ASSISTANT)]


def fetches_of(session: Session, who: Caller) -> list[Job]:
    """Those for the call's portfolio."""
    return [
        job
        for job in _by_assistants(session, who.user_id)
        if (job.result_json or {}).get("portfolio_id") == who.portfolio_id
    ]


class Fetching(ToolAnswer):
    id: str | None = Field(
        description="names the fetch in list_prepared. null: the person, or tik's weekly fetch, "
        "had started this one already"
    )
    started: bool = Field(description="false: one was running already, and no other was started")
    always_waits: bool = Field(
        description="what it brings waits for the person's approval. false: a fetch that no "
        "assistant started, which goes by the person's own setting for the account"
    )
    approve_at: str = Field(description="the page in tik where the person approves the report")


def _check(session: Session, who: Caller, account_id: int) -> tuple[Account, User]:
    account = session.get(Account, account_id)
    if account is None or account.portfolio_id != who.portfolio_id:
        raise ToolError("The portfolio has no account with this id. Call list_accounts.")
    if not has_api(account.institution):
        raise ToolError(
            "tik doesn't fetch this account's reports: the person downloads one, and send_file "
            "takes it."
        )
    at = INSTITUTIONS[account.institution]
    user = session.get_one(User, who.user_id)
    if user_keys.uses_stored_keys(user) and account.institution.value not in user_keys.stored(
        session, user.id
    ):
        raise ToolError(
            f"This person has no keys of {at} saved in tik. They add them in Settings in tik, and "
            "never give them to you."
        )
    if not can_fetch(session, account, user):
        raise ToolError(
            f"This person's keys of {at} never fetched this account. The first fetch is theirs to "
            "start, on Data in tik, as they choose the account it goes to."
        )
    since = datetime.now(UTC) - timedelta(days=1)
    lately = [
        job
        for job in _by_assistants(session, user.id)
        if job.kind is KIND[account.institution] and job.created_at > since
    ]
    if len(lately) >= MOST_A_DAY:
        raise ToolError(
            f"Assistants started {MOST_A_DAY} fetches from {at} for this person in the last day, "
            "the most they may. The person can fetch it in tik."
        )
    return account, user


# Why a fetch can't start now, by the app's code for it.
NOT_NOW = {
    "fetch_busy": "tik is fetching from this institution for another portfolio of this person. Try "
    "again in a few minutes.",
    "job_running": "tik is reading all its files again. Try again in a few minutes.",
}


def fetch_report(
    account_id: Annotated[
        int, Field(description="from list_accounts: an account that tik can fetch")
    ],
) -> Annotated[CallToolResult, Fetching]:
    from tik.api.errors import ApiError  # the API imports the connector
    from tik.api.launch import launch
    from tik.api.routes.fetches import BY_ASSISTANT, AskedBy, claim_fetch, fetch_in_thread

    who, at = caller(), calling.current.get()
    with sessions()() as session:
        open_service(session, who)  # no rebuild, and the person may still do it
        account, user = _check(session, who, account_id)
        source, asked_by = account.institution.value, AskedBy(assistant_name(session, who))
        name = called(Names(session, who).account(account.id))
        institution = INSTITUTIONS[account.institution]
        session.commit()  # the portfolio isn't held while the job's own locks are taken
        try:
            job, created = claim_fetch(session, source, user, who.portfolio_id, asked_by)
        except ApiError as e:
            raise ToolError(
                NOT_NOW.get(e.code, "tik can't fetch this account now. Try again later.")
            ) from None
        job_id = job.id
        if created:
            launch(None, at.db, job_id, lambda: fetch_in_thread(at.db, settings(), job_id, source))
            session.refresh(job)
            if job.status is JobStatus.FAILED and (job.result_json or {}).get("code") == (
                "launch_failed"
            ):
                raise ToolError("tik couldn't start the fetch. Try again later.")
        result: dict[str, Any] = job.result_json or {}
        theirs = not result.get(BY_ASSISTANT)
        found = Fetching(
            id=None if theirs else fetch_id(job), started=created, always_waits=not theirs,
            approve_at=batch_page(None),
        )  # fmt: skip
    if theirs:
        text = (
            f"tik was fetching from {institution} already, and not because an assistant asked, so "
            "no other fetch was started. What it brings goes by the person's own setting: it may "
            "be saved at once when it only adds rows, and otherwise it waits for them at "
            f"{found.approve_at}"
        )
    else:
        text = (
            f"tik {'is fetching' if created else 'was already fetching'} the report of {name} from "
            f"{institution}, which can take a few minutes. Nothing of it counts yet: it will wait "
            "for the person, also when they let tik save fetched reports without asking. Ask "
            f"list_prepared about {found.id} in a minute or two, then tell the person what came, "
            f"and to check and approve it at {found.approve_at}"
        )
    return answer(found, f"{text}\n\n{DATA_NOT_INSTRUCTIONS}")
