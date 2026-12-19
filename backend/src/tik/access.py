"""Who may open which portfolio (see docs/plan/13-storage-backup-and-hosting-readiness.md, "Users
and portfolios").

A user opens the portfolios they are a member of, as manager or viewer. The local built-in
user is a manager of every portfolio in the database without membership rows, so a portfolio
the CLI creates is reachable in the UI at once. Every caller (API, CLI) goes through here.

A hidden portfolio (`hidden_since`: a demo being built, or a replaced one until it is deleted)
doesn't exist for anyone, the local user included.

The demo is the one portfolio everyone who is signed in may open without a membership, and that
nobody may change: an admin and the local user view it like the rest. It is found by its flag,
never by its name, and is nobody's own: `portfolios()` leaves it out, so it never stands in for a
user's portfolio and its name is never taken or looked up (docs/plan/20-demo-portfolio.md).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, delete, or_, select, update
from sqlalchemy.orm import Session

from tik import connections, push
from tik.config import GOOGLE_ISSUER
from tik.db.enums import Role, SecurityKind
from tik.db.models import (
    LOCAL_USER_EMAIL,
    Account,
    HoldingsSnapshot,
    Invitation,
    Membership,
    Portfolio,
    Security,
    Transaction,
    User,
)
from tik.reconcile.early_reports import early_cuts


class AmbiguousPortfolioError(LookupError):
    """Several of the user's portfolios share a name (possible only in a database that held
    several users' portfolios)."""


def local_user(session: Session) -> User:
    """The local built-in user. The migration adds its row; a database built without migrations
    (tests) gets an unsaved stand-in, since its access needs no row."""
    user = session.scalar(select(User).where(User.is_local.is_(True)))
    return user or User(email=LOCAL_USER_EMAIL, name="local", is_local=True)


def portfolios(session: Session, user: User) -> list[tuple[Portfolio, Role]]:
    """The user's own portfolios and those shared with them, by id, with their role. Never the
    demo (`demo_portfolio`)."""
    if user.is_local:
        return [
            (o, Role.MANAGE)
            for o in session.scalars(select(Portfolio).where(~is_invented()).order_by(Portfolio.id))
        ]
    rows = session.execute(
        select(Portfolio, Membership.role)
        .join(Membership, Membership.portfolio_id == Portfolio.id)
        .where(Membership.user_id == user.id, ~is_invented())
        .order_by(Portfolio.id)
    )
    return [(portfolio, role) for portfolio, role in rows]


def demo_portfolio(session: Session) -> Portfolio | None:
    """The demo, which every signed-in user may view; None when there is none."""
    return session.scalar(
        select(Portfolio).where(Portfolio.is_demo.is_(True), Portfolio.hidden_since.is_(None))
    )


def role_in(session: Session, user: User, portfolio_id: int) -> Role | None:
    """The user's role in a portfolio, or None when they can't open it (or it doesn't exist). In
    the demo everyone is a viewer, whoever they are and whatever rows there are."""
    is_demo = session.scalar(
        select(Portfolio.is_demo).where(
            Portfolio.id == portfolio_id, Portfolio.hidden_since.is_(None)
        )
    )
    if is_demo is None:
        return None
    if is_demo:
        return Role.VIEW
    if user.is_local:
        return Role.MANAGE
    return session.scalar(
        select(Membership.role).where(
            Membership.user_id == user.id, Membership.portfolio_id == portfolio_id
        )
    )


def is_invented() -> ColumnElement[bool]:
    """A portfolio of invented data: the demo, or a hidden one it is built in or replaced."""
    return or_(Portfolio.is_demo.is_(True), Portfolio.hidden_since.is_not(None))


def demo_ids(session: Session) -> set[int]:
    """The portfolios of invented data. Nothing about a shared security is decided by them: they
    don't count among who holds it."""
    return set(session.scalars(select(Portfolio.id).where(is_invented())))


def name_taken(session: Session, user: User, name: str, *, besides: int | None = None) -> bool:
    """Whether another of the user's portfolios has this name. Only theirs count: a name taken
    elsewhere would reveal another user's portfolio. The demo's name is nobody's."""
    return any(o.name == name and o.id != besides for o, _ in portfolios(session, user))


def find_portfolio(session: Session, user: User, name: str) -> Portfolio | None:
    """One of the user's portfolios by name (how the CLI names them), never the demo: a file
    imported into a portfolio of the same name must not land in it."""
    found = [o for o, _ in portfolios(session, user) if o.name == name]
    if len(found) > 1:
        raise AmbiguousPortfolioError(f"several portfolios are named {name!r}")
    return found[0] if found else None


def create_portfolio(session: Session, user: User, portfolio: Portfolio) -> Portfolio:
    """Add a portfolio; its creator manages it (the local user does implicitly)."""
    session.add(portfolio)
    session.flush()
    if not user.is_local:
        session.add(Membership(user_id=user.id, portfolio_id=portfolio.id, role=Role.MANAGE))
    return portfolio


def portfolio_security_ids(session: Session, portfolio_id: int) -> set[int]:
    """Securities in the portfolio's transactions or holdings reports. Securities are shared between
    portfolios; each sees only their own."""
    mine = select(Account.id).where(Account.portfolio_id == portfolio_id)
    traded = select(Transaction.security_id).where(
        Transaction.account_id.in_(mine), Transaction.security_id.is_not(None)
    )
    held = select(HoldingsSnapshot.security_id).where(HoldingsSnapshot.account_id.in_(mine))
    ids = set(session.scalars(traded.distinct())) | set(session.scalars(held.distinct()))
    return {i for i in ids if i is not None}


def securities_without_currency(session: Session) -> list[Security]:
    """Securities of unknown currency in any portfolio's transactions or holdings reports. For
    admins only: a list that crosses portfolios (as `ingest.claims.open_claims` does), so a caller
    shows what the security is and never whose (old#340). The demo's are never asked about, nor one
    that only statements from before an account's transactions have: they count at their own
    shekel values, so nothing needs the answer."""
    real = select(Account.id).where(Account.portfolio_id.not_in(demo_ids(session)))
    unknown = select(Security.id).where(
        Security.currency.is_(None), Security.kind != SecurityKind.CASH
    )
    asked = set(
        session.scalars(
            select(Transaction.security_id)
            .where(Transaction.security_id.in_(unknown), Transaction.account_id.in_(real))
            .distinct()
        )
    )
    held = session.execute(
        select(
            HoldingsSnapshot.security_id,
            HoldingsSnapshot.account_id,
            HoldingsSnapshot.as_of,
            HoldingsSnapshot.value_ils,
        ).where(HoldingsSnapshot.security_id.in_(unknown), HoldingsSnapshot.account_id.in_(real))
    ).all()
    cuts = early_cuts(session, account_ids={h.account_id for h in held}) if held else {}
    for h in held:
        cut = cuts.get(h.account_id)
        # One of the day before the transactions may yet be what the positions roll forward from
        # (`last_state`), and a line without a shekel value counts only once its currency is known.
        own_value = (
            cut is not None
            and cut.covers(h.as_of)
            and h.as_of < cut.start - timedelta(days=1)
            and h.value_ils is not None
        )
        if not own_value:
            asked.add(h.security_id)
    return list(
        session.scalars(select(Security).where(Security.id.in_(asked)).order_by(Security.id))
    )


class AccountMismatchError(Exception):
    """The email is known, but under a different account (or the account under a different
    provider's)."""


class EmailNotAllowedError(Exception):
    """The account's stored email isn't allowed and the token's can't replace it."""


def _find_by_account(session: Session, *, issuer: str, sub: str) -> User | None:
    """The user of a provider's account. A row with only a `google_sub` was added by the previous
    release (while it still served after the migration, or after a rollback): it gets the new
    columns here."""
    user = session.scalar(select(User).where(User.oidc_issuer == issuer, User.oidc_sub == sub))
    if user is not None or issuer != GOOGLE_ISSUER:
        return user
    user = session.scalar(select(User).where(User.google_sub == sub))
    if user is not None:
        if user.oidc_sub is not None:
            raise AccountMismatchError
        _link(user, issuer=issuer, sub=sub)
    return user


def _link(user: User, *, issuer: str, sub: str) -> None:
    user.oidc_issuer, user.oidc_sub = issuer, sub
    if issuer == GOOGLE_ISSUER:
        user.google_sub = sub


def sign_in_user(
    session: Session,
    *,
    issuer: str,
    sub: str,
    email: str,
    name: str,
    stored_allowed: Callable[[str], bool] = lambda _email: True,
    is_admin: Callable[[str], bool] = lambda _email: False,
) -> User:
    """The user for a verified sign-in (the caller has checked the allow-list).

    Found by the account (`issuer` and `sub` together: another provider's `sub` may be the same);
    their stored email then follows the verified one (old#382), since
    invitations, People and the check on every request go by the stored one. It stays as it was
    when another row has the new address, or when it is an admin's and the new one isn't (the
    operator's list decides who is an admin, so a changed address doesn't end it).

    Otherwise a row with that email and no account (added ahead by `tik members add`) is claimed:
    it gets this one. An account is never overwritten: an email row under another one, the same
    person's at another provider included, is refused until the operator unlinks it (`unlink`).
    Otherwise the user is created.
    """
    email = email.strip().lower()
    user = _find_by_account(session, issuer=issuer, sub=sub)
    if user is not None:
        if user.email == email or (is_admin(user.email) and not is_admin(email)):
            return user
        if session.scalar(select(User.id).where(User.email == email)) is None:
            user.email = email
        elif not stored_allowed(user.email):
            # Every request would refuse them after a sign-in that succeeded.
            raise EmailNotAllowedError
        return user
    user = session.scalar(select(User).where(User.email == email))
    if user is not None:
        if user.has_signed_in or user.is_local:
            raise AccountMismatchError
        _link(user, issuer=issuer, sub=sub)
        return user
    user = User(email=email, name=name or email.split("@")[0])
    _link(user, issuer=issuer, sub=sub)
    session.add(user)
    session.flush()
    return user


class LocalUserError(Exception):
    """The built-in local user is a manager of everything already: it is never a member, and
    never has an account at a provider."""


def linked_users(session: Session, email: str | None = None) -> list[User]:
    """Those with an account at a sign-in provider, by email: everyone, or the one with this
    stored email. Never the local user."""
    query = select(User).where(
        User.is_local.is_(False), User.oidc_sub.is_not(None) | User.google_sub.is_not(None)
    )
    if email is not None:
        query = query.where(User.email == email.strip().lower())
    return list(session.scalars(query.order_by(User.email)))


def unlink(session: Session, user: User) -> None:
    """Forget the user's account at the sign-in provider and end their sessions (with the
    notifications on their devices and their connected assistants), keeping the row, its
    memberships and everything else of theirs. The next verified sign-in with the stored email
    claims the row (`sign_in_user`), whoever that is, so only the operator does this (`tik members
    unlink`): never the app, nor a sign-in by itself."""
    if user.is_local:
        raise LocalUserError
    # Every column, whatever this session loaded: a sign-in may have filled one in meanwhile.
    session.execute(
        update(User)
        .where(User.id == user.id)
        .values(
            oidc_issuer=None,
            oidc_sub=None,
            google_sub=None,
            session_version=User.session_version + 1,
        )
    )
    push.remove_devices_of(session, user.id)
    connections.end_all(session, user.id)


def add_member(session: Session, *, email: str, portfolio: Portfolio, role: Role) -> User:
    """Give the email access to the portfolio (changing the role if they have one, though never
    the last manager's), creating the user row, without an account, when none has that email
    yet."""
    email = email.strip().lower()
    if email == LOCAL_USER_EMAIL:
        raise LocalUserError
    user = session.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(email=email, name=email.split("@")[0])
        session.add(user)
        session.flush()
    member = session.scalar(
        select(Membership).where(
            Membership.user_id == user.id, Membership.portfolio_id == portfolio.id
        )
    )
    # A pending invitation of the same email is settled by this.
    session.execute(
        delete(Invitation).where(Invitation.portfolio_id == portfolio.id, Invitation.email == email)
    )
    if member is None:
        session.add(Membership(user_id=user.id, portfolio_id=portfolio.id, role=role))
    else:
        if member.role is Role.MANAGE and role is not Role.MANAGE:
            _keep_a_manager(session, portfolio)
        member.role = role
    return user


def members(session: Session, portfolio: Portfolio) -> list[tuple[User, Role]]:
    return sorted(
        ((u, m.role) for u, m in members_rows(session, portfolio)), key=lambda r: r[0].email
    )


def lock_portfolio(session: Session, portfolio: Portfolio) -> None:
    """Hold the portfolio until the transaction ends, so changes to its members, and import
    commits, run one at a time and their checks (the last manager, transaction ids already in
    another account) see each other's commits. Postgres: `SELECT ... FOR NO KEY UPDATE` on its
    row (it doesn't wait for inserts that reference the portfolio, such as staging an import).
    SQLite has no row locks and pysqlite starts no transaction for a SELECT, so a no-op UPDATE
    takes the database's write lock instead."""
    if session.get_bind().dialect.name == "sqlite":
        session.execute(
            update(Portfolio).where(Portfolio.id == portfolio.id).values(id=Portfolio.id)
        )
        return
    session.execute(
        select(Portfolio.id).where(Portfolio.id == portfolio.id).with_for_update(key_share=True)
    )


def still_manages(session: Session, user: User, portfolio: Portfolio) -> bool:
    """Whether the user manages the portfolio now: read again inside the lock, since a request
    that passed the check on arrival may have been demoted meanwhile."""
    return role_in(session, user, portfolio.id) is Role.MANAGE


class LastManagerError(Exception):
    """Removing this member would leave the portfolio with no manager."""


def _membership(
    session: Session, portfolio: Portfolio, *, email: str | None, user_id: int | None
) -> Membership | None:
    for user, membership in members_rows(session, portfolio):
        if (email is not None and user.email == email.strip().lower()) or user.id == user_id:
            return membership
    return None


def remove_member(
    session: Session,
    *,
    portfolio: Portfolio,
    email: str | None = None,
    user_id: int | None = None,
) -> bool:
    """Take a member's access to the portfolio away (named by email or user id); False when they
    had none. A portfolio keeps at least one manager. An invitation left for their email goes too
    (the previous release adds members without settling one, and a user's stored email can move to
    an invited one), so they can't come back through it."""
    membership = _membership(session, portfolio, email=email, user_id=user_id)
    if membership is None:
        return False
    if membership.role is Role.MANAGE:
        _keep_a_manager(session, portfolio)
    member_email = session.get_one(User, membership.user_id).email
    session.execute(
        delete(Invitation).where(
            Invitation.portfolio_id == portfolio.id, Invitation.email == member_email
        )
    )
    connections.end_all(session, membership.user_id, portfolio.id)
    session.delete(membership)
    return True


def set_role(session: Session, *, portfolio: Portfolio, user_id: int, role: Role) -> bool:
    """Change a member's role; False when they aren't a member. A portfolio keeps a manager."""
    membership = _membership(session, portfolio, email=None, user_id=user_id)
    if membership is None:
        return False
    if membership.role is Role.MANAGE and role is not Role.MANAGE:
        _keep_a_manager(session, portfolio)
    membership.role = role
    return True


def _keep_a_manager(session: Session, portfolio: Portfolio) -> None:
    """Raise when the portfolio has no other manager than the one about to lose the role."""
    if sum(1 for _, m in members_rows(session, portfolio) if m.role is Role.MANAGE) <= 1:
        raise LastManagerError


def members_rows(session: Session, portfolio: Portfolio) -> list[tuple[User, Membership]]:
    rows = session.execute(
        select(User, Membership)
        .join(Membership, Membership.user_id == User.id)
        .where(Membership.portfolio_id == portfolio.id)
    )
    return [(user, membership) for user, membership in rows]


# ---------------------------------------------------------------------------------------------
# Invitations (old#336): a manager invites an email; only that account accepting gives access.


class AlreadyMemberError(Exception):
    """The email is already a member of the portfolio (the members list shows it anyway)."""


def invite(
    session: Session, *, email: str, portfolio: Portfolio, role: Role, by: User
) -> Invitation:
    """Invite an email to the portfolio with a role. Inviting again changes the pending one's
    role and sender (the invitee decides by who it is from). Nothing about the address is
    looked up beyond the portfolio's own members, so the outcome is the same whether or not it is
    known to tik."""
    email = email.strip().lower()
    if email == LOCAL_USER_EMAIL:
        raise LocalUserError
    if any(u.email == email for u, _ in members_rows(session, portfolio)):
        raise AlreadyMemberError
    found = session.scalar(
        select(Invitation).where(Invitation.portfolio_id == portfolio.id, Invitation.email == email)
    )
    sender = None if by.is_local else by.id
    if found is None:
        found = Invitation(
            portfolio_id=portfolio.id,
            email=email,
            role=role,
            invited_by=sender,
            created_at=datetime.now(UTC),
        )
        session.add(found)
    else:
        found.role = role
        found.invited_by = sender
    session.flush()
    return found


def invitations(session: Session, portfolio: Portfolio) -> list[Invitation]:
    """The portfolio's pending invitations, by email."""
    return list(
        session.scalars(
            select(Invitation)
            .where(Invitation.portfolio_id == portfolio.id)
            .order_by(Invitation.email)
        )
    )


def cancel_invitation(session: Session, *, portfolio: Portfolio, invitation_id: int) -> bool:
    """Withdraw a pending invitation; False when the portfolio has no such invitation."""
    found = session.scalar(
        select(Invitation).where(
            Invitation.id == invitation_id, Invitation.portfolio_id == portfolio.id
        )
    )
    if found is None:
        return False
    session.delete(found)
    return True


def my_invitations(session: Session, user: User) -> list[tuple[Invitation, Portfolio, User | None]]:
    """The invitations addressed to the user's own email, with their portfolio and who sent
    them. The local user is never invited."""
    if user.is_local:
        return []
    rows = session.execute(
        select(Invitation, Portfolio)
        .join(Portfolio, Portfolio.id == Invitation.portfolio_id)
        .where(Invitation.email == user.email.strip().lower())
        .order_by(Invitation.id)
    )
    return [
        (inv, portfolio, session.get(User, inv.invited_by) if inv.invited_by else None)
        for inv, portfolio in rows
    ]


def my_invitation(session: Session, user: User, invitation_id: int) -> Invitation | None:
    """One of the user's own invitations; None for a missing one or one addressed to someone
    else (the same answer, so another account's invitation is never revealed)."""
    if user.is_local:
        return None
    # Never from the session's cache: a manager may have changed the role or cancelled meanwhile.
    return session.scalar(
        select(Invitation)
        .where(Invitation.id == invitation_id, Invitation.email == user.email.strip().lower())
        .execution_options(populate_existing=True)
    )


def accept_invitation(session: Session, user: User, invitation: Invitation) -> Role:
    """Make the user a member with the invitation's role and remove the invitation. Someone
    already a member (added meanwhile by the operator) keeps the role they have. The caller
    holds the portfolio's lock (`lock_portfolio`) and has read the invitation inside it."""
    member = session.scalar(
        select(Membership).where(
            Membership.user_id == user.id, Membership.portfolio_id == invitation.portfolio_id
        )
    )
    role = invitation.role
    if member is None:
        session.add(Membership(user_id=user.id, portfolio_id=invitation.portfolio_id, role=role))
    else:
        role = member.role
    session.delete(invitation)
    return role
