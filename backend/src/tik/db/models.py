"""ORM models. See docs/plan/03-data-model.md, "Data model"."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    Select,
    String,
    Text,
    UniqueConstraint,
    event,
    false,
    select,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm.attributes import set_committed_value

from tik.db.base import Base, str_enum
from tik.db.enums import (
    AccountKind,
    AccountSetting,
    AddressCheck,
    AssetClass,
    CashModel,
    CashSource,
    ClaimField,
    ClaimStatus,
    CostKind,
    CurrencySource,
    ErrorKind,
    FeedbackStatus,
    FeeSource,
    FetchStatus,
    FxSource,
    ImportStatus,
    Institution,
    JobKind,
    JobStatus,
    KindSource,
    Locale,
    MappingCondition,
    Occupancy,
    PaidBy,
    PortfolioGroup,
    PriceSource,
    PriceUnit,
    PropertyItem,
    PropertyValueKind,
    ProposalStatus,
    Region,
    ReportCadence,
    ReportKind,
    Role,
    SecurityKind,
    SentKind,
    SentStatus,
    SplitSource,
    Style,
    SuggestionField,
    SuggestionStatus,
    TrackDataset,
    TransactionType,
    TransferOutcome,
)
from tik.db.types import Money, UTCDateTime
from tik.text import decode_entities, track_label

ZERO = Decimal(0)


# The local built-in user's reserved address: `.invalid` can never be a real account's.
LOCAL_USER_EMAIL = "local@tik.invalid"


class Portfolio(Base):
    """A portfolio: whose data it is (see "Users and portfolios"). Its name is unique among the
    portfolios a user can open, not across the database, so that's checked in code.

    `is_demo` marks the demo portfolio, invented data that `tik demo build` makes
    (docs/plan/20-demo-portfolio.md): at most one, found by this flag and never by its name.
    `hidden_since` is set while nobody may open the portfolio: a demo still being built, or the
    one it replaced until its rows are deleted."""

    __tablename__ = "portfolios"
    __table_args__ = (
        Index(
            "uq_portfolios_is_demo",
            "is_demo",
            unique=True,
            sqlite_where=text("is_demo"),
            postgresql_where=text("is_demo"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    locale: Mapped[Locale] = mapped_column(str_enum(Locale, "locale"), default=Locale.HE)
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    hidden_since: Mapped[datetime | None] = mapped_column(UTCDateTime)


class User(Base):
    """Who signs in. The local built-in user (`is_local`) is a manager of every portfolio
    without membership rows; it has the reserved email and never signs in.

    Someone who signed in is known by (`oidc_issuer`, `oidc_sub`): a subject is unique only within
    its provider. `google_sub` is the same subject for Google's accounts, which the previous
    release reads: written in step, and read only for a row that release added (both others are
    null then). A later release drops it."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            f"NOT is_local OR (google_sub IS NULL AND email = '{LOCAL_USER_EMAIL}')",
            name="local_user",
        ),
        # Both or neither, and never the local user's.
        CheckConstraint(
            "(oidc_issuer IS NULL) = (oidc_sub IS NULL) AND (NOT is_local OR oidc_sub IS NULL)",
            name="oidc_identity",
        ),
        Index("uq_users_oidc_identity", "oidc_issuer", "oidc_sub", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True)
    oidc_issuer: Mapped[str | None] = mapped_column(String(255))
    oidc_sub: Mapped[str | None] = mapped_column(String(255))
    email: Mapped[str] = mapped_column(String(320), unique=True)  # lower case
    name: Mapped[str] = mapped_column(String(200))
    locale: Mapped[Locale] = mapped_column(str_enum(Locale, "locale"), default=Locale.HE)
    is_local: Mapped[bool] = mapped_column(Boolean, default=False)
    # Which session cookies count: "sign out on all devices" adds one, and a cookie with another
    # version is refused (`tik.api.deps.identify`). A cookie without one is version 0.
    session_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    @property
    def has_signed_in(self) -> bool:
        """Whether an account is linked to the row: it is, from the first sign-in."""
        return self.oidc_sub is not None or self.google_sub is not None

    @property
    def is_admin(self) -> bool:
        """Whether the operator made this user an admin: from the settings' admin emails, never a
        column, so a database write can't grant it. `tik.api.deps.identify` sets it per request;
        the local user always is one."""
        return getattr(self, "_admin", self.is_local)

    @is_admin.setter
    def is_admin(self, value: bool) -> None:
        self._admin = value


class UserSecret(Base):
    """A user's API keys for one fetch source (`kind`), as one Fernet token over a JSON object of
    the key fields: encrypted with `TIK_ENCRYPTION_KEY` (`tik.secrets`), so a leak of the
    database alone exposes none. Hosted only; locally the keys stay in `.env`."""

    __tablename__ = "user_secrets"
    __table_args__ = (UniqueConstraint("user_id", "kind"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(32))  # "kraken" or "ibkr" (ingest/fetch.SOURCES)
    ciphertext: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class PushDevice(Base):
    """A browser (an installed app, a phone) in which a user turned notifications on: the address
    its push service gave it and the two keys messages to it are encrypted with (old#357;
    `tik.push`). Hosted only. The address is a secret: never logged or sent back."""

    __tablename__ = "push_devices"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    address: Mapped[str] = mapped_column(String(1000), unique=True)
    p256dh: Mapped[str] = mapped_column(String(100))
    auth: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # What it is told (`NotificationKind`). Approvals are on by default: the previous release, where
    # they are the only kind, saves devices without this column. The others hold when they were
    # turned on (NULL: off), since nothing from before that is sent.
    approvals: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    report_due_since: Mapped[datetime | None] = mapped_column(UTCDateTime)
    invitations_since: Mapped[datetime | None] = mapped_column(UTCDateTime)
    updates_failing_since: Mapped[datetime | None] = mapped_column(UTCDateTime)
    questions_since: Mapped[datetime | None] = mapped_column(UTCDateTime)
    files_waiting_since: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Notification(Base):
    """Something a user is told once on their devices (old#360; `tik.notify`): the row is what keeps
    a second run from telling it again. `sent_at` NULL: it waits for the morning, couldn't be
    sent, or was there before the switch was turned on (a question, which has no time of its own:
    `created_at` is when it was first seen). The key names the event within its code: an account's
    missing period, a question, a file, an invitation, a run of failures."""

    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("user_id", "code", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(32))
    key: Mapped[str] = mapped_column(String(100))
    # CASCADE: a record of what was told never keeps an account or a portfolio.
    portfolio_id: Mapped[int | None] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("user_id", "portfolio_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("portfolios.id"), index=True)
    role: Mapped[Role] = mapped_column(str_enum(Role, "role"))


class Invitation(Base):
    """A manager's invitation of an email to a portfolio, with a role. It gives no access: only
    the account with that email accepting it makes a membership (and removes it), so a pending
    one is never read as access, by this release or the previous one (decided 06/12/2026,
    old#336). Declining or cancelling deletes it."""

    __tablename__ = "invitations"
    __table_args__ = (UniqueConstraint("portfolio_id", "email"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("portfolios.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)  # lower case
    role: Mapped[Role] = mapped_column(str_enum(Role, "role"))
    invited_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class AllowedPerson(Base):
    """An email an admin let sign in from the app, besides those in the operator's settings
    (decided 06/12/2026, old#356; `tik.people`). It gives no portfolio and never makes an admin."""

    __tablename__ = "allowed_people"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)  # lower case
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class ConnectorClient(Base):
    """An assistant's Client ID Metadata Document, as last read (`tik.connector.clients`;
    docs/plan/21-connector-for-ai-assistants.md): its address is its id. Read again when a person
    is sent to agree after `fresh_until`; the token address goes by what is stored."""

    __tablename__ = "connector_clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    address: Mapped[str] = mapped_column(String(500), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    redirect_uris: Mapped[list[str]] = mapped_column(JSON)
    fresh_until: Mapped[datetime] = mapped_column(UTCDateTime)


class ConnectorRequest(Base):
    """An assistant's checked authorization request, waiting for the person it was made by to agree
    or decline on the consent page: for 10 minutes, and answered once (the answer deletes it)."""

    __tablename__ = "connector_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)  # SHA-256 of what the page has
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("connector_clients.id"), index=True)
    query: Mapped[str] = mapped_column(String(2000))  # the request as the assistant sent it
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Connection(Base):
    """A person's assistant connected to one portfolio. What it may do is read from here on every
    request (`allowed`: permissions by name, space-separated; `tik.connector.permissions`), never
    from its token. Disconnecting deletes the row, and its tokens and codes with it.

    `portfolio_id` of None is the demo, whichever portfolio that is now: each build replaces it and
    deletes the old one with all that points at it."""

    __tablename__ = "connections"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    portfolio_id: Mapped[int | None] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    client_id: Mapped[int] = mapped_column(ForeignKey("connector_clients.id"), index=True)
    host: Mapped[str] = mapped_column(String(255))  # where the person was sent back to
    allowed: Mapped[str] = mapped_column(String(100))
    details_since: Mapped[datetime | None] = mapped_column(UTCDateTime)  # full details, if allowed
    session_version: Mapped[int] = mapped_column(Integer)  # the user's, when they agreed
    agreed_at: Mapped[datetime] = mapped_column(UTCDateTime)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Calls in the minute (since 1970) they were last counted in.
    minute: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    calls: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class ConnectorCode(Base):
    """An authorization code: what the person agreed to, until the assistant exchanges it (60
    seconds). `connection_id` is the connection it renews, or once used the one it made; a used
    code stays while that consent does, since using it again ends the connection. `portfolio_id` of
    None is the demo, as in `Connection`."""

    __tablename__ = "connector_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    portfolio_id: Mapped[int | None] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    client_id: Mapped[int] = mapped_column(ForeignKey("connector_clients.id"), index=True)
    connection_id: Mapped[int | None] = mapped_column(
        ForeignKey("connections.id", ondelete="CASCADE"), index=True
    )
    allowed: Mapped[str] = mapped_column(String(100))
    redirect_uri: Mapped[str] = mapped_column(String(2000))
    code_challenge: Mapped[str] = mapped_column(String(128))
    session_version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class ConnectorToken(Base):
    """An access token and its refresh token, by SHA-256 only. `replaced_at`: the refresh token was
    used, and `parent_id` of the next pair names this one. `discarded_at`: the pair was a successor
    nobody used, replaced by another for a lost answer; using it ends the connection."""

    __tablename__ = "connector_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    connection_id: Mapped[int] = mapped_column(
        ForeignKey("connections.id", ondelete="CASCADE"), index=True
    )
    parent_id: Mapped[int | None] = mapped_column(Integer, index=True)
    access_hash: Mapped[str] = mapped_column(String(64), unique=True)
    refresh_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    access_until: Mapped[datetime] = mapped_column(UTCDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # the access token's first use
    replaced_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    discarded_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Proposal(Base):
    """An answer that a person's assistant proposed to one of tik's questions, or tags for a
    security, for a manager to approve on Data (`tik.proposals`; docs/plan/21, "Proposed answers").
    It counts nowhere. `subject` names what it is about by what survives a rebuild (an account and a
    fingerprint, an account and a day), never by a transaction's id; `asked` is a digest of what the
    question asked then, so that one that now asks something else isn't answered by it."""

    __tablename__ = "proposals"
    __table_args__ = (
        # One waits per question.
        Index(
            "uq_proposals_waiting",
            "portfolio_id",
            "subject",
            unique=True,
            sqlite_where=text("status = 'waiting'"),
            postgresql_where=text("status = 'waiting'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    # Whose assistant sent it, and through which connection, while they are there.
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    connection_id: Mapped[int | None] = mapped_column(
        ForeignKey("connections.id", ondelete="SET NULL"), index=True
    )
    subject: Mapped[str] = mapped_column(String(150))
    asked: Mapped[str] = mapped_column(String(64))
    # The question's id as the assistant named it, to tell it which one this is. None: tags.
    question: Mapped[str | None] = mapped_column(String(100))
    answer: Mapped[dict[str, Any]] = mapped_column(JSON)
    reason: Mapped[str] = mapped_column(String(500))
    source: Mapped[str] = mapped_column(String(300))
    status: Mapped[ProposalStatus] = mapped_column(
        str_enum(ProposalStatus, "proposal_status"), default=ProposalStatus.WAITING
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # or when it ended
    decided_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )


class ConnectorChange(Base):
    """A setting of an account that a person's assistant changed at once (`tik.account_changes`;
    docs/plan/21, "Settings changed directly"), to list in Settings and to undo. An expected report
    of None is the one its source gives."""

    __tablename__ = "connector_changes"

    id: Mapped[int] = mapped_column(primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    # Whose assistant, and through which connection, while they are there.
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    connection_id: Mapped[int | None] = mapped_column(
        ForeignKey("connections.id", ondelete="SET NULL"), index=True
    )
    assistant: Mapped[str] = mapped_column(String(100))  # its name then: a connection may end
    setting: Mapped[AccountSetting] = mapped_column(str_enum(AccountSetting, "account_setting"))
    old_value: Mapped[str | None] = mapped_column(String(200))
    new_value: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    undone_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class ConnectorFile(Base):
    """An original file that a person's assistant sends to a one-time address, and the address
    itself, by SHA-256 only (`tik.sent_files`; docs/plan/21, "An original file"). A report then
    waits as an import like one the person adds; a price file or a list of sales waits here."""

    __tablename__ = "connector_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    portfolio_id: Mapped[int] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    # Whose assistant, and through which connection, while they are there.
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    connection_id: Mapped[int | None] = mapped_column(
        ForeignKey("connections.id", ondelete="SET NULL"), index=True
    )
    assistant: Mapped[str | None] = mapped_column(String(100))  # its name then
    file_name: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    until: Mapped[datetime] = mapped_column(UTCDateTime)  # the address is good, or being used
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    kind: Mapped[SentKind | None] = mapped_column(str_enum(SentKind, "sent_kind"))
    status: Mapped[SentStatus] = mapped_column(
        str_enum(SentStatus, "sent_status"), default=SentStatus.ADDRESS
    )
    # A report's import. NULL again once that is deleted, with the property it was of.
    import_id: Mapped[int | None] = mapped_column(
        ForeignKey("imports.id", ondelete="SET NULL"), index=True
    )
    raw_path: Mapped[str | None] = mapped_column(String(1000))  # of a file that waits here
    settled_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (UniqueConstraint("portfolio_id", "institution", "external_account_no"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("portfolios.id"), index=True)
    institution: Mapped[Institution] = mapped_column(str_enum(Institution, "institution"))
    external_account_no: Mapped[str | None] = mapped_column(String(64))
    display_name: Mapped[str] = mapped_column(String(200))
    account_kind: Mapped[AccountKind] = mapped_column(str_enum(AccountKind, "account_kind"))
    cash_model: Mapped[CashModel] = mapped_column(str_enum(CashModel, "cash_model"))
    base_currency: Mapped[str] = mapped_column(String(8))
    opened_at: Mapped[date | None] = mapped_column(Date)
    manual_cash_balance: Mapped[Decimal | None] = mapped_column(Money)
    # A later start date T chosen by the user (see "Anchoring and start date").
    manual_start_date: Mapped[date | None] = mapped_column(Date)
    # Which total it counts in; None means the kind's default (`group` below).
    portfolio_group: Mapped[PortfolioGroup | None] = mapped_column(
        str_enum(PortfolioGroup, "portfolio_group")
    )

    # The report expected and when it's due; None means the source's
    # (`tik.reconcile.cadence.expected_cadence`).
    report_cadence: Mapped[ReportCadence | None] = mapped_column(
        str_enum(ReportCadence, "report_cadence")
    )
    # Whether a report tik fetched for it is saved without a click when it only adds rows
    # (`tik.ingest.fetch.save_if_ready`). Means nothing for a source without an API.
    auto_save_fetches: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    # A pension account's linked track (reconcile/track_link.py). `pension_track_answered_at`
    # set means answered: with no track it says "none of these". The basis is the word set of
    # the latest yearly report's track name when answered; a newer name that matches another
    # track asks again.
    pension_track_id: Mapped[int | None] = mapped_column(ForeignKey("pension_tracks.track_id"))
    pension_track_answered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    pension_track_basis: Mapped[str | None] = mapped_column(Text)

    # Whether an emptied account is closed (reconcile/closed.py). Each holds the data date the
    # question was answered for, and the answer holds for data through that day only: the day
    # `closed_through` names it is closed ("yes"), `kept_open_through` it keeps expecting reports
    # ("no"). NULL both: not answered. An answer clears the other; undo clears both.
    closed_through: Mapped[date | None] = mapped_column(Date)
    kept_open_through: Mapped[date | None] = mapped_column(Date)

    @property
    def group(self) -> PortfolioGroup:
        return self.portfolio_group or self.account_kind.default_group


def portfolio_accounts(portfolio_id: int) -> Select[Account]:
    """The portfolio's accounts, which every figure counts."""
    return select(Account).where(Account.portfolio_id == portfolio_id).order_by(Account.id)


def reported_accounts(portfolio_id: int) -> Select[Account]:
    """Those that reports tell about: all but the properties. For the checks, the questions and
    Transactions, where a property has nothing to say (no report, no coverage, no securities)."""
    return portfolio_accounts(portfolio_id).where(Account.account_kind != AccountKind.PROPERTY)


class Property(Base):
    """The details of a property, which is an account of kind `property`
    (docs/plan/03-data-model.md, "Properties"): its name and currency are the account's, and its
    purchase is a dated value. Written by `tik.properties`."""

    __tablename__ = "properties"

    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    country: Mapped[str] = mapped_column(String(2))  # ISO 3166-1 alpha-2, upper case
    city: Mapped[str | None] = mapped_column(String(200))
    street: Mapped[str | None] = mapped_column(String(300))  # with the house number
    area_sqm: Mapped[Decimal | None] = mapped_column(Money)
    occupancy: Mapped[Occupancy] = mapped_column(str_enum(Occupancy, "occupancy"))
    has_mortgage: Mapped[bool | None] = mapped_column(Boolean)  # None: not said
    # The house-price index that carries its value, e.g. "cbs:60400" (`tik.marketdata.house_index`);
    # None: no index, so the value stays flat.
    index_series: Mapped[str | None] = mapped_column(String(32))
    # The last month whose missing mortgage notice the user doesn't want to be asked for.
    notices_dismissed_to: Mapped[date | None] = mapped_column(Date)
    # The costs of buying it as one sum, as typed before they were rows of their own
    # (`PropertyRow`). No longer read: `tik migrate` moves a value here into a row and clears it
    # (`tik.reconcile.typed_rows.adopt_old_costs`). Dropped in a later release.
    purchase_costs: Mapped[Decimal | None] = mapped_column(Money)
    # Where it is, as the lookup of its street and city found it (`tik.marketdata.geocode`). The
    # address as typed stays; the point counts only once confirmed.
    address_check: Mapped[AddressCheck | None] = mapped_column(
        str_enum(AddressCheck, "address_check")
    )
    matched_address: Mapped[str | None] = mapped_column(String(600))
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    # Its page on nadlan.gov.il, e.g. "address:123" (`tik.properties.nadlan_url`): only a link, as
    # tik never reads the site.
    nadlan_page: Mapped[str | None] = mapped_column(String(32))
    # Its block, parcel and sub-parcel in Israel's land registry, e.g. "10001-20-3"
    # (`tik.land_parcel`), to tell the sales in its building.
    land_parcel: Mapped[str | None] = mapped_column(String(32))


class PropertyValue(Base):
    """What a property was worth on a day, as the user entered it, in the account's currency. The
    purchase is one of these, at most one per property."""

    __tablename__ = "property_values"
    __table_args__ = (
        UniqueConstraint("account_id", "date", "kind"),
        Index(
            "uq_property_values_purchase",
            "account_id",
            unique=True,
            sqlite_where=text("kind = 'purchase'"),
            postgresql_where=text("kind = 'purchase'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("properties.account_id", ondelete="CASCADE"))
    date: Mapped[date] = mapped_column(Date)
    # Only the month is known: `date` is its first day, and it is shown as the month.
    month_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    amount: Mapped[Decimal] = mapped_column(Money)
    kind: Mapped[PropertyValueKind] = mapped_column(
        str_enum(PropertyValueKind, "property_value_kind")
    )
    # Of an estimate tik made from sales (`tik.analytics.comparable_sales`): its range, and the
    # sales as entered. None for an amount the user typed.
    low: Mapped[Decimal | None] = mapped_column(Money)
    high: Mapped[Decimal | None] = mapped_column(Money)
    sales: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON(none_as_null=True))


class PropertyRow(Base):
    """A row of a property typed in its form, rather than read from a file: for now the costs of
    buying it, one per payment (docs/plan/03-data-model.md, "Properties"). The analytics count it
    through a transaction tik derives from it (`tik.reconcile.typed_rows`), which a rebuild makes
    afresh, so a rebuild never touches what was typed."""

    __tablename__ = "property_rows"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("properties.account_id", ondelete="CASCADE"), index=True
    )
    item: Mapped[PropertyItem] = mapped_column(str_enum(PropertyItem, "property_item"))
    # None: a cost of buying with no day of its own, counted on the purchase day, wherever that
    # is moved to.
    date: Mapped[date | None] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Money)  # positive, in the property's currency
    kind: Mapped[CostKind | None] = mapped_column(str_enum(CostKind, "cost_kind"))
    # Of a payment of the price: who paid it. None on any other row.
    paid_by: Mapped[PaidBy | None] = mapped_column(str_enum(PaidBy, "paid_by"))


class LoanYear(Base):
    """A loan on a year's mortgage statement: what the year's payments were made of, and what is
    owed at its end (`tik.analytics.loans`). The payments are transactions of the property."""

    __tablename__ = "loan_years"
    __table_args__ = (UniqueConstraint("account_id", "number", "year"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("properties.account_id", ondelete="CASCADE"))
    import_id: Mapped[int] = mapped_column(ForeignKey("imports.id"))
    number: Mapped[str] = mapped_column(String(64))
    year: Mapped[int] = mapped_column(Integer)

    principal: Mapped[Decimal] = mapped_column(Money)
    principal_indexation: Mapped[Decimal] = mapped_column(Money)
    interest: Mapped[Decimal] = mapped_column(Money)
    interest_indexation: Mapped[Decimal] = mapped_column(Money)
    other_payments: Mapped[Decimal] = mapped_column(Money)
    early_repayment_fees: Mapped[Decimal] = mapped_column(Money)
    late_interest: Mapped[Decimal] = mapped_column(Money)

    owed_principal: Mapped[Decimal] = mapped_column(Money)
    owed_indexation: Mapped[Decimal] = mapped_column(Money)
    owed_arrears: Mapped[Decimal] = mapped_column(Money)
    owed_late_interest: Mapped[Decimal] = mapped_column(Money)

    @property
    def owed(self) -> Decimal:
        return (self.owed_principal + self.owed_indexation + self.owed_arrears
                + self.owed_late_interest)  # fmt: skip


class LoanNotice(Base):
    """What a month's notice says a property's mortgage cost, for all the loans paid from one bank
    account. A mortgage can be paid from several: their notices add up."""

    __tablename__ = "loan_notices"
    __table_args__ = (UniqueConstraint("account_id", "bank_account", "month"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("properties.account_id", ondelete="CASCADE"))
    import_id: Mapped[int] = mapped_column(ForeignKey("imports.id", ondelete="CASCADE"))
    bank_account: Mapped[str] = mapped_column(String(12))
    month: Mapped[date] = mapped_column(Date)  # its first day
    interest: Mapped[Decimal] = mapped_column(Money)  # without its indexation
    fees: Mapped[Decimal] = mapped_column(Money)


class Security(Base):
    __tablename__ = "securities"

    id: Mapped[int] = mapped_column(primary_key=True)
    tase_number: Mapped[str | None] = mapped_column(String(32), unique=True)
    isin: Mapped[str | None] = mapped_column(String(12), unique=True)
    symbol: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(300))
    # None when the report doesn't say (Excellence foreign holdings); set on the Securities page.
    currency: Mapped[str | None] = mapped_column(String(8))
    # Where the currency came from (NULL while it is unknown): a manual pick can be corrected,
    # and a report that states another currency replaces it.
    currency_source: Mapped[CurrencySource | None] = mapped_column(
        str_enum(CurrencySource, "currency_source")
    )
    price_unit: Mapped[PriceUnit] = mapped_column(str_enum(PriceUnit, "price_unit"))
    kind: Mapped[SecurityKind] = mapped_column(str_enum(SecurityKind, "security_kind"))
    # Where the kind came from (NULL: the default, or the kind rule's): the rule never changes one
    # the user answered, nor a bond a report states.
    kind_source: Mapped[KindSource | None] = mapped_column(str_enum(KindSource, "kind_source"))
    # Where its price comes from: a Yahoo ticker, or "FUNDER" (an Israeli mutual fund, read
    # from Funder by its security number). Set with `tik ticker`.
    ticker: Mapped[str | None] = mapped_column(String(64))
    gsheet_ticker: Mapped[str | None] = mapped_column(String(64))
    # A Yahoo ticker the refresh job found (by ISIN or Otsar's symbol) and verified against holdings
    # report prices (old#547). A default: below a report's ticker, and the user's own `ticker` wins.
    found_ticker: Mapped[str | None] = mapped_column(String(64))
    # The ticker its stored Yahoo or Funder closes and Yahoo splits were fetched with: a default can
    # change by itself, and the closes of two symbols are never mixed (#275). NULL: none were
    # fetched, or not since this column exists.
    priced_ticker: Mapped[str | None] = mapped_column(String(64))
    # `priced_ticker` now gives prices in another unit than the stored ones, so the refresh refuses
    # them until the ticker is reset (#274, `edit.needs_reset`).
    unit_changed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # The user said it has no Yahoo ticker (old#565): Data's ticker question for it is settled.
    # Shared like the ticker; undone from its drawer, and cleared when a ticker is set.
    no_ticker: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # The refresh job found that this foreign security is a bond (#38, `foreign_bonds.py`): the kind
    # rule makes it one, unless the user answered otherwise.
    found_bond: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # A US Treasury bill's CUSIP, from the Treasury's auction records: its reports state no ISIN.
    cusip: Mapped[str | None] = mapped_column(String(9))


def _decode_name(security: Security, _: object, attrs: Iterable[str] | None = None) -> None:
    """A name stored before importers decoded HTML entities reads without them (#282). The row
    isn't changed: no import or rebuild updates a security's name."""
    if attrs is not None and "name" not in attrs:
        return  # a refresh of other columns: the name may be a change not saved yet
    name = vars(security).get("name")  # absent when this load didn't bring it
    if name is not None and (decoded := decode_entities(name)) != name:
        set_committed_value(security, "name", decoded)


event.listen(Security, "load", _decode_name)
event.listen(Security, "refresh", _decode_name)


class FundMetadata(Base):
    __tablename__ = "fund_metadata"

    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), primary_key=True)
    mgmt_fee_pct: Mapped[Decimal | None] = mapped_column(Money)
    ter_pct: Mapped[Decimal | None] = mapped_column(Money)
    equity_exposure_pct: Mapped[Decimal | None] = mapped_column(Money)
    fx_exposure_pct: Mapped[Decimal | None] = mapped_column(Money)
    bond_exposure_pct: Mapped[Decimal | None] = mapped_column(Money)  # manual only (#280)
    source: Mapped[str | None] = mapped_column(String(200))
    source_url: Mapped[str | None] = mapped_column(String(1000))
    as_of: Mapped[date | None] = mapped_column(Date)
    is_manual: Mapped[bool] = mapped_column(Boolean, default=True)


class SecurityClassification(Base):
    """The user's own class, region, style or manager for a security (shared across portfolios,
    like `fund_metadata`). A null column is no override for that dimension; no row at all when
    every column is null and `guaranteed` is false."""

    __tablename__ = "security_classifications"

    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), primary_key=True)
    asset_class: Mapped[AssetClass | None] = mapped_column(str_enum(AssetClass, "asset_class"))
    region: Mapped[Region | None] = mapped_column(str_enum(Region, "region"))
    style: Mapped[Style | None] = mapped_column(str_enum(Style, "style"))
    guaranteed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    manager: Mapped[str | None] = mapped_column(String(100))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class PortfolioTag(Base):
    """A label the user puts on securities within one portfolio (a theme, a goal); a security may
    carry several, so tags can overlap. `name_key` is the normalized, case-folded name that
    makes names unique per portfolio."""

    __tablename__ = "portfolio_tags"
    __table_args__ = (UniqueConstraint("portfolio_id", "name_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("portfolios.id"), index=True)
    name: Mapped[str] = mapped_column(String(50))
    name_key: Mapped[str] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class SecurityTag(Base):
    """A tag on a security. Securities are shared across portfolios; the link belongs to the
    portfolio through its tag."""

    __tablename__ = "security_tags"

    portfolio_tag_id: Mapped[int] = mapped_column(ForeignKey("portfolio_tags.id"), primary_key=True)
    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id"), primary_key=True, index=True
    )


class Import(Base):
    __tablename__ = "imports"
    __table_args__ = (Index("ix_imports_status", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # Portfolio is known at upload; the account is assigned later in the import flow.
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("portfolios.id"), index=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), index=True)
    institution: Mapped[Institution | None] = mapped_column(str_enum(Institution, "institution"))
    report_kind: Mapped[ReportKind | None] = mapped_column(str_enum(ReportKind, "report_kind"))
    file_name: Mapped[str] = mapped_column(String(500))
    file_sha256: Mapped[str] = mapped_column(String(64), index=True)
    raw_path: Mapped[str] = mapped_column(String(1000))
    period_from: Mapped[date | None] = mapped_column(Date)
    period_to: Mapped[date | None] = mapped_column(Date)
    as_of: Mapped[date | None] = mapped_column(Date)
    imported_at: Mapped[datetime] = mapped_column(UTCDateTime)
    parser_version: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[ImportStatus] = mapped_column(
        str_enum(ImportStatus, "import_status"), default=ImportStatus.STAGED
    )
    summary_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # The upload queue (old#502). All nullable: a row from before it, or one the CLI or a fetch
    # staged, has none of them.
    # The uploader's user id, for the worker's `admin` and its error log: an id to look up, not a
    # reference (the user may be gone by the time the worker runs).
    uploaded_by: Mapped[int | None] = mapped_column(Integer)
    file_modified: Mapped[datetime | None] = mapped_column(UTCDateTime)  # the upload's own
    queued_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    processing_since: Mapped[datetime | None] = mapped_column(UTCDateTime)
    ready_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # staged or failed
    # The preview as last computed (`PreviewOut`), and when an input of it changed (NULL: it is
    # current): the worker computes it, a read never does.
    preview_json: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    preview_due: Mapped[datetime | None] = mapped_column(UTCDateTime)
    error_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True)
    )  # a failed file's `ErrorOut`
    # Approving together (old#502): the run that is to save this staged file, the token of the
    # preview the user approved, and its place in the run. All NULL unless a worker still has
    # to handle it (cleared as it does). An id to compare with, not a reference.
    commit_run_id: Mapped[int | None] = mapped_column(Integer, index=True)
    commit_seen: Mapped[str | None] = mapped_column(Text)
    commit_order: Mapped[int | None] = mapped_column(Integer)
    # The assistant's connection that sent this batch or file. Ending it clears this: the batch
    # stays (`uploaded_by` is the person it was sent for).
    connection_id: Mapped[int | None] = mapped_column(
        ForeignKey("connections.id", ondelete="SET NULL"), index=True
    )


class ImportRun(Base):
    """Several staged files approved at once, saved one by one by the import worker (old#502): the
    files, in the order they are saved, are the `imports` rows with this `commit_run_id`; this is
    the run's progress, which the Data page reads. One unfinished run per portfolio."""

    __tablename__ = "import_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("portfolios.id"), index=True)
    # Who approved: the worker saves with their rights. An id to look up, not a reference.
    user_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    count: Mapped[int] = mapped_column(Integer)  # the files approved
    saved: Mapped[int] = mapped_column(Integer, default=0)
    # The files that were not saved, `[{"id", "file_name", "code"}]`: each left as it was.
    not_saved: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)


class SecurityClaim(Base):
    """What a report says about a security that others hold too, and that differs from what is
    stored (old#335): an admin decides, and nothing shared changes until then. Kept after the
    answer, so a report that says the same isn't asked about again and the answer can be changed
    back. Which portfolio's report it was is only in its sources, never shown to the admin."""

    __tablename__ = "security_claims"
    __table_args__ = (UniqueConstraint("security_id", "field", "value"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # CASCADE: the previous release (after a rollback) merges securities without knowing this.
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="CASCADE"))
    field: Mapped[ClaimField] = mapped_column(str_enum(ClaimField, "claim_field"))
    value: Mapped[str] = mapped_column(String(64))
    status: Mapped[ClaimStatus] = mapped_column(str_enum(ClaimStatus, "claim_status"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    answered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # A currency's price unit in the report (shekels are read in agorot, dollars in dollars): the
    # two change together.
    price_unit: Mapped[PriceUnit | None] = mapped_column(str_enum(PriceUnit, "price_unit"))
    # What accepting replaced, to change it back: a kind (its source only when the user had
    # answered it); a currency, its source and its unit; the ISIN in a symbol's place.
    replaced_value: Mapped[str | None] = mapped_column(String(64))
    replaced_source: Mapped[CurrencySource | None] = mapped_column(
        str_enum(CurrencySource, "currency_source")
    )
    replaced_unit: Mapped[PriceUnit | None] = mapped_column(str_enum(PriceUnit, "replaced_unit"))
    # A kind accepted together with a currency the same report states (#61): that currency's
    # claim, whose undoing takes the kind back too. An id to compare with, not a reference.
    settled_by: Mapped[int | None] = mapped_column(Integer)
    # Accepting can't be undone: it merged two securities, or a report has since found the
    # security by what was accepted (taking it back would split that account's rows).
    final: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class SecurityPairAnswer(Base):
    """A "no" to "are these two entries one fund?" (old#495): never asked again for the pair. A pair
    is unordered and stored with the smaller id first. `portfolio_id` set: that portfolio's own
    answer, which silences its question only (while nobody else holds either security); NULL: an
    admin's answer for a pair others hold too, which silences it for everyone. A "yes" leaves no
    row: the duplicate is gone. The unique constraint doesn't dedupe rows with a NULL
    `portfolio_id` (SQL treats NULLs as distinct): the code serializes answers under a lock on
    both securities and never answers a pair twice."""

    __tablename__ = "security_pair_answers"
    __table_args__ = (
        UniqueConstraint("security_a_id", "security_b_id", "portfolio_id"),
        CheckConstraint("security_a_id < security_b_id", name="ordered_pair"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # CASCADE: the previous release (after a rollback) merges and deletes securities knowing
    # nothing of this table.
    security_a_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="CASCADE"))
    security_b_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="CASCADE"))
    portfolio_id: Mapped[int | None] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    answered_at: Mapped[datetime] = mapped_column(UTCDateTime)


class SecurityClaimSource(Base):
    """A committed import whose report says the claim. It counts while the import still has rows
    of that security."""

    __tablename__ = "security_claim_sources"

    claim_id: Mapped[int] = mapped_column(
        ForeignKey("security_claims.id", ondelete="CASCADE"), primary_key=True
    )
    import_id: Mapped[int] = mapped_column(
        ForeignKey("imports.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class SecuritySuggestion(Base):
    """A value that people who manage a portfolio suggest for a shared fact of a security it holds
    (#308; docs/plan/21, "Suggestions for shared security data"): an admin decides, and nothing
    changes until then. One row however many people send it. Who they are is only in
    `SecuritySuggestionSender`, never shown to the admin."""

    __tablename__ = "security_suggestions"
    __table_args__ = (UniqueConstraint("security_id", "field", "value"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # CASCADE: the previous release (after a rollback) merges securities without knowing this.
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="CASCADE"))
    field: Mapped[SuggestionField] = mapped_column(str_enum(SuggestionField, "suggestion_field"))
    value: Mapped[str] = mapped_column(String(200))  # as `shared_facts.Fact.text` writes it
    status: Mapped[SuggestionStatus] = mapped_column(
        str_enum(SuggestionStatus, "suggestion_status")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    answered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Accepted: what tik had ("was", for the admin) and what changing it back puts back ("undo").
    replaced: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    # Answered by the answer to what a report says (a `SecurityClaim` of the same value), whose
    # undoing takes this back too. An id to compare with, not a reference.
    settled_by: Mapped[int | None] = mapped_column(Integer)


class SecuritySuggestionLink(Base):
    """Where a suggested value is stated. tik never opens it."""

    __tablename__ = "security_suggestion_links"
    __table_args__ = (UniqueConstraint("suggestion_id", "url"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    suggestion_id: Mapped[int] = mapped_column(
        ForeignKey(
            "security_suggestions.id",
            ondelete="CASCADE",
            name="fk_security_suggestion_links_suggestion",
        )
    )
    url: Mapped[str] = mapped_column(String(500))
    first_sent_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # It was there when the value was declined: the value isn't asked about again with it.
    declined_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Everyone who gave it took their suggestion back (#510): the admin isn't shown it.
    withdrawn_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class SecuritySuggestionSender(Base):
    """Who sent a suggestion, from which portfolio, and what they are shown: only to them."""

    __tablename__ = "security_suggestion_senders"
    # (names of their own: the usual ones are longer than Postgres takes)
    __table_args__ = (
        UniqueConstraint(
            "suggestion_id", "user_id", "portfolio_id", name="uq_security_suggestion_senders_sender"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    suggestion_id: Mapped[int] = mapped_column(
        ForeignKey(
            "security_suggestions.id",
            ondelete="CASCADE",
            name="fk_security_suggestion_senders_suggestion",
        )
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    portfolio_id: Mapped[int] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    link_id: Mapped[int] = mapped_column(
        ForeignKey(
            "security_suggestion_links.id",
            ondelete="CASCADE",
            name="fk_security_suggestion_senders_link",
        ),
        index=True,
    )
    reason: Mapped[str] = mapped_column(String(500))  # the sender's own words, or none
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # A decline shows from here on, at a random time, so that an immediate one tells nobody that
    # someone else suggested it before.
    decline_shows_at: Mapped[datetime] = mapped_column(UTCDateTime)
    accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # They took it back while it waited (#510). A column and not a status of the suggestion, so the
    # previous release reads such a row: to it, it waits.
    withdrawn_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # The assistant's connection that sent it, which alone may take it back through the connector;
    # none for one sent, or sent again, in the app. Ending the connection clears it.
    connection_id: Mapped[int | None] = mapped_column(
        ForeignKey("connections.id", ondelete="SET NULL"), index=True
    )


class ImportSecurity(Base):
    """Which security a name in an import's file was matched to (#213): one row per import and
    distinct name, as the file gives it. Written when the import is saved, moved by a merge
    (`ingest/stored_matches.py`). No unique constraint: SQL takes two missing values for different,
    and an import is only written under its portfolio's lock."""

    __tablename__ = "import_securities"

    id: Mapped[int] = mapped_column(primary_key=True)
    # CASCADE: the previous release (after a rollback) merges securities without knowing this.
    import_id: Mapped[int] = mapped_column(ForeignKey("imports.id", ondelete="CASCADE"), index=True)
    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), index=True
    )
    # Text: the file is saved whatever it says here, also what its security doesn't take.
    key: Mapped[str] = mapped_column(Text)  # a TASE number, else a symbol or an ISIN
    isin: Mapped[str | None] = mapped_column(Text)
    symbol: Mapped[str | None] = mapped_column(Text)
    currency: Mapped[str | None] = mapped_column(Text)
    price_unit: Mapped[PriceUnit] = mapped_column(str_enum(PriceUnit, "price_unit"))
    kind: Mapped[SecurityKind | None] = mapped_column(str_enum(SecurityKind, "security_kind"))


class _TransactionColumns:
    """Columns shared by committed and staged transactions."""

    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    external_id: Mapped[str | None] = mapped_column(String(64))
    group_ref: Mapped[str | None] = mapped_column(String(64))
    file_row_index: Mapped[int | None] = mapped_column(Integer)

    trade_date: Mapped[date | None] = mapped_column(Date)
    value_date: Mapped[date] = mapped_column(Date)
    settle_date: Mapped[date | None] = mapped_column(Date)
    ts_utc: Mapped[datetime | None] = mapped_column(UTCDateTime)

    type: Mapped[TransactionType] = mapped_column(str_enum(TransactionType, "transaction_type"))
    raw_action: Mapped[str] = mapped_column(Text)
    raw_description: Mapped[str | None] = mapped_column(Text)

    quantity: Mapped[Decimal | None] = mapped_column(Money)
    price: Mapped[Decimal | None] = mapped_column(Money)
    price_unit: Mapped[PriceUnit | None] = mapped_column(str_enum(PriceUnit, "price_unit"))

    currency: Mapped[str] = mapped_column(String(8))
    amount_ccy: Mapped[Decimal] = mapped_column(Money)
    amount_ils: Mapped[Decimal | None] = mapped_column(Money)
    fx_rate: Mapped[Decimal | None] = mapped_column(Money)
    commission: Mapped[Decimal] = mapped_column(Money, default=ZERO)
    custody_fee: Mapped[Decimal] = mapped_column(Money, default=ZERO)
    tax_il: Mapped[Decimal] = mapped_column(Money, default=ZERO)
    tax_foreign: Mapped[Decimal] = mapped_column(Money, default=ZERO)

    # A property's row: what it is. None for every other account's.
    property_item: Mapped[PropertyItem | None] = mapped_column(
        str_enum(PropertyItem, "property_item")
    )
    # A property's rent or cost that went straight to or from the owner, not through the cash a
    # manager holds: it crosses the account's boundary by itself (`flows.is_external`).
    outside_cash: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    raw_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    notes: Mapped[str | None] = mapped_column(Text)


class Transaction(_TransactionColumns, Base):
    __tablename__ = "transactions"
    __table_args__ = (
        Index("ix_transactions_account_value_date", "account_id", "value_date"),
        Index("ix_transactions_account_fingerprint", "account_id", "fingerprint"),
        # Per account: two portfolios may hold the same Kraken or IBKR account (old#339). NULLs
        # never collide, so only those sources' rows are bound by it.
        UniqueConstraint("account_id", "external_id"),
    )

    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    import_id: Mapped[int] = mapped_column(ForeignKey("imports.id"), index=True)
    security_id: Mapped[int | None] = mapped_column(ForeignKey("securities.id"), index=True)
    # A confirmed transfer pair (reconcile/transfers.py). Set by the user, not by importers, so
    # re-imports keep it.
    transfer_ref: Mapped[str | None] = mapped_column(String(64))
    # What happened to the units of an unpaired transfer out, as the user answered (never set
    # by importers; a re-import that removes the row or changes its date, type, units or
    # security drops it, and the question returns).
    transfer_outcome: Mapped[TransferOutcome | None] = mapped_column(
        str_enum(TransferOutcome, "transfer_outcome")
    )
    # When it was answered: an account with a report imported since may hold the units after all.
    transfer_outcome_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # A cash withdrawal's "not a transfer": the deposit it was given for (`row_key`: its account
    # and fingerprint, stable across re-imports and rebuilds). None: every deposit (answers from
    # before this column).
    transfer_outcome_in_key: Mapped[str | None] = mapped_column(String(96))


class StagedTransaction(_TransactionColumns, Base):
    """Parsed rows awaiting approval. The account may not be assigned yet."""

    __tablename__ = "staged_transactions"

    import_id: Mapped[int] = mapped_column(ForeignKey("imports.id"), index=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"))
    security_id: Mapped[int | None] = mapped_column(ForeignKey("securities.id"))
    # Securities are created on commit, so staged rows keep the report's key (TASE number/symbol).
    security_key: Mapped[str | None] = mapped_column(String(64))


class HoldingsSnapshot(Base):
    __tablename__ = "holdings_snapshots"
    __table_args__ = (UniqueConstraint("account_id", "as_of", "security_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    import_id: Mapped[int] = mapped_column(ForeignKey("imports.id"), index=True)
    as_of: Mapped[date] = mapped_column(Date)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"))
    quantity: Mapped[Decimal] = mapped_column(Money)
    price: Mapped[Decimal | None] = mapped_column(Money)
    price_unit: Mapped[PriceUnit | None] = mapped_column(str_enum(PriceUnit, "price_unit"))
    value_ils: Mapped[Decimal | None] = mapped_column(Money)
    value_ccy: Mapped[Decimal | None] = mapped_column(Money)
    cost_basis_ils: Mapped[Decimal | None] = mapped_column(Money)


class CashSnapshot(Base):
    __tablename__ = "cash_snapshots"
    __table_args__ = (UniqueConstraint("account_id", "as_of", "currency", "source"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    import_id: Mapped[int | None] = mapped_column(ForeignKey("imports.id"), index=True)
    as_of: Mapped[date] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(8))
    amount: Mapped[Decimal] = mapped_column(Money)
    source: Mapped[CashSource] = mapped_column(str_enum(CashSource, "cash_source"))


class QuietPeriod(Base):
    """Days the user confirmed had no transactions in an account (e.g. between the last export
    and the holdings report, when the broker won't export an empty period). They count as
    covered by transactions."""

    __tablename__ = "quiet_periods"
    __table_args__ = (UniqueConstraint("account_id", "start", "end"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    start: Mapped[date] = mapped_column(Date)
    end: Mapped[date] = mapped_column(Date)
    confirmed_at: Mapped[datetime] = mapped_column(UTCDateTime)


class StatementChange(Base):
    """The user's answer about a security whose units changed a lot between two statements from
    before the account's transactions while its price moved the other way: a split or bonus (no
    money moved) or a trade. `start` and `end` are the two statements' days: with other
    statements around the change it is another question (analytics/early.py)."""

    __tablename__ = "statement_changes"
    __table_args__ = (UniqueConstraint("account_id", "security_id", "start", "end"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="CASCADE"))
    start: Mapped[date] = mapped_column(Date)
    end: Mapped[date] = mapped_column(Date)
    split: Mapped[bool]
    answered_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Price(Base):
    __tablename__ = "prices"

    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    source: Mapped[PriceSource] = mapped_column(
        str_enum(PriceSource, "price_source"), primary_key=True
    )
    close: Mapped[Decimal] = mapped_column(Money)
    currency: Mapped[str] = mapped_column(String(8))
    unit: Mapped[PriceUnit] = mapped_column(str_enum(PriceUnit, "price_unit"))


class PriceFile(Base):
    """A price file (from Maya or TASE's site) a portfolio committed (the raw file is
    `<sha256>.csv`), so a rebuild re-imports only accepted files, not previews. `portfolio_id` is
    NULL when unknown (found by the backfill from stored prices). Unique per (sha256, portfolio);
    NULL rows are kept unique in code (`record_price_file`), since NULLs don't collide in a UNIQUE
    constraint."""

    __tablename__ = "price_files"
    __table_args__ = (UniqueConstraint("sha256", "portfolio_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    portfolio_id: Mapped[int | None] = mapped_column(ForeignKey("portfolios.id"), index=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"))
    committed_at: Mapped[datetime] = mapped_column(UTCDateTime)


class FundExposure(Base):
    """A Funder mutual fund's actual exposure on a refresh day, percent points of its net assets
    (as given: derivatives can take it above 100 or below 0). One row per day, the first refresh
    of the day wins; a figure the page lacked is NULL."""

    __tablename__ = "fund_exposure"

    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    equity_exposure_pct: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    fx_exposure_pct: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    bond_exposure_pct: Mapped[Decimal | None] = mapped_column(Money, nullable=True)


class FundYahooMix(Base):
    """A foreign ETF's asset mix from Yahoo on a refresh day, percent points of its net assets
    (Yahoo's fractions times 100, exact). Apart from `fund_exposure` (which is Funder's and has no
    source column), so the previous release never reads a Yahoo figure as Funder's. A NULL is a
    key Yahoo did not give: unknown, never 0. `stock_pct` is Yahoo's stockPosition (preferred and
    convertible are not stocks), `bond_pct` its bondPosition, `cash_pct` its cashPosition."""

    __tablename__ = "fund_yahoo_mix"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), primary_key=True
    )  # cascades: the previous release deletes and merges securities knowing nothing of this table
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    stock_pct: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    bond_pct: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    cash_pct: Mapped[Decimal | None] = mapped_column(Money, nullable=True)


class FundFee(Base):
    """A fund's fees as a file reported them, run-length: one row per stretch of days with the same
    fee triple, in percent points (0.25 is 0.25%). `date_to` is the last day a file covered, so
    nothing is read past it. A NULL fee is unknown, never 0. Rows of one security and source never
    overlap with different fees (`marketdata.fund_fees`)."""

    __tablename__ = "fund_fees"

    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), primary_key=True)
    date_from: Mapped[date] = mapped_column(Date, primary_key=True)
    source: Mapped[FeeSource] = mapped_column(str_enum(FeeSource, "fee_source"), primary_key=True)
    date_to: Mapped[date] = mapped_column(Date)
    mgmt_fee_pct: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    trustee_fee_pct: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    load_pct: Mapped[Decimal | None] = mapped_column(Money, nullable=True)


class PensionTrack(Base):
    """A pension or gemel track from the Capital Market Authority's public datasets (shared by
    every portfolio, like prices). `track_id` is the income-tax approval number (the CSVs'
    FUND_ID, the XML's ID_MASLUL_RISHUY). Texts are as the files give them. The name and the
    other descriptive fields come from the latest month's row (`meta_month`); `fund_id` and
    `fund_name` (the fund the track belongs to) come from the asset-mix XML (`fund_month`).
    A pension account's `pension_track_id` links it to one of them
    (`reconcile/track_link.py`)."""

    __tablename__ = "pension_tracks"

    track_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    dataset: Mapped[TrackDataset] = mapped_column(str_enum(TrackDataset, "track_dataset"))
    name: Mapped[str | None] = mapped_column(Text)
    classification: Mapped[str | None] = mapped_column(Text)
    managing_corporation: Mapped[str | None] = mapped_column(Text)
    target_population: Mapped[str | None] = mapped_column(Text)  # gemel only
    specialization: Mapped[str | None] = mapped_column(Text)  # gemel only
    sub_specialization: Mapped[str | None] = mapped_column(Text)  # gemel only
    meta_month: Mapped[date | None] = mapped_column(Date)  # the month the fields above are from
    fund_id: Mapped[int | None] = mapped_column(Integer)
    fund_name: Mapped[str | None] = mapped_column(Text)
    fund_month: Mapped[date | None] = mapped_column(Date)

    @property
    def label(self) -> str | None:
        """The name to show: the file's, with its garbled `&` put right."""
        return track_label(self.name) if self.name else None


class PensionTrackMonth(Base):
    """One track in one month (`month` is the first day), as the regulator published it. Returns
    and fees are percent points (1.23 is 1.23%), assets and exposures millions of shekels
    (exposures are amounts, not shares). NULL is unknown, never 0."""

    __tablename__ = "pension_track_months"

    track_id: Mapped[int] = mapped_column(ForeignKey("pension_tracks.track_id"), primary_key=True)
    month: Mapped[date] = mapped_column(Date, primary_key=True)
    monthly_return_pct: Mapped[Decimal | None] = mapped_column(Money)
    total_assets_m: Mapped[Decimal | None] = mapped_column(Money)
    mgmt_fee_pct: Mapped[Decimal | None] = mapped_column(Money)
    deposit_fee_pct: Mapped[Decimal | None] = mapped_column(Money)
    stock_exposure_m: Mapped[Decimal | None] = mapped_column(Money)
    foreign_exposure_m: Mapped[Decimal | None] = mapped_column(Money)
    fx_exposure_m: Mapped[Decimal | None] = mapped_column(Money)


class PensionTrackMonthHistory(Base):
    """A track month a file's commit replaced: the values it held (`old_*`) and the ones the file
    wrote (`new_*`), the file's sha256, who (NULL: the local operator without a user row) and when
    (UTC). `tik shared-history restore` swaps a month back only while it still holds what this file
    wrote. One row per month and commit; shared, like the months."""

    __tablename__ = "pension_track_month_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    track_id: Mapped[int] = mapped_column(ForeignKey("pension_tracks.track_id"), index=True)
    month: Mapped[date] = mapped_column(Date)
    old_monthly_return_pct: Mapped[Decimal | None] = mapped_column(Money)
    old_total_assets_m: Mapped[Decimal | None] = mapped_column(Money)
    old_mgmt_fee_pct: Mapped[Decimal | None] = mapped_column(Money)
    old_deposit_fee_pct: Mapped[Decimal | None] = mapped_column(Money)
    old_stock_exposure_m: Mapped[Decimal | None] = mapped_column(Money)
    old_foreign_exposure_m: Mapped[Decimal | None] = mapped_column(Money)
    old_fx_exposure_m: Mapped[Decimal | None] = mapped_column(Money)
    new_monthly_return_pct: Mapped[Decimal | None] = mapped_column(Money)
    new_total_assets_m: Mapped[Decimal | None] = mapped_column(Money)
    new_mgmt_fee_pct: Mapped[Decimal | None] = mapped_column(Money)
    new_deposit_fee_pct: Mapped[Decimal | None] = mapped_column(Money)
    new_stock_exposure_m: Mapped[Decimal | None] = mapped_column(Money)
    new_foreign_exposure_m: Mapped[Decimal | None] = mapped_column(Money)
    new_fx_exposure_m: Mapped[Decimal | None] = mapped_column(Money)
    file_sha256: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    at: Mapped[datetime] = mapped_column(UTCDateTime)


class PensionTrackMix(Base):
    """One line of a pension track's asset mix for a month (Pensia-net's XML): an asset class
    (`code`, in the group `group_code`: 2 is the 10 main classes, which add up to 100%) with its
    amount in thousands of shekels and its share in percent points."""

    __tablename__ = "pension_track_mix"

    track_id: Mapped[int] = mapped_column(ForeignKey("pension_tracks.track_id"), primary_key=True)
    month: Mapped[date] = mapped_column(Date, primary_key=True)
    group_code: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(Text)
    group_name: Mapped[str | None] = mapped_column(Text)
    amount_k: Mapped[Decimal | None] = mapped_column(Money)
    pct: Mapped[Decimal | None] = mapped_column(Money)


class PensionTrackMixHistory(Base):
    """A track month's asset mix a file's commit replaced: its lines as they were (`side` "old")
    and as the file wrote them ("new"), one row per line, with the file's sha256, who and when
    (the commit's `at` is the same on every row of it). Restored as a whole set, never merged."""

    __tablename__ = "pension_track_mix_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    track_id: Mapped[int] = mapped_column(ForeignKey("pension_tracks.track_id"), index=True)
    month: Mapped[date] = mapped_column(Date)
    side: Mapped[str] = mapped_column(String(3))
    group_code: Mapped[int] = mapped_column(Integer)
    code: Mapped[int] = mapped_column(Integer)
    name: Mapped[str | None] = mapped_column(Text)
    group_name: Mapped[str | None] = mapped_column(Text)
    amount_k: Mapped[Decimal | None] = mapped_column(Money)
    pct: Mapped[Decimal | None] = mapped_column(Money)
    file_sha256: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    at: Mapped[datetime] = mapped_column(UTCDateTime)


class SharedHistoryLog(Base):
    """An audit row for a restore (or the undo of one) of a file's replaced shared data: never a
    source of values."""

    __tablename__ = "shared_history_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    action: Mapped[str] = mapped_column(String(16))  # "restore" or "undo"
    file_sha256: Mapped[str] = mapped_column(String(64), index=True)
    months: Mapped[int] = mapped_column(Integer)  # track months and asset-mix months changed
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    at: Mapped[datetime] = mapped_column(UTCDateTime)


class SecuritySplit(Base):
    """A stock split: `ratio` new units per old one (100 for 1:100, 0.1 for a reverse split),
    from `date`, the first day trading at the new terms. Yahoo's closes before it are divided by
    the ratio; `marketdata.splits` undoes that at lookup."""

    __tablename__ = "security_splits"

    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id"), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    ratio: Mapped[Decimal] = mapped_column(Money)
    source: Mapped[SplitSource] = mapped_column(str_enum(SplitSource, "split_source"))


class FxRate(Base):
    __tablename__ = "fx_rates"

    currency: Mapped[str] = mapped_column(String(8), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    source: Mapped[FxSource] = mapped_column(str_enum(FxSource, "fx_source"), primary_key=True)
    rate_to_ils: Mapped[Decimal] = mapped_column(Money)


class Cpi(Base):
    __tablename__ = "cpi"

    period: Mapped[str] = mapped_column(String(7), primary_key=True)  # YYYY-MM
    value: Mapped[Decimal] = mapped_column(Money)
    base_period: Mapped[str] = mapped_column(String(7))
    published_on: Mapped[date | None] = mapped_column(Date)


class RiskFreeRate(Base):
    """What money in a currency earned without risk in a month (`tik.marketdata.risk_free`)."""

    __tablename__ = "risk_free_rates"

    currency: Mapped[str] = mapped_column(String(8), primary_key=True)
    month: Mapped[str] = mapped_column(String(7), primary_key=True)  # YYYY-MM
    rate: Mapped[Decimal] = mapped_column(Money)  # percent a year, on the month's first day


class HouseIndexPoint(Base):
    """One figure of a house-price index (`tik.marketdata.house_index`): a series is stored whole,
    and only when a property uses it."""

    __tablename__ = "house_index"

    series: Mapped[str] = mapped_column(String(32), primary_key=True)  # "cbs:60400", "fhfa:12420"
    # The last day of the month or quarter the figure is published under.
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    value: Mapped[Decimal] = mapped_column(Money)


class ActionMapping(Base):
    """How a report's raw action becomes a transaction type. Seed rows (`is_seed`, no portfolio)
    ship with tik and apply to every portfolio; a user's choice made while confirming an import
    is a row of that portfolio only, and outranks the seed row with the same key there."""

    __tablename__ = "action_mappings"
    __table_args__ = (
        CheckConstraint(
            "(is_seed AND portfolio_id IS NULL) OR (NOT is_seed AND portfolio_id IS NOT NULL)",
            name="seed_scope",
        ),
        # One row per key: among the seeds, and among each portfolio's own rows. Partial indexes,
        # since a NULL `portfolio_id` never equals another in a plain unique constraint.
        Index(
            "uq_action_mappings_seed_key",
            "institution",
            "raw_action",
            "description_regex",
            "condition",
            unique=True,
            sqlite_where=text("portfolio_id IS NULL"),
            postgresql_where=text("portfolio_id IS NULL"),
        ),
        Index(
            "uq_action_mappings_portfolio_key",
            "portfolio_id",
            "institution",
            "raw_action",
            "description_regex",
            "condition",
            unique=True,
            sqlite_where=text("portfolio_id IS NOT NULL"),
            postgresql_where=text("portfolio_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    portfolio_id: Mapped[int | None] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    institution: Mapped[Institution] = mapped_column(str_enum(Institution, "institution"))
    raw_action: Mapped[str] = mapped_column(Text)  # normalized with normalize_text
    description_regex: Mapped[str] = mapped_column(Text, default="")  # "" = any
    condition: Mapped[MappingCondition] = mapped_column(
        str_enum(MappingCondition, "mapping_condition"), default=MappingCondition.ANY
    )
    normalized_type: Mapped[TransactionType] = mapped_column(
        str_enum(TransactionType, "transaction_type")
    )
    priority: Mapped[int] = mapped_column(Integer, default=0)
    is_seed: Mapped[bool] = mapped_column(Boolean, default=False)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[JobKind] = mapped_column(str_enum(JobKind, "job_kind"))
    status: Mapped[JobStatus] = mapped_column(
        str_enum(JobStatus, "job_status"), default=JobStatus.PENDING
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # When the server's app that runs this job last said so (`tik.api.heartbeat`). NULL: a job no
    # app process runs itself (a scheduled command's, a Cloud Run Job's, any local one).
    heartbeat_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)


class DataVersion(Base):
    """One row (id 1): on Postgres, a counter that triggers bump once per committed transaction
    that wrote any table the figures read (`tik.db.migration_util`), so the UI's data-version poll,
    the Transactions totals cache and the analytics cache (`AnalyticsCache`) see every write from
    any process. Unused on SQLite, whose file change counter does this job."""

    __tablename__ = "data_version"
    __table_args__ = (CheckConstraint("id = 1", name="single_row"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False, default=1)
    value: Mapped[int] = mapped_column(BigInteger, default=0)


class AnalyticsCache(Base):
    """The latest stored response of a cached analytics endpoint, one row per (portfolio, endpoint,
    normalised query parameters) (old#528; `tik.api.figures_cache`). Served only while the data
    version, today's date and the code version still equal the ones it was computed under."""

    __tablename__ = "analytics_cache"
    __table_args__ = (UniqueConstraint("portfolio_id", "endpoint", "params"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # CASCADE: a stored figure never outlives its portfolio.
    portfolio_id: Mapped[int] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    endpoint: Mapped[str] = mapped_column(String(40))
    params: Mapped[str] = mapped_column(Text)  # normalised JSON
    data_version: Mapped[str] = mapped_column(String(64))
    today: Mapped[str] = mapped_column(String(32))  # "server day|Israel day"
    code_version: Mapped[str] = mapped_column(String(64))
    body: Mapped[str] = mapped_column(Text)  # the response, as JSON
    computed_at: Mapped[datetime] = mapped_column(UTCDateTime)


class MarketdataFetch(Base):
    __tablename__ = "marketdata_fetches"
    __table_args__ = (Index("ix_marketdata_fetches_source_key", "source", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    key: Mapped[str] = mapped_column(String(64))
    range_from: Mapped[date | None] = mapped_column(Date)
    range_to: Mapped[date | None] = mapped_column(Date)
    rows_received: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[FetchStatus] = mapped_column(str_enum(FetchStatus, "fetch_status"))
    error: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime)


_STATUS_FIELDS = (
    "((status = 'open' AND pr IS NULL AND reason IS NULL AND closed_at IS NULL)"
    " OR (status = 'done' AND pr IS NOT NULL AND closed_at IS NOT NULL)"
    " OR (status = 'wont_fix' AND reason IS NOT NULL AND closed_at IS NOT NULL))"
    " AND (pr IS NULL OR pr > 0) AND (reason IS NULL OR reason <> '')"
)


class Feedback(Base):
    """A user's note about a part of the screen (docs/plan/19-feedback-and-error-log.md). The
    note is the user's own words; the element's text is masked; params are allow-listed."""

    __tablename__ = "feedback"
    __table_args__ = (CheckConstraint(_STATUS_FIELDS, name="status_fields"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    portfolio_id: Mapped[int | None] = mapped_column(ForeignKey("portfolios.id"), index=True)
    note: Mapped[str] = mapped_column(Text)
    element: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    route: Mapped[str | None] = mapped_column(String(200))
    params: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    language: Mapped[Locale | None] = mapped_column(str_enum(Locale, "locale"))
    theme: Mapped[str | None] = mapped_column(String(8))
    viewport_w: Mapped[int | None] = mapped_column(Integer)
    viewport_h: Mapped[int | None] = mapped_column(Integer)
    pointer: Mapped[str | None] = mapped_column(String(8))
    app_version: Mapped[str | None] = mapped_column(String(64))  # from the browser
    server_version: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[FeedbackStatus] = mapped_column(
        str_enum(FeedbackStatus, "feedback_status"), default=FeedbackStatus.OPEN
    )
    pr: Mapped[int | None] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(Text)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    link_group: Mapped[str | None] = mapped_column(String(64), index=True)


class ErrorLog(Base):
    """An error worth fixing, deduplicated by fingerprint with a count. Holds only masked
    context and scrubbed frames, never a message or a value."""

    __tablename__ = "error_log"
    __table_args__ = (
        CheckConstraint(_STATUS_FIELDS, name="status_fields"),
        CheckConstraint("count >= 1", name="count_positive"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime)
    count: Mapped[int] = mapped_column(Integer, default=1)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[ErrorKind] = mapped_column(str_enum(ErrorKind, "error_kind"))
    code: Mapped[str | None] = mapped_column(String(100))
    stage: Mapped[str | None] = mapped_column(String(100))
    location: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    context: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    trace: Mapped[list[Any] | None] = mapped_column(JSON)
    route: Mapped[str | None] = mapped_column(String(200))
    app_version: Mapped[str | None] = mapped_column(String(64))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    portfolio_id: Mapped[int | None] = mapped_column(ForeignKey("portfolios.id"), index=True)
    file_sha256: Mapped[str | None] = mapped_column(String(64))  # the raw store's key
    status: Mapped[FeedbackStatus] = mapped_column(
        str_enum(FeedbackStatus, "feedback_status"), default=FeedbackStatus.OPEN
    )
    pr: Mapped[int | None] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(Text)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    link_group: Mapped[str | None] = mapped_column(String(64), index=True)
