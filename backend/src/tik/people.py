"""Who may sign in to a hosted tik (docs/plan/13-storage-backup-and-hosting-readiness.md,
"Allow-list and admins", old#356).

An email may sign in when it is an admin's or in `TIK_ALLOWED_EMAILS` (both the operator's
settings), or in the `allowed_people` table, which admins change in the app. Admins are never in
the database: nothing here makes or removes one. Being allowed gives no portfolio.

A request waiting for an admin has no row of its own: it is an invitation to a portfolio
(`tik.access.invite`) whose email may not sign in yet. So an invitation that is cancelled, or an
email that becomes allowed some other way, ends the request by itself.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from tik import connections, push
from tik.access import LocalUserError, lock_portfolio
from tik.config import AuthConfig
from tik.db.models import LOCAL_USER_EMAIL, AllowedPerson, Invitation, Portfolio, User


class AllowedBy(StrEnum):
    """What lets a person sign in. Only `APP` can be removed in the app."""

    ADMIN = "admin"
    SETTINGS = "settings"
    APP = "app"


class AlreadyAllowedError(Exception):
    """The email may sign in already."""


class SetByOperatorError(Exception):
    """The email is in the operator's settings, so the app can't remove it."""


class NoRequestError(LookupError):
    """No invitation of that email waits for an admin (any more)."""


@dataclass(frozen=True)
class Person:
    email: str
    allowed_by: AllowedBy
    id: int | None  # the `allowed_people` row, for one the app may remove
    user: User | None  # once they have signed in


@dataclass
class AccessRequest:
    email: str
    asked_by: list[User] = field(default_factory=list)


def _normal(email: str) -> str:
    return email.strip().lower()


def is_allowed(session: Session, auth: AuthConfig, email: str) -> bool:
    """Whether the email may sign in. Asked on every request, so a removal works at once."""
    if auth.allowed_by_settings(email):
        return True
    row = select(AllowedPerson.id).where(AllowedPerson.email == _normal(email))
    return session.scalar(row) is not None


def is_waiting(session: Session, auth: AuthConfig, email: str) -> bool:
    """Whether the email is invited to a portfolio but may not sign in until an admin approves."""
    invited = select(Invitation.id).where(Invitation.email == _normal(email)).limit(1)
    return session.scalar(invited) is not None and not is_allowed(session, auth, email)


def allow(session: Session, auth: AuthConfig, email: str) -> bool:
    """Let the email sign in; False when it already may. One the settings allow gets no row, so
    that the operator taking it out of the settings is enough to end its access (one added here
    before it was in the settings keeps its row)."""
    email = _normal(email)
    if email == LOCAL_USER_EMAIL:
        raise LocalUserError
    if auth.allowed_by_settings(email):
        return False
    postgres = session.get_bind().dialect.name == "postgresql"
    added = session.execute(
        (postgresql_insert if postgres else sqlite_insert)(AllowedPerson)
        .values(email=email, created_at=datetime.now(UTC))
        .on_conflict_do_nothing(index_elements=["email"])
        .returning(AllowedPerson.id)
    )
    return added.scalar_one_or_none() is not None


def add(session: Session, auth: AuthConfig, email: str) -> None:
    if not allow(session, auth, email):
        raise AlreadyAllowedError


def _lock_invitations(session: Session, email: str) -> list[int]:
    """Hold the portfolios the email is invited to (lowest id first), so that nobody accepts,
    cancels or repeats those invitations meanwhile; their ids."""
    invited = select(Invitation.portfolio_id).where(Invitation.email == email)
    ids = sorted(set(session.scalars(invited)))
    for portfolio_id in ids:
        lock_portfolio(session, session.get_one(Portfolio, portfolio_id))
    return ids


def _delete_invitations(session: Session, email: str, portfolio_ids: Iterable[int]) -> None:
    session.execute(
        delete(Invitation).where(
            Invitation.email == email, Invitation.portfolio_id.in_(list(portfolio_ids))
        )
    )


def remove(session: Session, auth: AuthConfig, person_id: int) -> bool:
    """End the person's sign-in and delete their pending invitations, the devices that get their
    notifications and their connected assistants; False when there is no such person. Their
    memberships stay, and work again if they are allowed again."""
    person = session.get(AllowedPerson, person_id)
    if person is None:
        return False
    if auth.allowed_by_settings(person.email):
        raise SetByOperatorError
    email = person.email
    _delete_invitations(session, email, _lock_invitations(session, email))
    user_id = session.scalar(select(User.id).where(User.email == email))
    if user_id is not None:
        push.remove_devices_of(session, user_id)
        connections.end_all(session, user_id)
    session.execute(delete(AllowedPerson).where(AllowedPerson.id == person_id))
    return True


def approve(session: Session, auth: AuthConfig, email: str) -> None:
    """Let the email of a waiting request sign in. The invitation stays, for them to accept."""
    email = _normal(email)
    _lock_invitations(session, email)
    if not is_waiting(session, auth, email):
        raise NoRequestError
    allow(session, auth, email)


def refuse(session: Session, auth: AuthConfig, email: str) -> None:
    """Delete the waiting invitations of the email. One allowed meanwhile keeps them."""
    email = _normal(email)
    held = _lock_invitations(session, email)
    if not is_waiting(session, auth, email):
        raise NoRequestError
    _delete_invitations(session, email, held)


def people(session: Session, auth: AuthConfig) -> list[Person]:
    """Everyone who may sign in, by email: each once, as the settings have it when they do."""
    rows = {p.email: p.id for p in session.scalars(select(AllowedPerson))}
    emails = sorted(auth.admin_emails | auth.allowed_emails | rows.keys())
    users = {
        u.email: u
        for u in session.scalars(
            select(User).where(
                User.email.in_(emails), User.oidc_sub.is_not(None) | User.google_sub.is_not(None)
            )
        )
    }
    found = []
    for email in emails:
        if auth.is_admin(email):
            by = AllowedBy.ADMIN
        elif auth.allowed_by_settings(email):
            by = AllowedBy.SETTINGS
        else:
            by = AllowedBy.APP
        row_id = rows[email] if by is AllowedBy.APP else None
        found.append(Person(email=email, allowed_by=by, id=row_id, user=users.get(email)))
    return found


def requests(session: Session, auth: AuthConfig) -> list[AccessRequest]:
    """The emails waiting for an admin, the longest waiting first, each once, with everyone who
    invited them. Nothing about the portfolios."""
    rows = session.execute(
        select(Invitation.email, User)
        .outerjoin(User, User.id == Invitation.invited_by)
        .where(Invitation.email.not_in(select(AllowedPerson.email)))
        .order_by(Invitation.id)
    )
    found: dict[str, AccessRequest] = {}
    for email, by in rows:
        if auth.allowed_by_settings(email):
            continue
        request = found.setdefault(email, AccessRequest(email))
        if by is not None and by not in request.asked_by:
            request.asked_by.append(by)
    return list(found.values())
