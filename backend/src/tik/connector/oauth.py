"""tik's own OAuth server for the connector: what Authlib's core leaves to the app (storage, and
the adapter to requests), and the defaults of it that tik changes
(docs/plan/21-connector-for-ai-assistants.md, "Sign-in and access").

Whatever changes a person's connections first holds the person's row (`connections.lock_user`) and
then reads the code or token again, so of two requests at once the second sees what the first did.

Codes and tokens are random and only their SHA-256 is stored. Nothing here logs one."""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from authlib.common.urls import add_params_to_uri
from authlib.oauth2.rfc6749 import (
    AuthorizationServer,
    ClientMixin,
    InvalidRequestError,
    OAuth2Error,
    OAuth2Request,
    TokenMixin,
)
from authlib.oauth2.rfc6749.grants import AuthorizationCodeGrant, RefreshTokenGrant
from authlib.oauth2.rfc6749.requests import OAuth2Payload
from authlib.oauth2.rfc7009 import RevocationEndpoint
from authlib.oauth2.rfc7636 import CodeChallenge
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from tik import connections
from tik.access import demo_portfolio, role_in
from tik.config import AuthConfig
from tik.connector import AUTHORIZE_PATH, TOKEN_PATH, address, clients
from tik.connector.permissions import OF_ROLE, OFFLINE, Permission, parse, write
from tik.db.enums import Role
from tik.db.models import (
    Connection,
    ConnectorClient,
    ConnectorCode,
    ConnectorRequest,
    ConnectorToken,
    Portfolio,
    User,
)
from tik.people import is_allowed

log = logging.getLogger(__name__)
logging.getLogger("authlib").setLevel(logging.INFO)  # its debug lines have the tokens

REQUEST_LIFETIME = timedelta(minutes=10)
CODE_LIFETIME = timedelta(seconds=60)
ACCESS_LIFETIME = timedelta(hours=1)
LOST_ANSWER = timedelta(seconds=60)  # how long a used refresh token may ask again
MAX_CONNECTIONS = 10  # per person
MAX_WAITING = 20  # requests one person has waiting: past it the oldest goes


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8", "replace")).hexdigest()


class InvalidTargetError(OAuth2Error):  # type: ignore[misc]
    """The token would be for something else than the connector (RFC 8707)."""

    error = "invalid_target"
    description = "'resource' must be the connector's address"


@dataclass
class Answer:
    """An HTTP answer, without a framework."""

    status: int
    body: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def location(self) -> str | None:
        return self.headers.get("Location")


class _Payload(OAuth2Payload):  # type: ignore[misc]
    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self._lists: dict[str, list[str]] = {}
        for name, value in pairs:
            self._lists.setdefault(name, []).append(value)

    @property
    def data(self) -> dict[str, str]:
        return {name: values[0] for name, values in self._lists.items()}

    @property
    def datalist(self) -> dict[str, list[str]]:
        return self._lists


class _Request(OAuth2Request):  # type: ignore[misc]
    def __init__(self, method: str, uri: str, pairs: list[tuple[str, str]]) -> None:
        super().__init__(method, uri)
        self.payload = _Payload(pairs)

    @property
    def args(self) -> dict[str, str]:
        found: dict[str, str] = self.payload.data
        return found

    @property
    def form(self) -> dict[str, str]:
        found: dict[str, str] = self.payload.data
        return found

    def check_resource(self) -> None:
        named = self.payload.datalist.get("resource", [])
        if named != [self.resource]:
            raise InvalidTargetError

    resource = ""


class Client(ClientMixin):  # type: ignore[misc]
    """A public client, as its document describes it."""

    def __init__(self, row: ConnectorClient) -> None:
        self.row = row

    def get_client_id(self) -> str:
        return self.row.address

    def get_default_redirect_uri(self) -> None:
        return None  # the request must name it: the person is shown where they are sent

    def get_allowed_scope(self, scope: str | None) -> str:
        return scope or ""  # what is granted is the person's choice on the consent page

    def check_redirect_uri(self, redirect_uri: str) -> bool:
        try:
            clients.check_redirect(redirect_uri)
        except clients.DocumentError:
            return False
        return any(clients.same_redirect(uri, redirect_uri) for uri in self.row.redirect_uris)

    def check_endpoint_auth_method(self, method: str, endpoint: str) -> bool:
        return method == "none"

    def check_response_type(self, response_type: str) -> bool:
        return response_type == "code"

    def check_grant_type(self, grant_type: str) -> bool:
        return grant_type in ("authorization_code", "refresh_token")


@dataclass
class _Code:
    """A code as Authlib asks about it."""

    row: ConnectorCode
    code_challenge_method: str = "S256"

    @property
    def code_challenge(self) -> str:
        return self.row.code_challenge

    def get_redirect_uri(self) -> str:
        return self.row.redirect_uri

    def get_scope(self) -> str:
        return self.row.allowed


class _Token(TokenMixin):  # type: ignore[misc]
    """A token as Authlib asks about it."""

    def __init__(self, row: ConnectorToken, connection: Connection, *, is_access: bool) -> None:
        self.row, self.connection, self.is_access = row, connection, is_access

    def check_client(self, client: Client) -> bool:
        return self.connection.client_id == client.row.id

    def get_scope(self) -> str:
        return self.connection.allowed


class _S256(CodeChallenge):  # type: ignore[misc]
    """Always a challenge, and only S256 (Authlib's default lets both out)."""

    SUPPORTED_CODE_CHALLENGE_METHOD = ("S256",)

    def validate_code_challenge(self, grant: Any, redirect_uri: str) -> None:
        data = grant.request.payload.data
        if not data.get("code_challenge") or data.get("code_challenge_method") != "S256":
            raise InvalidRequestError("An S256 'code_challenge' is required")
        super().validate_code_challenge(grant, redirect_uri)


class _Resource:
    """The authorization request must name the connector as what the token is for."""

    def __call__(self, grant: Any) -> None:
        grant.register_hook("after_validate_authorization_request_payload", self.check)

    def check(self, grant: Any, redirect_uri: str) -> None:
        grant.request.check_resource()


@dataclass(frozen=True)
class Agreed:
    """What a person agreed to on the consent page."""

    user: User
    portfolio_id: int | None  # None: the demo
    allowed: frozenset[Permission]
    connection_id: int | None  # the connection it renews; None makes one


class _CodeGrant(AuthorizationCodeGrant):  # type: ignore[misc]
    TOKEN_ENDPOINT_AUTH_METHODS = ("none",)
    server: Server

    def save_authorization_code(self, code: str, request: _Request) -> None:
        agreed: Agreed = request.user
        self.server.session.add(
            ConnectorCode(
                code_hash=digest(code),
                user_id=agreed.user.id,
                portfolio_id=agreed.portfolio_id,
                client_id=request.client.row.id,
                connection_id=agreed.connection_id,
                allowed=write(agreed.allowed),
                redirect_uri=request.payload.redirect_uri,
                code_challenge=request.payload.data["code_challenge"],
                session_version=agreed.user.session_version,
                created_at=datetime.now(UTC),
            )
        )

    def query_authorization_code(self, code: str, client: Client) -> _Code | None:
        session = self.server.session
        query = select(ConnectorCode).where(
            ConnectorCode.code_hash == digest(code), ConnectorCode.client_id == client.row.id
        )
        found = session.scalar(query)
        if found is None:
            return None
        connections.lock_user(session, found.user_id)
        found = session.scalar(query.execution_options(populate_existing=True))
        if found is None:
            return None
        if found.used_at is not None:
            # Someone else may have it: what it made ends.
            if found.connection_id is not None:
                connections.end(session, found.connection_id)
            session.commit()
            log.warning("connector: a code was used twice; its connection has ended")
            return None
        if datetime.now(UTC) - found.created_at > CODE_LIFETIME:
            return None
        return _Code(found)

    def authenticate_user(self, authorization_code: _Code) -> User | None:
        """The person, if what they agreed to still stands."""
        session, code = self.server.session, authorization_code.row
        user = session.get(User, code.user_id, populate_existing=True)
        if user is None or user.session_version != code.session_version:
            return None
        if opened(session, self.server.auth, user, code.portfolio_id) is None:
            return None
        if code.connection_id is None and open_count(session, user.id) >= MAX_CONNECTIONS:
            return None
        return user

    def delete_authorization_code(self, authorization_code: _Code) -> None:
        """Kept, and marked as used (`save_token`)."""


class _RefreshGrant(RefreshTokenGrant):  # type: ignore[misc]
    TOKEN_ENDPOINT_AUTH_METHODS = ("none",)
    INCLUDE_NEW_REFRESH_TOKEN = True  # a new one at each use (Authlib's default keeps the old one)
    server: Server

    def authenticate_refresh_token(self, refresh_token: str) -> _Token | None:
        session = self.server.session
        token = _find(session, ConnectorToken.refresh_hash, refresh_token)
        if token is None:
            return None
        if token.connection.client_id != self.request.client.row.id:
            return None
        if usable(session, self.server.auth, token.connection.id) is None:
            return None  # refused as any other bad token, so the assistant asks to sign in again
        if token.row.discarded_at is None and token.row.replaced_at is None:
            return token
        if self._answer_was_lost(token.row):
            return token
        end_for_reuse(session, token.connection.id)
        return None

    def _answer_was_lost(self, row: ConnectorToken) -> bool:
        """Whether a used token may ask again: soon after, and once its successor, which nobody
        has used, is put out of use."""
        if row.discarded_at is not None or row.replaced_at is None:
            return False
        now = datetime.now(UTC)
        if now - row.replaced_at > LOST_ANSWER:
            return False
        successors = self.server.session.scalars(
            select(ConnectorToken).where(ConnectorToken.parent_id == row.id)
        ).all()
        if len(successors) != 1:  # it asked again already
            return False
        # One statement, so that a first use at the same moment is either seen here or sees this.
        discarded = self.server.session.execute(
            update(ConnectorToken)
            .where(
                ConnectorToken.id == successors[0].id,
                ConnectorToken.used_at.is_(None),
                ConnectorToken.replaced_at.is_(None),
            )
            .values(discarded_at=now)
        )
        return bool(discarded.rowcount == 1)  # type: ignore[attr-defined]

    def authenticate_user(self, refresh_token: _Token) -> User | None:
        return self.server.session.get(User, refresh_token.connection.user_id)

    def _validate_token_scope(self, token: _Token) -> None:
        """What the request asks for changes nothing: the answer names what the connection has. An
        assistant asks for all it once had, also after something was turned off."""

    def revoke_old_credential(self, refresh_token: _Token) -> None:
        """Done with the new one (`save_token`)."""


class _Revocation(RevocationEndpoint):  # type: ignore[misc]
    CLIENT_AUTH_METHODS = ("none",)
    server: Server

    def query_token(self, token_string: str, token_type_hint: str | None) -> _Token | None:
        session = self.server.session
        found = _find(session, ConnectorToken.refresh_hash, token_string)
        return found or _find(session, ConnectorToken.access_hash, token_string)

    def revoke_token(self, token: _Token, request: _Request) -> None:
        if token.is_access:
            token.row.access_until = datetime.now(UTC)
        else:  # the assistant was disconnected at its side
            connections.end(self.server.session, token.connection.id)


def _find(session: Session, column: Any, secret: str) -> _Token | None:
    """A token and its connection, read again once the person's row is held."""
    query = (
        select(ConnectorToken, Connection)
        .join(Connection, Connection.id == ConnectorToken.connection_id)
        .where(column == digest(secret))
    )
    found = session.execute(query).first()
    if found is None:
        return None
    connections.lock_user(session, found[1].user_id)
    found = session.execute(query.execution_options(populate_existing=True)).first()
    if found is None:
        return None
    return _Token(found[0], found[1], is_access=column is ConnectorToken.access_hash)


def end_for_reuse(session: Session, connection_id: int) -> None:
    """A replaced token was used: someone else may have it, so neither goes on."""
    connections.end(session, connection_id)
    session.commit()
    log.warning("connector: connection %d ended, as a replaced token was used", connection_id)


def opened(
    session: Session, auth: AuthConfig, user: User, portfolio_id: int | None
) -> tuple[int, Role] | None:
    """The portfolio a connection opens now and the person's role in it; None when it may not be
    used: they may no longer sign in or open the portfolio. A connection to the demo (None) opens
    the one shown now, and never another; one to a portfolio never opens the demo."""
    if user.is_local or not is_allowed(session, auth, user.email):
        return None
    if portfolio_id is None:
        demo = demo_portfolio(session)
        return None if demo is None else (demo.id, Role.VIEW)
    portfolio = session.get(Portfolio, portfolio_id)
    if portfolio is None or portfolio.is_demo:
        return None
    role = role_in(session, user, portfolio_id)
    return None if role is None else (portfolio_id, role)


def usable(
    session: Session, auth: AuthConfig, connection_id: int
) -> tuple[User, Connection, int, Role] | None:
    """The person and connection behind an open connection, with the portfolio it opens now and the
    person's role there; None when it may not be used now."""
    found = session.execute(
        select(User, Connection)
        .join(Connection, Connection.user_id == User.id)
        .where(Connection.id == connection_id, connections.is_open(datetime.now(UTC)))
        .execution_options(populate_existing=True)
    ).first()
    if found is None:
        return None
    opens = opened(session, auth, found[0], found[1].portfolio_id)
    return (found[0], found[1], *opens) if opens is not None else None


def open_count(session: Session, user_id: int) -> int:
    query = (
        select(func.count())
        .select_from(Connection)
        .join(User, User.id == Connection.user_id)
        .where(Connection.user_id == user_id, connections.is_open(datetime.now(UTC)))
    )
    return session.scalar(query) or 0


class Server(AuthorizationServer):  # type: ignore[misc]
    """The authorization server for one request, in one database session."""

    def __init__(self, session: Session, auth: AuthConfig) -> None:
        super().__init__()
        self.session, self.auth = session, auth
        self._fetch = False
        self.register_grant(_CodeGrant, [_S256(required=True), _Resource()])
        self.register_grant(_RefreshGrant)
        self.register_endpoint(_Revocation)

    # What Authlib asks for -----------------------------------------------------------------

    def query_client(self, client_id: str) -> Client | None:
        try:
            clients.check_address(client_id)
        except clients.DocumentError:
            return None
        row = self.session.scalar(
            select(ConnectorClient).where(ConnectorClient.address == client_id)
        )
        if self._fetch and (row is None or row.fresh_until <= datetime.now(UTC)):
            row = self._read_client(client_id)
        return Client(row) if row is not None else None

    def _read_client(self, client_id: str) -> ConnectorClient | None:
        # Nothing is held in the database while a stranger's server takes its time.
        self.session.commit()
        try:
            document = clients.read(client_id)
        except clients.DocumentError as e:
            log.info("connector: an assistant's document can't be used: %s", e)
            return None
        find = select(ConnectorClient).where(ConnectorClient.address == client_id)
        again = False
        while True:
            row = self.session.scalar(find)
            if row is None:
                row = ConnectorClient(address=client_id)
                self.session.add(row)
            row.name, row.redirect_uris = document.name, document.redirect_uris
            # One request asks for it more than once: it stays good for that long at least.
            row.fresh_until = datetime.now(UTC) + timedelta(seconds=max(document.max_age, 30))
            try:
                self.session.commit()
            except (IntegrityError, StaleDataError):
                # Someone else's request stored it, or cleared it away, at the same moment.
                self.session.rollback()
                if again:
                    raise
                again = True
                continue
            return row

    def generate_token(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "token_type": "Bearer",
            "access_token": secrets.token_urlsafe(32),
            "refresh_token": secrets.token_urlsafe(32),
            "expires_in": int(ACCESS_LIFETIME.total_seconds()),
        }

    def save_token(self, token: dict[str, Any], request: _Request) -> None:
        now = datetime.now(UTC)
        if request.authorization_code is not None:
            connection, parent = self._exchange(request.authorization_code.row, now), None
        else:
            old: _Token = request.refresh_token
            old.row.replaced_at = old.row.replaced_at or now
            connection, parent = old.connection, old.row.id
        self.session.add(
            ConnectorToken(
                connection_id=connection.id,
                parent_id=parent,
                access_hash=digest(token["access_token"]),
                refresh_hash=digest(token["refresh_token"]),
                created_at=now,
                access_until=now + ACCESS_LIFETIME,
            )
        )
        # What it has, never what was asked for.
        token["scope"] = f"{connection.allowed} {OFFLINE}"

    def _exchange(self, code: ConnectorCode, now: datetime) -> Connection:
        """Make the connection the person agreed to, or renew the one they chose: its old tokens
        stop working now, and are then only refused."""
        session = self.session
        for closed in session.scalars(
            select(Connection.id)
            .join(User, User.id == Connection.user_id)
            .where(Connection.user_id == code.user_id, ~connections.is_open(now))
        ).all():
            if closed != code.connection_id:
                connections.end(session, closed)
        if code.connection_id is None:
            connection = Connection(
                user_id=code.user_id, portfolio_id=code.portfolio_id, client_id=code.client_id
            )
            session.add(connection)
        else:
            connection = session.get_one(Connection, code.connection_id, populate_existing=True)
            session.execute(
                delete(ConnectorToken).where(ConnectorToken.connection_id == connection.id)
            )
            session.execute(
                delete(ConnectorCode).where(
                    ConnectorCode.connection_id == connection.id, ConnectorCode.id != code.id
                )
            )
        connection.allowed = code.allowed
        connection.details_since = (
            (connection.details_since or now) if Permission.DETAILS in parse(code.allowed) else None
        )
        connection.host = redirect_host(code.redirect_uri)
        connection.session_version = code.session_version
        connection.agreed_at = now
        connection.last_used_at = None
        session.flush()
        code.used_at, code.connection_id = now, connection.id
        return connection

    def send_signal(self, name: str, *args: Any, **kwargs: Any) -> None:
        """Nothing listens."""

    def create_oauth2_request(self, request: _Request) -> _Request:
        return request

    def handle_response(self, status: int, body: Any, headers: list[tuple[str, str]]) -> Answer:
        answer = Answer(status, dict(body) if body else {}, dict(headers))
        if answer.location is not None:
            # Which server answers, in errors too (RFC 9207).
            answer.headers["Location"] = add_params_to_uri(
                answer.location, [("iss", self.auth.public_url)]
            )
        return answer

    # What the routes call ------------------------------------------------------------------

    def _request(self, method: str, path: str, pairs: list[tuple[str, str]]) -> _Request:
        request = _Request(method, f"{self.auth.public_url}{path}", pairs)
        request.resource = address(self.auth)
        return request

    def check_authorization(self, pairs: list[tuple[str, str]], *, fetch: bool) -> Any:
        """The checked authorization request (Authlib's grant). Raises OAuth2Error, which has a
        redirect address only when that is one the client's document lists."""
        self._fetch = fetch
        try:
            return self.get_consent_grant(self._request("GET", AUTHORIZE_PATH, pairs))
        finally:
            self._fetch = False

    def refuse(self, error: OAuth2Error) -> Answer:
        answer: Answer = self.handle_error_response(None, error)
        return answer

    def answer_authorization(self, pairs: list[tuple[str, str]], agreed: Agreed | None) -> Answer:
        """Where the person goes with a code, or with their refusal."""
        grant = self.check_authorization(pairs, fetch=False)
        answer: Answer = self.create_authorization_response(
            grant.request, grant_user=agreed, grant=grant
        )
        return answer

    def token(self, pairs: list[tuple[str, str]]) -> Answer:
        request = self._request("POST", TOKEN_PATH, pairs)
        refused = self._refuse_form(request, resource=True)
        return refused or self._finish(self.create_token_response(request))

    def revoke(self, pairs: list[tuple[str, str]]) -> Answer:
        request = self._request("POST", TOKEN_PATH, pairs)
        refused = self._refuse_form(request, resource=False)
        return refused or self._finish(self.create_endpoint_response("revocation", request))

    def _refuse_form(self, request: _Request, *, resource: bool) -> Answer | None:
        try:
            if any(len(v) > 1 for k, v in request.payload.datalist.items() if k != "resource"):
                raise InvalidRequestError("A parameter is repeated")
            if resource:
                request.check_resource()
        except OAuth2Error as error:
            return self.refuse(error)
        return None

    def _finish(self, answer: Answer) -> Answer:
        """Keep what a successful answer says; a refusal leaves nothing but what it has committed
        itself (a connection that ended)."""
        if answer.status == 200:
            self.session.commit()
        else:
            self.session.rollback()
        return answer


# ---------------------------------------------------------------------------------------------
# A consent being asked.


def redirect_host(uri: str) -> str:
    """The host a person is sent back to, as they are shown it."""
    return urlsplit(uri).hostname or ""


def keep_request(session: Session, user: User, client: ConnectorClient, query: str) -> str:
    """Keep a checked request for the person; the key of its consent page."""
    now = datetime.now(UTC)
    session.execute(
        delete(ConnectorRequest).where(ConnectorRequest.created_at <= now - REQUEST_LIFETIME)
    )
    session.execute(
        delete(ConnectorCode).where(
            ConnectorCode.used_at.is_(None), ConnectorCode.created_at <= now - REQUEST_LIFETIME
        )
    )
    newest = (
        select(ConnectorRequest.id)
        .where(ConnectorRequest.user_id == user.id)
        .order_by(ConnectorRequest.id.desc())
        .limit(MAX_WAITING - 1)
    )
    kept = session.scalars(newest).all()
    session.execute(
        delete(ConnectorRequest).where(
            ConnectorRequest.user_id == user.id, ConnectorRequest.id.not_in(kept)
        )
    )
    # Documents nothing goes by any more (a day later, so that none is in use meanwhile).
    unused = [
        ~select(table.id).where(table.client_id == ConnectorClient.id).exists()
        for table in (Connection, ConnectorCode, ConnectorRequest)
    ]
    session.execute(
        delete(ConnectorClient).where(
            ConnectorClient.id != client.id,
            ConnectorClient.fresh_until <= now - timedelta(days=1),
            *unused,
        )
    )
    key = secrets.token_urlsafe(24)
    session.add(
        ConnectorRequest(
            key_hash=digest(key), user_id=user.id, client_id=client.id, query=query, created_at=now
        )
    )
    session.commit()
    return key


def knows(session: Session, user: User, address: str) -> bool:
    """Whether the person has agreed to this assistant before and is still connected."""
    found = session.scalar(
        select(Connection.id)
        .join(ConnectorClient, ConnectorClient.id == Connection.client_id)
        .join(User, User.id == Connection.user_id)
        .where(
            Connection.user_id == user.id,
            ConnectorClient.address == address,
            connections.is_open(datetime.now(UTC)),
        )
        .limit(1)
    )
    return found is not None


def waiting_request(session: Session, user: User, key: str) -> ConnectorRequest | None:
    """The person's own request, while it waits: anyone else's answers as a missing one."""
    return session.scalar(
        select(ConnectorRequest).where(
            ConnectorRequest.key_hash == digest(key),
            ConnectorRequest.user_id == user.id,
            ConnectorRequest.created_at > datetime.now(UTC) - REQUEST_LIFETIME,
        )
    )


def take_request(session: Session, request: ConnectorRequest) -> bool:
    """Answer it: once, so False for the second of two answers."""
    gone = session.execute(delete(ConnectorRequest).where(ConnectorRequest.id == request.id))
    return bool(gone.rowcount == 1)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------------------------
# The connector's own address: who calls.


@dataclass(frozen=True)
class Caller:
    """Who an assistant's request is for, as of this request."""

    connection_id: int
    user_id: int
    portfolio_id: int
    role: Role
    allowed: frozenset[Permission]
    client: str
    demo: bool  # the connection is to the demo: `portfolio_id` is the one shown now


def call(session: Session, auth: AuthConfig, access_token: str) -> Caller | None:
    """The caller behind an access token, None when it isn't (or no longer) good. Marks it as
    used."""
    now = datetime.now(UTC)
    found = session.execute(
        select(ConnectorToken.id, ConnectorToken.connection_id, ConnectorToken.access_until,
               ConnectorToken.used_at, ConnectorToken.discarded_at)
        .where(ConnectorToken.access_hash == digest(access_token))
    ).first()  # fmt: skip
    if found is None:
        return None
    discarded = found.discarded_at is not None
    if not discarded and found.used_at is None:
        # In one statement, as `_answer_was_lost` puts an unused one out of use.
        used = session.execute(
            update(ConnectorToken)
            .where(
                ConnectorToken.id == found.id,
                ConnectorToken.discarded_at.is_(None),
            )
            .values(used_at=func.coalesce(ConnectorToken.used_at, now))
        )
        discarded = used.rowcount != 1  # type: ignore[attr-defined]
        session.commit()
    if discarded:
        token = _find(session, ConnectorToken.access_hash, access_token)
        if token is not None:
            end_for_reuse(session, token.connection.id)
        return None
    if found.access_until <= now:
        return None
    behind = usable(session, auth, found.connection_id)
    if behind is None:
        return None
    user, connection, portfolio_id, role = behind
    client = session.get_one(ConnectorClient, connection.client_id)
    return Caller(
        connection_id=connection.id,
        user_id=user.id,
        portfolio_id=portfolio_id,
        role=role,
        allowed=parse(connection.allowed) & OF_ROLE[role],
        client=client.address,
        demo=connection.portfolio_id is None,
    )


def count_call(session: Session, connection_id: int) -> int:
    """Count a call of the connection and say how many it made in this minute. Every instance counts
    in the one row."""
    now = datetime.now(UTC)
    minute = int(now.timestamp()) // 60
    calls = session.scalar(
        update(Connection)
        .where(Connection.id == connection_id)
        .values(
            calls=case((Connection.minute == minute, Connection.calls + 1), else_=1),
            minute=minute,
            last_used_at=now,
        )
        .returning(Connection.calls)
        .execution_options(synchronize_session=False)
    )
    session.commit()
    return calls or 0
