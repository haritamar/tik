"""Who may open a portfolio, from Settings: any member reads the list, a manager changes it.

A manager invites an email with a role (old#336); the invitation gives no access until the account
with that email accepts it in the app (`/me/invitations`), and declining or cancelling removes
it. Inviting never says whether the address is known to tik: the answer, and what the members
see of a pending invitation (the email, the role), are the same either way. Hosted, an admin's
invitation also lets the email sign in; anyone else's to an email that may not waits for an
admin's approval (`tik.people`, old#356), which the portfolio's members aren't told either.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Path, Response
from sqlalchemy.orm import Session

from tik import access, connections, notify, people
from tik.api.deps import (
    DatabaseDep,
    PathPortfolioDep,
    PathPortfolioManagedDep,
    SessionDep,
    SettingsDep,
    UserDep,
    WritableSessionDep,
    WritableUserDep,
)
from tik.api.errors import ApiError
from tik.api.routes.portfolios import portfolio_out
from tik.api.schemas import (
    MAX_ID,
    InvitationOut,
    MemberIn,
    MemberOut,
    MemberPatch,
    MyInvitationOut,
    PortfolioOut,
)
from tik.db.enums import Role
from tik.db.models import LOCAL_USER_EMAIL, Invitation, Portfolio, User

UserId = Annotated[int, Path(ge=1, le=MAX_ID)]
InvitationId = Annotated[int, Path(ge=1, le=MAX_ID)]

router = APIRouter(tags=["members"])


def _member_out(user: User, role: Role, me: User, details: datetime | None) -> MemberOut:
    return MemberOut(
        user_id=user.id,
        email=user.email,
        name=user.name,
        role=role,
        signed_in=user.has_signed_in,
        is_me=user.id == me.id,
        assistant_details_since=details,
    )


@contextmanager
def _locked(session: Session, user: User, portfolio: Portfolio) -> Iterator[None]:
    """One member change at a time per portfolio (the row is locked until the commit), after
    checking again that the caller still manages it."""
    access.lock_portfolio(session, portfolio)
    if not access.still_manages(session, user, portfolio):
        raise ApiError(403, "forbidden", "you can view this portfolio but not change it")
    yield


def _last_manager() -> ApiError:
    return ApiError(409, "last_manager", "a portfolio needs at least one manager")


def _no_member(user_id: int) -> ApiError:
    return ApiError(404, "member_not_found", f"no member {user_id}")


@router.get("/portfolios/{portfolio_id}/members", operation_id="listMembers")
def list_members(
    portfolio: PathPortfolioDep, session: SessionDep, user: UserDep
) -> list[MemberOut]:
    """The portfolio's members with their role, for any member to see. Its managers also see who let
    an AI assistant read the full details, never which assistant."""
    manages = access.still_manages(session, user, portfolio)
    details = connections.details_allowed(session, portfolio.id) if manages else {}
    return [
        _member_out(u, role, user, details.get(u.id))
        for u, role in access.members(session, portfolio)
    ]


@router.patch(
    "/portfolios/{portfolio_id}/members/{user_id}", operation_id="updateMember", status_code=204
)
def update_member(
    user_id: UserId,
    body: MemberPatch,
    portfolio: PathPortfolioManagedDep,
    session: WritableSessionDep,
    user: WritableUserDep,
    settings: SettingsDep,
    db: DatabaseDep,
) -> Response:
    with _locked(session, user, portfolio):
        member = session.get(User, user_id)
        managed = member is not None and access.still_manages(session, member, portfolio)
        try:
            found = access.set_role(session, portfolio=portfolio, user_id=user_id, role=body.role)
        except access.LastManagerError:
            raise _last_manager() from None
        if not found:
            raise _no_member(user_id)
        session.commit()
    if body.role is Role.MANAGE and not managed:  # saved, and no lock held
        notify.became_manager(db, settings, user_id, portfolio.id)
    return Response(status_code=204)


@router.delete(
    "/portfolios/{portfolio_id}/members/{user_id}", operation_id="removeMember", status_code=204
)
def remove_member(
    user_id: UserId,
    portfolio: PathPortfolioManagedDep,
    session: WritableSessionDep,
    user: WritableUserDep,
) -> Response:
    """Take a member's access away, your own included, while another manager remains."""
    with _locked(session, user, portfolio):
        try:
            found = access.remove_member(session, portfolio=portfolio, user_id=user_id)
        except access.LastManagerError:
            raise _last_manager() from None
        if not found:
            raise _no_member(user_id)
        session.commit()
    return Response(status_code=204)


# ---------------------------------------------------------------------------------------------
# Invitations: sent by a manager, accepted or declined by the invited account.


def _no_invitation(invitation_id: int) -> ApiError:
    return ApiError(404, "invitation_not_found", f"no invitation {invitation_id}")


@router.get("/portfolios/{portfolio_id}/invitations", operation_id="listInvitations")
def list_invitations(portfolio: PathPortfolioDep, session: SessionDep) -> list[InvitationOut]:
    """The portfolio's pending invitations (email and role only), for any member to see."""
    return [
        InvitationOut(id=i.id, email=i.email, role=i.role)
        for i in access.invitations(session, portfolio)
    ]


@router.post("/portfolios/{portfolio_id}/invitations", operation_id="inviteMember", status_code=204)
def invite_member(
    body: MemberIn,
    portfolio: PathPortfolioManagedDep,
    session: WritableSessionDep,
    user: WritableUserDep,
    settings: SettingsDep,
    db: DatabaseDep,
) -> Response:
    """Invite an email with a role (or change the role of its pending invitation). The answer
    is the same whether or not the address is known to tik. An email that now waits for an
    admin's approval is told to the admins' devices, once (not when it waited already); someone who
    may sign in is told on their own (`tik.notify`)."""
    started = time.monotonic()
    if body.email == LOCAL_USER_EMAIL:
        raise ApiError(422, "invalid_email", "that is not an email address")
    asks_admin = settings.auth.sign_in and not user.is_admin
    with _locked(session, user, portfolio):
        waited = asks_admin and people.is_waiting(session, settings.auth, body.email)
        try:
            access.invite(session, email=body.email, portfolio=portfolio, role=body.role, by=user)
        except access.AlreadyMemberError:
            raise ApiError(409, "already_member", "that email is already a member") from None
        if settings.auth.sign_in and user.is_admin:
            people.allow(session, settings.auth, body.email)
        waits = asks_admin and people.is_waiting(session, settings.auth, body.email)
        session.commit()
    # Saved, and no lock held: a notification never fails the invitation.
    notify.after_invitation(
        db,
        settings,
        portfolio_id=portfolio.id,
        email=body.email,
        waiting=waits and not waited,
        started=started,
    )
    return Response(status_code=204)


@router.delete(
    "/portfolios/{portfolio_id}/invitations/{invitation_id}",
    operation_id="cancelInvitation",
    status_code=204,
)
def cancel_invitation(
    invitation_id: InvitationId,
    portfolio: PathPortfolioManagedDep,
    session: WritableSessionDep,
    user: WritableUserDep,
) -> Response:
    with _locked(session, user, portfolio):
        if not access.cancel_invitation(session, portfolio=portfolio, invitation_id=invitation_id):
            raise _no_invitation(invitation_id)
        session.commit()
    return Response(status_code=204)


@router.get("/me/invitations", operation_id="listMyInvitations")
def list_my_invitations(session: SessionDep, user: UserDep) -> list[MyInvitationOut]:
    """The invitations addressed to the signed-in user's email."""
    return [
        MyInvitationOut(
            id=inv.id,
            portfolio_name=portfolio.name,
            role=inv.role,
            invited_by_name=by.name if by else None,
            invited_by_email=by.email if by else None,
        )
        for inv, portfolio, by in access.my_invitations(session, user)
    ]


def _my_invitation(
    session: Session, user: User, invitation_id: int
) -> tuple[Invitation, Portfolio]:
    """The user's own invitation, read again inside its portfolio's lock (a manager may have
    cancelled it or changed its role meanwhile). Someone else's answers as a missing one."""
    found = access.my_invitation(session, user, invitation_id)
    portfolio = session.get(Portfolio, found.portfolio_id) if found else None
    if portfolio is None:
        raise _no_invitation(invitation_id)
    access.lock_portfolio(session, portfolio)
    found = access.my_invitation(session, user, invitation_id)
    if found is None:
        raise _no_invitation(invitation_id)
    return found, portfolio


@router.post("/me/invitations/{invitation_id}/accept", operation_id="acceptInvitation")
def accept_invitation(
    invitation_id: InvitationId,
    session: WritableSessionDep,
    user: WritableUserDep,
    settings: SettingsDep,
    db: DatabaseDep,
) -> PortfolioOut:
    """Join the portfolio with the invitation's role. Only the invited account can: any other
    gets the answer of a missing invitation. Whoever sent it is told on their devices."""
    found, portfolio = _my_invitation(session, user, invitation_id)
    told = notify.accepted(found)
    role = access.accept_invitation(session, user, found)
    session.commit()
    if told is not None:  # saved, and no lock held
        notify.after_acceptance(db, settings, told)
    if role is Role.MANAGE:
        notify.became_manager(db, settings, user.id, portfolio.id)
    return portfolio_out(portfolio, role)


@router.delete("/me/invitations/{invitation_id}", operation_id="declineInvitation", status_code=204)
def decline_invitation(
    invitation_id: InvitationId, session: WritableSessionDep, user: WritableUserDep
) -> Response:
    """Decline: the invitation goes away, as if it had never been sent."""
    found, _ = _my_invitation(session, user, invitation_id)
    session.delete(found)
    session.commit()
    return Response(status_code=204)
