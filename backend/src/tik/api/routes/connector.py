"""The connector for AI assistants: signing one in, the person's consent, and their connections
(docs/plan/21-connector-for-ai-assistants.md, "Sign-in and access"). The MCP endpoint itself is
`tik.connector.server`.

Two kinds of caller, never mixed. An assistant calls the token and revocation addresses and the two
`/.well-known` documents, which read no cookie. Everything else is the person in their browser, with
the app's session, and never reads a token. On a tik without the connector every address answers
404 (to someone signed out, the app's own routes say that first, as every route does)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import parse_qsl, quote

from authlib.oauth2.rfc6749 import OAuth2Error
from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik import connections
from tik.access import demo_portfolio, members, portfolios, role_in
from tik.api.deps import (
    DatabaseDep,
    SessionDep,
    SettingsDep,
    UserDep,
    WritableSessionDep,
    WritableUserDep,
    identify,
)
from tik.api.errors import ApiError
from tik.api.routes.auth import MAX_NEXT
from tik.api.schemas import MAX_ID, Id, In, Out
from tik.config import AuthConfig, connector_enabled, is_loopback
from tik.connector import AUTHORIZE_PATH, REVOKE_PATH, TOKEN_PATH, oauth
from tik.connector.oauth import MAX_CONNECTIONS, Agreed, Answer, Server
from tik.connector.permissions import OF_ROLE, OFFERED, OFFLINE, Permission, parse, write
from tik.connector.server import RESOURCE_METADATA_PATH, SERVER_METADATA_PATH, resource_metadata
from tik.db.enums import Role
from tik.db.models import (
    Connection,
    ConnectorClient,
    ConnectorCode,
    ConnectorRequest,
    Portfolio,
    User,
)

MAX_FORM = 16 * 1024  # bytes: a token request is a few hundred
NO_STORE = {"Cache-Control": "no-store"}


def _connector(settings: SettingsDep) -> AuthConfig:
    if not connector_enabled(settings.auth):
        raise ApiError(404, "not_found", "this tik takes no assistants")
    return settings.auth


def _for_person(_user: UserDep, settings: SettingsDep) -> AuthConfig:
    """For the app's own routes: signed out is said first."""
    return _connector(settings)


AssistantDep = Annotated[AuthConfig, Depends(_connector)]
PersonDep = Annotated[AuthConfig, Depends(_for_person)]
Key = Annotated[str, Path(min_length=1, max_length=64)]
ConnectionId = Annotated[int, Path(ge=1, le=MAX_ID)]

router = APIRouter(prefix="/connector", tags=["connector"])
documents = APIRouter(include_in_schema=False)  # at the root, not under /api


# ---------------------------------------------------------------------------------------------
# For assistants.


@documents.get(RESOURCE_METADATA_PATH)
def resource_document(auth: AssistantDep) -> JSONResponse:
    return JSONResponse(resource_metadata(auth), headers=NO_STORE)


@documents.get(SERVER_METADATA_PATH)
def server_document(auth: AssistantDep) -> JSONResponse:
    """RFC 8414: what tik's OAuth server does."""
    return JSONResponse(
        {
            "issuer": auth.public_url,
            "authorization_endpoint": auth.public_url + AUTHORIZE_PATH,
            "token_endpoint": auth.public_url + TOKEN_PATH,
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint": auth.public_url + REVOKE_PATH,
            "revocation_endpoint_auth_methods_supported": ["none"],
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": [*(p.value for p in OFFERED), OFFLINE],
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
        },
        headers=NO_STORE,
    )


async def _form(request: Request) -> list[tuple[str, str]]:
    body = bytearray()
    async for part in request.stream():
        body += part
        if len(body) > MAX_FORM:
            raise ApiError(413, "too_large", "the request is too large")
    kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if kind != "application/x-www-form-urlencoded":
        return []  # refused as a request that names nothing
    try:
        return parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=50)
    except ValueError:  # too many
        return []


FormDep = Annotated[list[tuple[str, str]], Depends(_form)]


def _outside(answer: Answer) -> Response:
    return JSONResponse(answer.body, answer.status, {**answer.headers, **NO_STORE})


@router.post("/token", include_in_schema=False)
def token(auth: AssistantDep, session: WritableSessionDep, form: FormDep) -> Response:
    """A code or a refresh token for new tokens."""
    return _outside(Server(session, auth).token(form))


@router.post("/revoke", include_in_schema=False)
def revoke(auth: AssistantDep, session: WritableSessionDep, form: FormDep) -> Response:
    """The assistant was disconnected at its own side."""
    return _outside(Server(session, auth).revoke(form))


# ---------------------------------------------------------------------------------------------
# The person, sent here by their assistant.


def _cannot(code: str) -> RedirectResponse:
    """To the app's page, with why the request can't go on: nobody is sent to an address that
    isn't known to be the assistant's."""
    return RedirectResponse(f"/?error={code}#/connect", status_code=303, headers=NO_STORE)


@router.get("/authorize", include_in_schema=False)
def authorize(request: Request, auth: AssistantDep, db: DatabaseDep) -> RedirectResponse:
    """Where an assistant sends the person. Signed out, they sign in and come back, and nothing the
    assistant sent is read before that. Then the request is checked, kept for them, and the consent
    page opens."""
    query = request.url.query
    here = f"{AUTHORIZE_PATH}?{query}"
    if len(here) > MAX_NEXT or not here.isascii():
        return _cannot("request_too_long")
    with db.sessions() as session:
        try:
            user = identify(session, request)
        except ApiError:
            to = f"/api/auth/login?next={quote(here, safe='')}"
            return RedirectResponse(to, status_code=303, headers=NO_STORE)
        server = Server(session, auth)
        user_id = user.id
        try:
            pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=50)
            grant = server.check_authorization(pairs, fetch=True)
        except ValueError:
            return _cannot("bad_request")
        except OAuth2Error as error:
            answer = server.refuse(error)
            # Straight back only to an assistant this person already connected: otherwise a link to
            # tik would lead anywhere a stranger's document says, with no page between (RFC 9700,
            # 4.11.2).
            user = session.get_one(User, user_id)
            # (The first of two client ids, as Authlib reads them.)
            client_id = next((value for name, value in pairs if name == "client_id"), "")
            if answer.location is None or not oauth.knows(session, user, client_id):
                unknown = error.error == "invalid_client"
                return _cannot("unknown_assistant" if unknown else "bad_request")
            return RedirectResponse(answer.location, status_code=303, headers=NO_STORE)
        user = session.get_one(User, user_id)
        key = oauth.keep_request(session, user, grant.request.client.row, query)
    return RedirectResponse(f"/#/connect/{key}", status_code=303, headers=NO_STORE)


class ConsentConnectionOut(Out):
    """A connection this assistant already has, which agreeing can renew."""

    id: int
    portfolio_id: int | None = Field(description="null: the demo")
    allowed: list[Permission]
    agreed_at: datetime
    last_used_at: datetime | None


class ConsentPortfolioOut(Out):
    id: int
    name: str
    role: Role
    offered: list[Permission] = Field(description="what the person may allow in it")
    has_other_members: bool


class ConsentOut(Out):
    """What an assistant asks for, for the consent page."""

    name: str = Field(description="what the assistant calls itself: anyone can take a name")
    host: str = Field(description="where the person is sent back to")
    on_this_computer: bool = Field(description="that host is the person's own computer")
    asked: list[Permission] = Field(description="what the assistant asked for, of what tik knows")
    portfolios: list[ConsentPortfolioOut] = Field(description="the person's own, never the demo")
    demo: list[Permission] | None = Field(
        description="what the person may allow in the demo, which anyone may connect; null when "
        "there is none"
    )
    connections: list[ConsentConnectionOut]
    full: bool = Field(description="the person has as many connections as they may have")


class ConsentIn(In):
    portfolio_id: Id | None = Field(description="null: the demo")
    allow: list[Permission] = Field(max_length=len(Permission))
    renew: Id | None = Field(
        None, description="the connection to renew; null adds one, beside any there is"
    )


class SendBackOut(Out):
    address: str = Field(description="where to send the person now")


def _waiting(session: Session, user: User, key: str) -> ConnectorRequest:
    found = oauth.waiting_request(session, user, key)
    if found is None:
        raise ApiError(404, "connect_request_not_found", "no such request, or it took too long")
    return found


def _open(
    session: Session, user: User
) -> list[tuple[Connection, ConnectorClient, Portfolio | None]]:
    """The person's open connections to portfolios they can open, and to the demo (None), also
    while there is none: it can be disconnected then too."""

    rows = session.execute(
        select(Connection, ConnectorClient, Portfolio)
        .join(User, User.id == Connection.user_id)
        .join(ConnectorClient, ConnectorClient.id == Connection.client_id)
        .outerjoin(Portfolio, Portfolio.id == Connection.portfolio_id)
        .where(Connection.user_id == user.id, connections.is_open(datetime.now(UTC)))
        .order_by(Connection.agreed_at.desc(), Connection.id.desc())
    )
    return [
        (c, a, p)
        for c, a, p in rows
        if c.portfolio_id is None or role_in(session, user, c.portfolio_id) is not None
    ]


def _offered(role: Role) -> list[Permission]:
    return [o for o in OFFERED if o in OF_ROLE[role]]


def _pairs(request: ConnectorRequest) -> list[tuple[str, str]]:
    return parse_qsl(request.query, keep_blank_values=True, max_num_fields=50)


@router.get("/requests/{key}", operation_id="getConnectRequest")
def get_request(key: Key, session: SessionDep, user: UserDep, _auth: PersonDep) -> ConsentOut:
    """What the consent page shows: only to the person the assistant sent here."""
    found = _waiting(session, user, key)
    client = session.get_one(ConnectorClient, found.client_id)
    asked = dict(_pairs(found))
    host = oauth.redirect_host(asked.get("redirect_uri", ""))
    return ConsentOut(
        name=client.name,
        host=host,
        on_this_computer=is_loopback(host),
        asked=[p for p in Permission if p in parse(asked.get("scope", ""))],
        portfolios=[
            ConsentPortfolioOut(
                id=p.id,
                name=p.name,
                role=role,
                offered=_offered(role),
                has_other_members=len(members(session, p)) > 1,
            )
            for p, role in portfolios(session, user)
        ],
        demo=_offered(Role.VIEW) if demo_portfolio(session) is not None else None,
        connections=[
            ConsentConnectionOut(
                id=c.id,
                portfolio_id=c.portfolio_id,
                allowed=[o for o in Permission if o in parse(c.allowed)],
                agreed_at=c.agreed_at,
                last_used_at=c.last_used_at,
            )
            for c, a, _ in _open(session, user)
            if a.id == client.id
        ],
        full=oauth.open_count(session, user.id) >= MAX_CONNECTIONS,
    )


def _send_back(
    session: Session, auth: AuthConfig, request: ConnectorRequest, agreed: Agreed | None
) -> SendBackOut:
    pairs = _pairs(request)
    if not oauth.take_request(session, request):
        raise ApiError(404, "connect_request_not_found", "it was answered already")
    try:
        answer = Server(session, auth).answer_authorization(pairs, agreed)
    except OAuth2Error:  # the assistant's document changed meanwhile
        raise ApiError(409, "connect_request_changed", "start again at the assistant") from None
    if answer.location is None or (agreed is not None and "code=" not in answer.location):
        raise ApiError(409, "connect_request_changed", "start again at the assistant")
    session.commit()
    return SendBackOut(address=answer.location)


@router.post("/requests/{key}/agree", operation_id="agreeToConnect")
def agree(
    key: Key, body: ConsentIn, session: WritableSessionDep, user: WritableUserDep, auth: PersonDep
) -> SendBackOut:
    """Let the assistant do what the person ticked, in one portfolio of theirs or in the demo, which
    everyone views (named as the demo: its id is refused, as each build changes it). Nothing is
    connected, and nothing that is changes, until the assistant exchanges the code it gets."""
    connections.lock_user(session, user.id)
    request = _waiting(session, user, key)
    if body.portfolio_id is None:
        role = Role.VIEW if demo_portfolio(session) is not None else None
    else:
        roles = {p.id: role for p, role in portfolios(session, user)}  # never the demo
        role = roles.get(body.portfolio_id)
    if role is None:
        named = "the demo" if body.portfolio_id is None else body.portfolio_id
        raise ApiError(404, "portfolio_not_found", f"no portfolio {named}")
    allowed = {Permission.READ, *body.allow}
    if not allowed <= OF_ROLE[role] & set(OFFERED):
        raise ApiError(422, "not_offered", "this can't be allowed in this portfolio")
    if body.renew is not None:
        mine = {
            c.id
            for c, a, _ in _open(session, user)
            if a.id == request.client_id and c.portfolio_id == body.portfolio_id
        }
        if body.renew not in mine:
            raise _no_connection(body.renew)
    elif oauth.open_count(session, user.id) >= MAX_CONNECTIONS:
        raise ApiError(409, "too_many_connections", f"at most {MAX_CONNECTIONS} connections")
    agreed = Agreed(user, body.portfolio_id, frozenset(allowed), body.renew)
    return _send_back(session, auth, request, agreed)


@router.post("/requests/{key}/decline", operation_id="declineToConnect")
def decline(
    key: Key, session: WritableSessionDep, user: WritableUserDep, auth: PersonDep
) -> SendBackOut:
    """Back to the assistant, with nothing allowed."""
    return _send_back(session, auth, _waiting(session, user, key), None)


# ---------------------------------------------------------------------------------------------
# Settings: the person's connections.


class ConnectionOut(Out):
    id: int
    name: str
    host: str
    portfolio_id: int | None = Field(description="null: the demo")
    portfolio_name: str | None = Field(description="null: the demo")
    allowed: list[Permission]
    agreed_at: datetime
    last_used_at: datetime | None
    has_other_members: bool


class ConnectionPatch(In):
    turn_off: Permission = Field(description="turning one on goes through the consent page")


def _no_connection(connection_id: int) -> ApiError:
    return ApiError(404, "connection_not_found", f"no connection {connection_id}")


@router.get("/connections", operation_id="listConnections")
def list_connections(session: SessionDep, user: UserDep, _auth: PersonDep) -> list[ConnectionOut]:
    """The signed-in person's own connections, of every portfolio and of the demo."""
    return [
        ConnectionOut(
            id=c.id,
            name=a.name,
            host=c.host,
            portfolio_id=c.portfolio_id,
            portfolio_name=p.name if p is not None else None,
            allowed=[o for o in Permission if o in parse(c.allowed)],
            agreed_at=c.agreed_at,
            last_used_at=c.last_used_at,
            has_other_members=p is not None and len(members(session, p)) > 1,
        )
        for c, a, p in _open(session, user)
    ]


def _mine(session: Session, user: User, connection_id: int) -> Connection:
    """The person's own connection, with their row held: anyone else's answers as a missing one."""
    connections.lock_user(session, user.id)
    found = session.scalar(
        select(Connection)
        .where(Connection.id == connection_id, Connection.user_id == user.id)
        .execution_options(populate_existing=True)
    )
    if found is None:
        raise _no_connection(connection_id)
    return found


@router.patch("/connections/{connection_id}", operation_id="updateConnection", status_code=204)
def update_connection(
    connection_id: ConnectionId,
    body: ConnectionPatch,
    session: WritableSessionDep,
    user: WritableUserDep,
    _auth: PersonDep,
) -> Response:
    """Turn a permission off, from the assistant's next request. A consent that waits for the
    assistant to take it up ends too, as it may have the permission in it."""
    if body.turn_off is Permission.READ:
        raise ApiError(422, "always_on", "disconnect the assistant instead")
    found = _mine(session, user, connection_id)
    found.allowed = write(parse(found.allowed) - {body.turn_off})
    if body.turn_off is Permission.DETAILS:
        found.details_since = None
    session.execute(
        delete(ConnectorCode).where(
            ConnectorCode.connection_id == found.id, ConnectorCode.used_at.is_(None)
        )
    )
    session.commit()
    return Response(status_code=204)


@router.delete("/connections/{connection_id}", operation_id="disconnect", status_code=204)
def disconnect(
    connection_id: ConnectionId,
    session: WritableSessionDep,
    user: WritableUserDep,
    _auth: PersonDep,
) -> Response:
    """End the connection, from the assistant's next request."""
    connections.end(session, _mine(session, user, connection_id).id)
    session.commit()
    return Response(status_code=204)
