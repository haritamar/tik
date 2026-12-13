"""Request dependencies: the database session, who is asking and the current portfolio.

The database opens (and migrates) on first use, not at import or app creation, so building the
app for its OpenAPI schema touches no data. Every route that reads portfolio data takes the
portfolio from `current_portfolio`, which checks that the user may open it (and manage it, for a
change); `identify` is the one place sign-in goes.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Path, Request
from sqlalchemy import inspect
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from tik.access import demo_portfolio, local_user, portfolios, role_in
from tik.api import session as session_cookie
from tik.api.errors import ApiError
from tik.api.schemas import MAX_ID, Id
from tik.config import Settings, get_settings
from tik.db.enums import Role
from tik.db.migrate import ReadOnlyError, SchemaBehindError, migrate, require_head
from tik.db.models import Portfolio, User
from tik.db.session import Database, open_database
from tik.people import is_allowed

PORTFOLIO_HEADER = "X-Tik-Portfolio"
_open_lock = threading.Lock()


def app_settings(app: FastAPI) -> Settings:
    configured: Settings | None = app.state.settings
    return configured or get_settings()


def open_app_database(app: FastAPI) -> Database:
    """The app's database, opened (and migrated) on first use."""
    state = app.state
    with _open_lock:
        if state.database is None:
            configured = app_settings(app)
            if configured.auth.google:
                # Hosted, the app's database role can't change the schema: the deploy runs
                # `tik migrate` first, and an app that finds it behind refuses to serve.
                state.database = open_database(configured)
                try:
                    require_head(state.database, configured)
                except SchemaBehindError:
                    state.database.close()
                    state.database = None
                    raise
            else:
                # Another machine may hold the lock: reading still works, writes are refused.
                with contextlib.suppress(ReadOnlyError):
                    migrate(configured)
                state.database = open_database(configured)
        db: Database = state.database
    return db


def database(request: Request) -> Database:
    return open_app_database(request.app)


DatabaseDep = Annotated[Database, Depends(database)]


def settings(request: Request) -> Settings:
    return app_settings(request.app)


SettingsDep = Annotated[Settings, Depends(settings)]


def get_session(db: Annotated[Database, Depends(database)]) -> Iterator[Session]:
    with db.sessions() as session:
        yield session


def writable_session(db: Annotated[Database, Depends(database)]) -> Iterator[Session]:
    if db.read_only:
        raise ApiError(
            409, "read_only", "the data directory is in use on another machine; changes are off"
        )
    with db.sessions() as session:
        yield session


SessionDep = Annotated[Session, Depends(get_session)]
WritableSessionDep = Annotated[Session, Depends(writable_session)]


def _local(session: Session) -> User:
    try:
        return local_user(session)
    except (OperationalError, ProgrammingError):
        # Only a missing users table or column means "too old": a database this process could write
        # was migrated when it opened, so that is one read-only (another machine holds the lock) and
        # last migrated by an older version. Anything else (a busy database) is not this.
        found = inspect(session.get_bind())
        if found.has_table("users") and {c["name"] for c in found.get_columns("users")} >= set(
            User.__table__.columns.keys()
        ):
            raise
        raise ApiError(
            409, "not_migrated", "the database needs an upgrade that the other machine must run"
        ) from None


def signed_out() -> ApiError:
    return ApiError(401, "signed_out", "sign in first")


def identify(session: Session, request: Request) -> User:
    """Who is asking. Locally that is always the built-in user, a manager of every portfolio and
    the admin. With Google sign-in it is the user in the session cookie, found again and checked
    against who may sign in on every request (so removing a person ends their access at once), and
    the cookie's session version must be the user's (so "sign out on all devices" ends every earlier
    cookie); it is never the local user, whatever the cookie says."""
    auth = app_settings(request.app).auth
    if not auth.google:
        return _local(session)
    cookie = session_cookie.signed_in(auth, request)
    if cookie is None:
        raise signed_out()
    uid, version = cookie
    user = session.get(User, uid)
    if user is None or user.is_local or user.session_version != version:
        raise signed_out()
    if not is_allowed(session, auth, user.email):
        raise signed_out()
    user.is_admin = auth.is_admin(user.email)
    return user


def require_admin(request: Request, session: SessionDep) -> User:
    """Only the operator's admins (the local user, locally) may do this."""
    user = identify(session, request)
    if not user.is_admin:
        raise ApiError(403, "admin_only", "only an admin can do this")
    return user


AdminOnly = Depends(require_admin)


def _read_only() -> ApiError:
    return ApiError(403, "forbidden", "you can view this portfolio but not change it")


def _portfolio(
    session: Session, request: Request, portfolio_id: int | None, *, change: bool
) -> Portfolio:
    user = identify(session, request)
    if portfolio_id is not None:
        role = role_in(session, user, portfolio_id)
        portfolio = session.get(Portfolio, portfolio_id) if role is not None else None
        # Missing or not theirs: the same answer, so membership isn't revealed.
        if portfolio is None:
            raise ApiError(404, "portfolio_not_found", f"no portfolio {portfolio_id}")
    else:
        mine = portfolios(session, user)  # never the demo: it has to be asked for
        if not mine:
            raise ApiError(409, "no_portfolio", "add a portfolio first")
        if len(mine) > 1:
            raise ApiError(
                400, "portfolio_required", f"choose a portfolio with the {PORTFOLIO_HEADER} header"
            )
        portfolio, role = mine[0]
    if change and role is not Role.MANAGE:
        raise _read_only()
    # For the middleware that warms the figures after a change: only a portfolio this user
    # may see, as the route checked it, never one a request merely names.
    request.state.tik_portfolio_id = portfolio.id
    return portfolio


def current_user(request: Request, session: SessionDep) -> User:
    return identify(session, request)


def current_user_writable(request: Request, session: WritableSessionDep) -> User:
    """The user, loaded in the session a change to them is written through."""
    return identify(session, request)


def current_portfolio(
    request: Request,
    session: SessionDep,
    x_tik_portfolio: Annotated[Id | None, Header(description="the portfolio's id")] = None,
) -> Portfolio:
    return _portfolio(session, request, x_tik_portfolio, change=False)


def current_portfolio_writable(
    request: Request,
    session: WritableSessionDep,
    x_tik_portfolio: Annotated[Id | None, Header(description="the portfolio's id")] = None,
) -> Portfolio:
    """The portfolio for a change: the user must manage it."""
    return _portfolio(session, request, x_tik_portfolio, change=True)


def current_portfolio_member_writable(
    request: Request,
    session: WritableSessionDep,
    x_tik_portfolio: Annotated[Id | None, Header(description="the portfolio's id")] = None,
) -> Portfolio:
    """The portfolio for a change that an admin may also make as a viewer (answering about a
    security others hold too): anyone else must manage it. The route decides the rest. The demo
    isn't changed by an admin either."""
    portfolio = _portfolio(
        session, request, x_tik_portfolio, change=not identify(session, request).is_admin
    )
    if portfolio.is_demo:
        raise _read_only()
    return portfolio


def not_in_demo(
    session: SessionDep,
    x_tik_portfolio: Annotated[Id | None, Header(description="the portfolio's id")] = None,
) -> None:
    """For an admin's change that is about no one portfolio (an answer about a shared security):
    refused while the demo is the portfolio shown, so nothing is changed from the demo."""
    demo = demo_portfolio(session)
    if demo is not None and demo.id == x_tik_portfolio:
        raise _read_only()


NotInDemo = Depends(not_in_demo)


def path_portfolio(
    request: Request, session: SessionDep, portfolio_id: Annotated[int, Path(ge=1, le=MAX_ID)]
) -> Portfolio:
    """The portfolio named in the path, for a member to read (anyone else: the same 404 as a
    portfolio that doesn't exist)."""
    return _portfolio(session, request, portfolio_id, change=False)


def path_portfolio_managed(
    request: Request,
    session: WritableSessionDep,
    portfolio_id: Annotated[int, Path(ge=1, le=MAX_ID)],
) -> Portfolio:
    """The portfolio named in the path, for a manager to change."""
    return _portfolio(session, request, portfolio_id, change=True)


UserDep = Annotated[User, Depends(current_user)]
WritableUserDep = Annotated[User, Depends(current_user_writable)]
PortfolioDep = Annotated[Portfolio, Depends(current_portfolio)]
WritablePortfolioDep = Annotated[Portfolio, Depends(current_portfolio_writable)]
MemberPortfolioWritableDep = Annotated[Portfolio, Depends(current_portfolio_member_writable)]
PathPortfolioDep = Annotated[Portfolio, Depends(path_portfolio)]
PathPortfolioManagedDep = Annotated[Portfolio, Depends(path_portfolio_managed)]
