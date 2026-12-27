"""Request and response bodies. Money goes out as strings (exact decimals, never floats) and comes
in as strings too; the frontend formats them and does no arithmetic."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    field_validator,
    model_validator,
)

from tik.analytics.classification import ManagerKind, Source
from tik.analytics.comparable_sales import ENOUGH, Comparison, SaleCheck
from tik.analytics.fund_metadata import Basis, Figure
from tik.analytics.property_value import ValueBasis
from tik.api.errors import ErrorOut
from tik.db.enums import (
    NOT_OFFERED,
    AccountKind,
    AccountSetting,
    AssetClass,
    CashModel,
    ClaimField,
    ClaimStatus,
    CostKind,
    CurrencySource,
    ErrorKind,
    FeedbackStatus,
    ImportStatus,
    Institution,
    JobKind,
    JobStatus,
    Locale,
    NotificationKind,
    PaidBy,
    PortfolioGroup,
    PriceSource,
    PriceUnit,
    PropertyItem,
    PropertyValueKind,
    Region,
    ReportCadence,
    ReportKind,
    Role,
    SecurityKind,
    SplitSource,
    Style,
    SuggestionField,
    SuggestionStatus,
    TransactionType,
)
from tik.errorlog import CRASH_PATH_MAX, CRASH_ROUTES
from tik.feedback import LONG_DIGITS
from tik.people import AllowedBy
from tik.text import strip_nul

MAX_ID = 2**31 - 1  # the largest id the database stores (a Postgres INTEGER; SQLite takes more)
# An id the API takes (header, path, query, body): out of range is a 422 `invalid_request`
# everywhere, never a database error.
Id = Annotated[int, Field(ge=1, le=MAX_ID)]


def _scrub_nul(value: object) -> object:
    if isinstance(value, str):
        return strip_nul(value)
    if isinstance(value, dict):
        return {_scrub_nul(k): _scrub_nul(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_nul(v) for v in value]
    return value


class In(BaseModel):
    """A request body: every text in it loses NUL characters (Postgres text refuses them)."""

    @model_validator(mode="before")
    @classmethod
    def _no_nul(cls, data: object) -> object:
        return _scrub_nul(data)


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


# Out: an exact decimal written as a plain string ("1234.5", never "1.2345E+3").
Money = Annotated[Decimal, PlainSerializer(_decimal_text, return_type=str)]
# In: a decimal number written as a string; JSON numbers are refused (they may be floats).
MoneyText = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^-?\d+(\.\d+)?$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


def _offered[E: StrEnum](value: E) -> E:
    if value in NOT_OFFERED:
        raise ValueError(f"{value} is for a property, which is added with its details")
    return value


# In: what an ordinary account may be. A property is added with its details (`PropertyIn`).
OfferedInstitution = Annotated[Institution, AfterValidator(_offered)]
OfferedKind = Annotated[AccountKind, AfterValidator(_offered)]


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class PortfolioOut(Out):
    """A portfolio the user can open."""

    id: int
    name: str
    locale: Locale
    role: Role = Field(description="the user's role: manage (change) or view (read only)")
    is_demo: bool = Field(
        description="the demo: invented data that every user may view and nobody may change"
    )


class SignInProviderOut(BaseModel):
    """Public: what the sign-in page calls the service people sign in with."""

    name: str | None = Field(description='such as "Google"; null when the operator named none')


class HostingNoteOut(BaseModel):
    """Where the data is kept, in the operator's own words (plain text, public)."""

    en: str | None
    he: str | None


class UserOut(Out):
    """Who is signed in. Their language follows them to any browser."""

    id: int
    email: str
    name: str
    locale: Locale
    is_local: bool = Field(description="the built-in user of a local install")
    is_admin: bool = Field(description="may start a refresh or a rebuild (the operator's setting)")
    direct_upload_max_bytes: int | None = Field(
        None,
        description="hosted: the most one file may be in an upload request; a bigger one goes "
        "through a signed URL (null: no such cap)",
    )
    connector_address: str | None = Field(
        None,
        description="what a person gives their AI assistant to connect it (null: this tik takes no "
        "assistants)",
    )


class KeyStatusOut(Out):
    """Whether the user has saved keys for a fetch source. Never the keys themselves."""

    kind: Literal["kraken", "ibkr"]
    set: bool
    updated_at: datetime | None = Field(description="when they were last saved")
    readable: bool = Field(
        description="false when saved keys can't be decrypted: the user has to enter them again"
    )


class KeysIn(In):
    """The fields of one source: Kraken's `api_key` and `private_key`, or Interactive Brokers'
    `flex_token` and `query_id`. Checked for shape; never shown back."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    api_key: str | None = Field(None, repr=False)
    private_key: str | None = Field(None, repr=False)
    flex_token: str | None = Field(None, repr=False)
    query_id: str | None = Field(None, repr=False)


class UserPatch(In):
    name: Name | None = None
    locale: Locale | None = None


Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        to_lower=True,
        max_length=320,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    ),
]


class MemberOut(Out):
    """Someone who may open a portfolio."""

    user_id: int
    email: str
    name: str
    role: Role
    signed_in: bool = Field(description="has signed in at least once")
    is_me: bool
    assistant_details_since: datetime | None = Field(
        None,
        description="for a manager to see: since when a connected AI assistant of theirs may read "
        "the portfolio's full details (null: none may, or a viewer asks)",
    )


class MemberIn(In):
    email: Email
    role: Role


class MemberPatch(In):
    role: Role


class InvitationOut(Out):
    """A pending invitation, as the portfolio's members see it: the email and role only, never
    whether the address is known to tik."""

    id: int
    email: str
    role: Role


class MyInvitationOut(Out):
    """An invitation addressed to the signed-in user, to accept or decline."""

    id: int
    portfolio_name: str
    role: Role
    invited_by_name: str | None = Field(description="who sent it; null when no longer known")
    invited_by_email: str | None


class PersonIn(In):
    email: Email


class NotificationsOut(Out):
    public_key: str | None = Field(
        description="what a browser subscribes with; null when this tik sends no notifications"
    )
    kinds: list[NotificationKind] = Field(description="what the signed-in user may turn on")


class DeviceAddressIn(In):
    address: str = Field(min_length=1, max_length=1000, description="from the browser's push API")


class DeviceIn(DeviceAddressIn):
    p256dh: str = Field(min_length=1, max_length=100)
    auth: str = Field(min_length=1, max_length=32)
    # The default is what a page opened before there were kinds means.
    kinds: list[NotificationKind] = Field(
        default=[NotificationKind.APPROVALS],
        min_length=1,
        max_length=len(NotificationKind),
        description="what to tell this device; every other kind is off",
    )


class DeviceKindIn(DeviceAddressIn):
    kind: NotificationKind
    on: bool


class DeviceStatusOut(Out):
    on: bool = Field(description="whether the signed-in user's notifications go to this device")
    kinds: list[NotificationKind] = Field(description="which of them")


class PersonOut(Out):
    """Someone who may sign in to this tik, as an admin sees them."""

    id: int | None = Field(description="to remove them; null when the operator's settings do")
    email: str
    name: str | None = Field(description="the name of their account, once they have signed in")
    allowed_by: AllowedBy = Field(
        description="an admin or another email in the operator's settings, or added in the app"
    )
    signed_in: bool = Field(description="has signed in at least once")


class AskedByOut(Out):
    name: str
    email: str


class AccessRequestOut(Out):
    """An invited email that may not sign in until an admin approves; nothing of the portfolio."""

    email: str
    asked_by: list[AskedByOut]


class PeopleOut(Out):
    people: list[PersonOut]
    requests: list[AccessRequestOut]


class PortfolioIn(In):
    name: Name
    locale: Locale = Locale.HE


class FetchSourceOut(BaseModel):
    source: Literal["kraken", "ibkr"]
    connectable: bool = Field(
        description=(
            "a first fetch may start: locally the server has the keys and no portfolio has fetched "
            "with them yet; hosted, the user saved their own keys and manages the portfolio"
        )
    )
    account_id: int | None = Field(
        description="this portfolio's account that a fetched report was imported into, if any"
    )


class AccountOut(Out):
    id: int
    institution: Institution
    external_account_no: str | None
    display_name: str
    account_kind: AccountKind
    is_ira: bool = Field(
        description="run as an IRA (the holder picks the securities): a gemel, gemel lehashkaa "
        "or hishtalmut account that holds or held a security; false for any other kind"
    )
    cash_model: CashModel
    base_currency: str
    group: PortfolioGroup
    group_is_default: bool
    cadence: ReportCadence = Field(
        description="the report expected: monthly, quarterly, yearly, on fetch"
    )
    cadence_is_default: bool = Field(description="detected from the source, not set")
    fetchable: bool = Field(description="a report tik fetched is already imported here")
    has_transactions: bool = Field(
        description="whether Transactions has a row of it: a property may have none"
    )
    auto_save_fetches: bool | None = Field(
        description="whether a fetched report that only adds rows is saved without a click; "
        "null for an account whose source has no API"
    )


class AccountIn(In):
    institution: OfferedInstitution
    display_name: Name
    account_kind: OfferedKind | None = Field(
        None, description="needed for Spark; other institutions have one kind"
    )
    external_account_no: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] | None
    ) = None


class AccountPatch(In):
    display_name: Name | None = None
    portfolio_group: PortfolioGroup | None = Field(
        None, description="null returns the account to its kind's default group"
    )
    report_cadence: ReportCadence | None = Field(
        None, description="the report expected; null follows the account's source"
    )
    auto_save_fetches: bool | None = Field(
        None,
        description="save fetched reports that only add rows without a click; null returns it to "
        "the default (on). Only for an account whose source has an API (422 `not_fetched`)",
    )


class AssistantChangeOut(Out):
    """A setting of an account that a member's assistant changed at once."""

    id: int
    account_id: int
    account_name: str = Field(description="its name now")
    setting: AccountSetting
    old_value: str | None = Field(
        description="a name, or an expected report (a `ReportCadence`); null: as detected from the "
        "source"
    )
    new_value: str | None
    changed_at: datetime
    undone_at: datetime | None
    can_undo: bool = Field(description="false once undone, or when the setting changed since")
    mine: bool = Field(description="the signed-in person's own assistant made it")
    sender: str | None = Field(description="whose assistant made it, while they are a member")
    assistant: str | None = Field(description="its name, for the person who connected it only")


class AbroadPricesOut(Out):
    """Prices taken from the same fund's listing abroad (checked to track the Tel Aviv one)."""

    first: date
    last: date
    place: str | None = Field(description="where it is listed, as a code (london); null: unknown")


class CheckedFactOut(Out):
    field: ClaimField
    value: str = Field(description="what the report says")


class DisplayNamesOut(Out):
    """The name to show for a security in each of the UI's languages: its official name in TASE's
    lists where they have one in that language, else the report's (`tik/marketdata/names.py`)."""

    he: str
    en: str


class SecurityOut(Out):
    id: int
    name: str = Field(description="as the broker's report names it")
    display_names: DisplayNamesOut
    tase_number: str | None
    isin: str | None
    symbol: str | None
    kind: SecurityKind
    currency: str | None
    currency_source: CurrencySource | None = Field(
        description='"report" (a report states it), "manual" (the user picked it) or null '
        "(unknown, or assumed from a row that doesn't state it); a report confirms or "
        "replaces the last two"
    )
    price_unit: PriceUnit
    ticker: str | None = Field(description="the ticker prices are fetched with")
    ticker_origin: str | None = Field(
        description='"set" (by the user), "catalog", "default", "reports" or "found" (found by '
        "the refresh job and checked against a holdings report)"
    )
    no_ticker: bool = Field(
        False,
        description="the user said it has no Yahoo ticker, which settles Data's ticker question; "
        "cleared when a ticker is set",
    )
    unit_changed: bool = Field(
        False,
        description="its ticker now gives prices in another unit than the stored ones, so new ones "
        "are refused until the ticker is reset: send the same ticker (null when `ticker_origin` "
        'isn\'t "set"), which drops the fetched prices',
    )
    last_price_date: date | None = Field(
        description="the latest day with a stored price (reports' and trades' prices aside)"
    )
    last_price_sources: list[PriceSource] = Field(
        description="the sources of the stored prices on that day (fetched, manual and the like)"
    )
    last_price: Money | None = Field(
        description="the price that counts on that day (a manual one wins), in its unit"
    )
    last_price_unit: PriceUnit | None = Field(description="agorot, major or crypto")
    last_price_currency: str | None = Field(
        description="that price's currency (another listing's may differ from the security's)"
    )
    abroad_prices: AbroadPricesOut | None = Field(
        description="the days whose prices come from the same fund's listing abroad: a verified "
        "source, so no caveat elsewhere; null when none do"
    )
    checked: list[CheckedFactOut] = Field(
        description="what this portfolio's own reports say otherwise, waiting for an admin; what "
        "tik uses meanwhile is in the fields above"
    )
    overruled_currencies: list[str] = Field(
        description="the currencies this portfolio's own reports state where an admin decided on "
        "the one in `currency`; empty once they agree"
    )


class SecurityPatch(In):
    """Set the ticker, the currency, the "no Yahoo ticker" answer, or several; only the fields
    sent are changed."""

    ticker: str | None = Field(
        None, description='a Yahoo or Google Finance ticker, or "FUNDER"; null or "" clears it'
    )
    currency: str | None = Field(
        None,
        description="the currency (ISO code) of a security whose currency is unknown or was "
        "picked by hand; one a report states can't be changed",
    )
    no_ticker: bool | None = Field(
        None,
        description="true: it has no Yahoo ticker (settles Data's ticker question); false undoes "
        "it. A ticker sent in the same request wins",
    )


class CurrencyQuestionOut(Out):
    """A security of unknown currency in some portfolio: what it is, never whose."""

    security_id: int
    name: str
    display_names: DisplayNamesOut


class CurrencyAnswerIn(In):
    currency: str = Field(description="the currency (ISO code) the security is traded in")
    replaces: str | None = Field(
        None, description="the pick being corrected; null answers a question still open"
    )


class MergeOut(Out):
    """The security that already has the ISIN: accepting makes the two one, for good."""

    security_id: int
    name: str
    display_names: DisplayNamesOut
    tase_number: str | None
    symbol: str | None
    transactions: int = Field(description="rows that move, in every portfolio")
    holdings: int
    prices: int
    kind: SecurityKind = Field(description="what it is stored as now")
    merges_as: SecurityKind | None = Field(
        description="the kind the one security will have, when that isn't `kind`"
    )


class SourceLinkOut(Out):
    url: str
    domain: str


class FactOut(Out):
    """A shared fact's value: a code (a ticker, a currency, `stocks`, a manager's name) or a decimal
    string, with the day of a price or a split."""

    value: str
    day: date | None = None
    unit: PriceUnit | None = Field(None, description="a price's")
    currency: str | None = Field(None, description="a price's")


class NearPriceOut(Out):
    date: date
    close: Money
    unit: PriceUnit
    currency: str


class SuggestionQuestionOut(Out):
    """A value someone suggests for a security that every portfolio shares, for an admin to decide:
    what it is and where it is stated, never who sent it, how many did, whose it is or why."""

    id: int
    seen: str = Field(description="names what is shown here: sent back with the answer")
    security_id: int
    name: str
    display_names: DisplayNamesOut
    tase_number: str | None
    isin: str | None
    symbol: str | None
    field: SuggestionField
    stored: FactOut | None = Field(
        description="what tik has now; a class of `mixed` is a fund's, by what it holds"
    )
    suggested: FactOut
    links: list[SourceLinkOut]
    far_from: NearPriceOut | None = Field(
        description="a price: the nearest stored one, when it is over 20x off (a wrong unit?)"
    )
    status: SuggestionStatus
    previous: FactOut | None = Field(description="accepted: what it replaced (null: nothing)")


class SuggestionAnswerIn(In):
    answer: Literal["accept", "decline"]
    seen: Annotated[str, Field(max_length=64, description="`seen` of the question as shown")]


class SuggestionIn(In):
    """A value for one shared fact, with a link to where it is stated."""

    field: SuggestionField
    value: str = Field(
        max_length=100,
        description="a ticker, a currency's code, a decimal string (a price, a split's new units "
        "per old one, percent points) or a choice: one of `choices`, or of `managers`",
    )
    day: date | None = Field(None, description="a price's, or the first day after a split")
    unit: PriceUnit | None = Field(None, description="a price's; the security's own when left out")
    link: str = Field(max_length=500, description="https, on a public website")
    reason: str = Field("", max_length=500, description="for the sender's own list only")
    replaces: Id | None = Field(
        None, description="the id in `mine` of one that waits, which this one is sent instead of"
    )


class SuggestionOut(Out):
    """What the signed-in person suggested, and where it stands for them."""

    id: int
    field: SuggestionField
    suggested: FactOut
    link: str
    reason: str
    sent_at: datetime
    status: Literal["waiting", "accepted", "declined", "ended", "withdrawn"] = Field(
        description="declined shows a day or two after it was sent. ended: tik has this value from "
        "elsewhere, or the portfolio doesn't hold the security any more. withdrawn: this person "
        "took it back"
    )


class ApprovedFactOut(Out):
    """A value in use that an admin approved. `links`: every one for an admin, for anyone else only
    what they sent themselves."""

    field: SuggestionField
    value: FactOut
    links: list[SourceLinkOut]


class SuggestionsOut(Out):
    fields: list[SuggestionField] = Field(description="what may be suggested for this security")
    choices: dict[SuggestionField, list[str]] = Field(description="the fields chosen from a list")
    managers: list[str] = Field(description="the fund managers to choose from")
    mine: list[SuggestionOut]
    approved: list[ApprovedFactOut]


class SecurityQuestionOut(Out):
    """What a report says about a security that others hold too, for an admin to decide: what it
    is, never whose report it was or who holds it."""

    id: int
    security_id: int
    name: str
    display_names: DisplayNamesOut
    tase_number: str | None
    isin: str | None
    symbol: str | None
    field: ClaimField
    stored: str | None = Field(description="what tik has now")
    reported: str
    merge: MergeOut | None
    status: ClaimStatus
    previous: str | None = Field(description="accepted: what it replaced (null: it was unknown)")
    settles_kind: SecurityKind | None = Field(
        description="a currency: the kind that the same report says, set with it if accepted "
        "(open) or taken back with it if undone (accepted)"
    )
    links: list[SourceLinkOut] = Field(
        description="open: where the same value is stated, when someone suggested it too"
    )


class SecurityAnswerIn(In):
    """The answer, with what the question showed: if either changed meanwhile, nothing is done
    (`question_changed`)."""

    answer: Literal["accept", "keep"]
    stored: str | None
    merges_with: int | None = Field(description="the id of `merge`, when the question had one")
    settles_kind: SecurityKind | None = Field(
        None, description="to accept a currency: the question's `settles_kind`"
    )
    merges_as: SecurityKind | None = Field(
        None, description="to accept a merge: the `merges_as` of `merge`"
    )
    links: list[str] = Field([], description="the address of each of the question's `links`")


class PriceIn(In):
    date: date
    close: MoneyText = Field(description="the price, as a decimal string")
    unit: PriceUnit | None = Field(None, description="defaults to the security's unit")
    confirm: bool = Field(
        False,
        description="store it even though it is over 20x off the stored price nearest its day "
        "(otherwise unit_mismatch)",
    )


class FundFigureOut(BaseModel):
    """One figure of a fund on a day, with where it came from. `estimated`: a guess (a TASE band
    or classification, or the default for the kind). A figure no source has is not sent at all
    (the field is null): unknown, never 0."""

    pct: Money = Field(description="percent points (a yearly fee, or an exposure)")
    basis: Basis
    estimated: bool
    as_of: date | None = Field(description="the date of the source, where it has one")
    detail: str | None = Field(description="the TASE band or classification it came from")


def figure_out(figure: Figure | None) -> FundFigureOut | None:
    if figure is None:
        return None
    return FundFigureOut(pct=figure.pct, basis=figure.basis, estimated=figure.estimated,
                         as_of=figure.as_of, detail=figure.detail)  # fmt: skip


class FundManualOut(BaseModel):
    """The entry typed by hand. A null field has no manual figure."""

    fee_pct: Money | None = Field(description="the total yearly fee (stored in `ter_pct`)")
    equity_exposure_pct: Money | None
    fx_exposure_pct: Money | None
    bond_exposure_pct: Money | None
    source_url: str | None
    as_of: date | None


class FundDetailsOut(BaseModel):
    """A fund's figures today, each from the first source that has it, and the manual entry."""

    security_id: int
    kind: SecurityKind
    day: date
    fee: FundFigureOut | None
    equity: FundFigureOut | None
    fx: FundFigureOut | None
    bonds: FundFigureOut | None
    manual: FundManualOut | None


class ClassPartOut(BaseModel):
    """A share of a holding in a class, in percent points; `leverage` is the negative line that
    makes the parts of a fund whose exposure passes 100% add up to 100."""

    asset_class: AssetClass | Literal["leverage"]
    pct: Money


class ManagerOut(BaseModel):
    """Who runs a holding: a fund's manager, `direct` (a share held directly: `name` is the
    issuer), the account's institution (a pension or gemel balance), none (cash, crypto) or
    unclassified."""

    kind: ManagerKind
    name: str | None
    institution: Institution | None


class ClassificationOut(BaseModel):
    """A security's class parts, region, style and manager, each dimension with where it came
    from. `asset_class` is the largest part. `estimated`: a look-through figure is an estimate."""

    classes: list[ClassPartOut]
    asset_class: AssetClass
    region: Region
    style: Style
    manager: ManagerOut
    guaranteed: bool
    class_source: Source
    region_source: Source
    style_source: Source
    manager_source: Source
    estimated: bool
    as_of: date | None


class ClassificationManualOut(BaseModel):
    """The tag typed by hand. A null field is no override for that dimension."""

    asset_class: AssetClass | None
    guaranteed: bool
    region: Region | None
    style: Style | None
    manager: str | None


class LookThroughOut(BaseModel):
    """A fund's class parts from its figures (before any tag)."""

    classes: list[ClassPartOut]
    estimated: bool
    as_of: date | None


class ClassificationDetailsOut(BaseModel):
    """What tik derives for the security, the user's tag, and what counts (the tag wins per
    dimension)."""

    security_id: int
    kind: SecurityKind
    derived: ClassificationOut
    manual: ClassificationManualOut | None
    effective: ClassificationOut
    look_through: LookThroughOut | None


class ClassificationManualIn(In):
    """The tag. A field left out or null is no override; everything null and `guaranteed` false
    removes the tag. `guaranteed` (a designated bond) needs the class `bonds`; `unclassified`
    is not a choice."""

    asset_class: AssetClass | None = None
    guaranteed: bool = False
    region: Region | None = None
    style: Style | None = None
    manager: str | None = Field(None, description="1 to 100 characters")


PercentText = Annotated[
    str | None, StringConstraints(strip_whitespace=True, pattern=r"^(-?\d+(\.\d+)?)?$")
]


class FundManualIn(In):
    """The manual entry. A field left out or null is no figure (never 0). Percent points, as
    decimal strings: fee 0 to 10, exposures -300 to 300 (leverage may pass 100)."""

    fee_pct: PercentText = Field(None, description="the total yearly fee")
    equity_exposure_pct: PercentText = None
    fx_exposure_pct: PercentText = None
    bond_exposure_pct: PercentText = None
    source_url: Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=1000)] = (
        Field(None, description="http or https only")
    )
    as_of: date | None = None


class SplitIn(In):
    """`date` is the first day trading at the new terms; `ratio` is new units per old one, a
    decimal string."""

    date: date
    ratio: MoneyText


class SplitOut(Out):
    security_id: int
    date: date
    ratio: Money
    source: SplitSource


class PriceOut(Out):
    security_id: int
    date: date
    close: Money
    currency: str
    unit: PriceUnit
    source: PriceSource


class GroupCrossingOut(BaseModel):
    from_group: PortfolioGroup
    to_group: PortfolioGroup


class TransactionOut(Out):
    id: int
    account_id: int
    import_id: int
    security_id: int | None
    value_date: date
    trade_date: date | None
    type: TransactionType
    property_item: PropertyItem | None = Field(
        description="what a property's row is (its type says only how it counts); null for any "
        "other account's"
    )
    raw_action: str
    raw_description: str | None
    quantity: Money | None
    price: Money | None
    price_unit: PriceUnit | None
    currency: str
    amount_ccy: Money
    amount_ils: Money | None
    fx_rate: Money | None
    commission: Money
    custody_fee: Money
    tax_il: Money
    tax_foreign: Money
    external: bool = Field(description="crosses the account's boundary (a flow for returns)")
    manual: bool = Field(description="from a manual history or correction file")
    corrected: bool = Field(description="from a manual correction file (a row a report left out)")
    direction: Literal["in", "out"] | None = Field(
        description='an external row: "in" (money into the portfolio) or "out"; null if internal'
    )
    flow_ils: Money | None = Field(
        description="the size of the row's external flow in shekels (a transfer at market "
        "value); null when internal, or when a rate or price it needs isn't stored"
    )
    amount_in_ils: Money | None = Field(
        description="amount_ccy in shekels: the report's own figure, else at the day's rate; "
        "null when no rate is stored"
    )
    paired: bool = Field(
        description="half of a transfer between the portfolio's accounts whose other side is in "
        "tik too: across the portfolio the two cancel out"
    )
    crosses_groups: GroupCrossingOut | None = Field(
        default=None,
        description="a paired row whose two sides are in different portfolio groups: from which "
        "group the money or units went to which (each group counts its side as money in or out)",
    )
    file_name: str | None = Field(
        description="the file the row was imported from; null for a row tik derived itself"
    )
    typed: bool = Field(
        False,
        description="a property's row typed in its form (a cost of buying or a payment of "
        "the price), from no file",
    )
    cost_kind: CostKind | None = Field(
        None, description="of a typed cost of buying: what it was for (a label only)"
    )
    paid_by: PaidBy | None = Field(
        None, description="of a payment of a property's price: who paid it; a payment the "
        "mortgage paid is no money of the owner's put in"
    )  # fmt: skip
    counts_on: date | None = Field(
        None, description="of a cost of buying or a payment of the price from before the "
        "purchase: the purchase day, on which figures count it, but for the money-weighted return "
        "since the start, which goes by the day it was paid, as this row's shekel amounts do"
    )  # fmt: skip
    estimate: Literal["unreported", "track"] | None = Field(
        description="a row tik estimated: for a period no report covers, or for the months after "
        "a pension's latest report from its linked track; null for a reported row"
    )
    transfer_ref: str | None
    notes: str | None


class TransactionTotals(BaseModel):
    """Over every row the filters match, not just the page, in shekels. A transfer between the
    portfolio's accounts whose two sides both match cancels out (its fee, paid from checking,
    stays)."""

    into: Money = Field(description="money into the portfolio (a positive amount)")
    out_of: Money = Field(description="money out of the portfolio (a positive amount)")
    costs: Money = Field(description="commissions and fees")
    unvalued: int = Field(
        description="rows left out of the sums: a rate or price they need isn't stored"
    )
    approximate: int = Field(
        description="rows in the sums valued at an approximate rate or price (a market rate "
        "instead of the Bank of Israel's, a nearby trade's price, another listing's or the last "
        "known one)"
    )


class TransactionPage(BaseModel):
    items: list[TransactionOut]
    total: int
    page: int
    page_size: int
    totals: TransactionTotals


# --- imports -------------------------------------------------------------------------------------


class RowOut(BaseModel):
    """A row as the diff compares it."""

    value_date: date
    type: str
    raw_action: str
    security_key: str | None
    quantity: Money | None
    amount_ccy: Money
    currency: str
    property_item: PropertyItem | None = Field(
        default=None, description="what a property's row is; null for any other account's"
    )
    outside_cash: bool = Field(
        default=False,
        description="the money went straight to or from the owner, not through the account's cash "
        "(a property's rent and costs); it can be all that a changed row changes",
    )


class ChangedRowOut(BaseModel):
    old: RowOut
    new: RowOut


class DiffOut(BaseModel):
    added: int
    removed: int
    changed: int
    refreshed: int = Field(description="the same rows with other stored fields updated")
    unchanged: int
    existing_in_window: int
    warning: bool = Field(
        description="many existing rows would go or be rewritten: a partial file or the wrong "
        "account? Committing needs confirm_removals"
    )
    added_rows: list[RowOut] = Field(
        description="the first rows of each list (left empty in `GET /imports/pending`: "
        "`GET /imports/{id}` has them)"
    )
    removed_rows: list[RowOut]
    changed_rows: list[ChangedRowOut]


class CandidateOut(BaseModel):
    account_id: int
    label: str = Field(description="name, institution, kind, last digits and dates covered")
    score: float | None = Field(description="share of the overlapping rows that match")


class AccountQuestionOut(BaseModel):
    """What to ask about the account, when tik couldn't decide alone."""

    decision: Literal["confirm", "choose", "create"] = Field(
        description='"confirm" (looks like suggested_account_id: ask), "choose" (pick one of '
        'the candidates or a new account) or "create" (a new account; its kind if needs_kind)'
    )
    suggested_account_id: int | None
    candidates: list[CandidateOut]
    needs_kind: bool
    may_create: bool = Field(
        description="whether the file can make a new account; false for a property's file, whose "
        "property is added with its details first"
    )
    default_name: str
    number: str | None = Field(
        None,
        description="the account number the file states, when the account chosen gets it",
    )


class UnknownActionOut(BaseModel):
    raw_action: str
    description: str | None


class EstimatedRowOut(BaseModel):
    """A row the report dates only by its period (a pension's transfer), dated by an estimate;
    `row_dates` in the PATCH replaces it."""

    file_row_index: int
    raw_action: str
    amount: Money
    within_from: date
    within_to: date
    estimated_date: date
    basis: Literal["first deposit", "mid-period"] = Field(
        description='"first deposit" (money into a fund that opened empty) or "mid-period"'
    )


class NoteOut(BaseModel):
    """A message the UI translates: `code` names it, `params` fill it in (dates as ISO strings,
    money and quantities as decimal strings, a security as `security_id` and `security_name`).
    `text` is the English wording, for a code the UI doesn't know."""

    code: str
    params: dict[str, str | int]
    text: str


def note_out(note: str) -> NoteOut:
    """A `tik.notes.Note` as the API sends it."""
    return NoteOut(
        code=getattr(note, "code", "note"), params=getattr(note, "params", {}), text=str(note)
    )


def _as_notes(values: object) -> object:
    """Notes (or plain text, as an uncoded problem) as `NoteOut`s, whatever builds the response."""
    if not isinstance(values, list):
        return values
    return [note_out(v) if isinstance(v, str) else v for v in values]


Notes = Annotated[list[NoteOut], BeforeValidator(_as_notes)]


class AlikeOut(BaseModel):
    """A movement that a row of a batch may be the same as."""

    key: str = Field(description="names it, in an answer (`other`)")
    where: Literal["saved", "waiting", "same_batch"] = Field(
        description='"saved" in the account, "waiting" in a batch sent earlier, or "same_batch": '
        "an earlier row of this one"
    )
    source: str = Field(description="the file it came from, or the batch's document")
    number: int | None = Field(description="its row in a batch")
    day: date
    type: TransactionType
    raw_action: str
    security: str | None
    quantity: Money | None
    amount: Money
    currency: str
    property_item: PropertyItem | None


class AddedRowOut(BaseModel):
    """A row of a batch, with the figures as the assistant sent them."""

    number: int = Field(description="from 1: what the notes and the answers name it by")
    day: date | None = Field(description="null: not given, or one that can't be read")
    action: str | None
    security: str | None = Field(description="its number or symbol")
    name: str | None
    quantity: str | None
    price: str | None
    amount: str | None = Field(description="positive: the action says which way it went")
    currency: str | None
    fee: str | None
    tax: str | None
    through: str | None = Field(description="a property's: owner, manager or mortgage")
    note: str | None
    source_text: str | None = Field(description="the words of the document it was read from")
    unclear: list[str] = Field(description="the fields that couldn't be read with confidence")
    left_out: bool
    counts_as: Literal["history", "correction"] | None = Field(
        description="what it is saved as; null for a row that isn't"
    )
    alike: list[AlikeOut] = Field(description="what it may be the same as: to be answered")
    different: list[AlikeOut] = Field(description="what a person said it isn't the same as")
    same_as: AlikeOut | None = Field(description="what it was left out as the same as")
    same_gone: bool = Field(
        description="it was left out as the same as a movement that isn't there any more: to be "
        "kept or left out"
    )


class FileRowOut(BaseModel):
    """A row of a manual file that looks like one a saved batch added, and what was said of it."""

    number: int = Field(description="its row in the file: what the notes and the answers name")
    row: AlikeOut
    alike: list[AlikeOut] = Field(description="what it may be the same as: to be answered")
    different: list[AlikeOut] = Field(description="what a person said it isn't the same as")
    same_as: AlikeOut | None = Field(description="what it was left out as the same as")
    same_gone: bool = Field(
        description="it was left out as the same as a movement that isn't there any more: to be "
        "kept"
    )


class StatedTotalOut(BaseModel):
    """A total that the document states, beside what the rows come to."""

    what: str = Field(
        description="an action, or money_in, money_out, payout, cash_start or cash_end"
    )
    currency: str
    stated: Money
    found: Money | None = Field(description="null: it can't be checked")
    differs: bool


class AddedBatchOut(BaseModel):
    """What a batch of rows that an assistant prepared says, and what is asked about it."""

    assistant: str | None = Field(description="the name the assistant gave itself")
    source: str = Field(description="what the document is")
    document_from: date | None = Field(description="the period a statement is about")
    document_to: date | None
    rows_seen: int | None = Field(description="how many rows the assistant saw")
    rows_sent: int
    rows_left_out: int
    rows: list[AddedRowOut] = Field(
        description="left empty in `GET /imports/pending`: `GET /imports/{id}` has them"
    )
    totals: list[StatedTotalOut]
    totals_key: str | None = Field(
        description="set while a total differs: confirming says which differences were seen"
    )
    totals_confirmed: bool


class AlreadyThereOut(BaseModel):
    """The value of the same kind and day that is there already, and stays."""

    amount: Money
    month_only: bool
    number: int | None = Field(description="an earlier one of the batch; null: the property's own")


class AddedValueOut(BaseModel):
    """A dated value of a property, as the assistant read it."""

    number: int = Field(description="from 1: what the notes and the answers name it by")
    day: date | None
    month_only: bool = Field(description="the document states only the month")
    kind: PropertyValueKind | None
    currency: str | None
    amount: Money | None
    source_text: str | None = Field(description="the words of the document it was read from")
    unclear: list[str] = Field(description="the fields that couldn't be read with confidence")
    left_out: bool
    there: AlreadyThereOut | None


class AddedValuesOut(BaseModel):
    """What a batch of a property's values that an assistant prepared says."""

    assistant: str | None = Field(description="the name the assistant gave itself")
    source: str = Field(description="what the document is")
    values: list[AddedValueOut]


class SaleCheckOut(Out):
    key: str
    code: SaleCheck = Field(
        description="far_above, far_below: its price per m² against the middle one; per_sqm: the "
        "price looks like a price per m²; part: only a share was sold, so the price was brought "
        "to the whole home; uneven: its parts were sold at very different prices; area: its size "
        "is far from the property's; value: the Tax Authority put it at another amount; own_home: "
        "it has the property's own block, parcel and sub-parcel"
    )
    sale: int = Field(description="its place in the list, from 0")
    other: int | None = Field(description="the earlier sale it looks the same as, or a part of")
    asks: bool = Field(description="it waits for an answer; false: only said")
    low: Money | None = Field(
        description="uneven: the whole home's price by its cheapest part; `high`: by its dearest"
    )
    high: Money | None


class BroughtOut(Out):
    whole: Money = Field(description="the whole home's price on the day of the sale")
    price: Money = Field(description="that, brought to the estimate's day by the index")
    per_sqm: Money


class ComparisonOut(Out):
    day: date = Field(description="the estimate's")
    basis: ValueBasis = Field(
        description="the index that brought the prices to the day; awaiting_index or flat: none, "
        "so they are as they were"
    )
    index_day: date | None
    sales: list[BroughtOut] = Field(description="in the order given")
    checks: list[SaleCheckOut]
    amount: Money | None = Field(description="the estimate; null with fewer than `enough` sales")
    low: Money | None
    high: Money | None
    enough: int

    @classmethod
    def of(cls, found: Comparison) -> ComparisonOut:
        cents = Decimal("0.01")
        return cls(
            day=found.day, basis=found.basis, index_day=found.index_day,
            sales=[BroughtOut(whole=b.whole.quantize(cents), price=b.price.quantize(cents),
                              per_sqm=b.per_sqm.quantize(cents)) for b in found.sales],
            checks=[SaleCheckOut.model_validate(c) for c in found.checks],
            amount=found.amount, low=found.low, high=found.high, enough=ENOUGH,
        )  # fmt: skip


class AddedSaleOut(BaseModel):
    """A similar home that was sold, as the assistant read it."""

    number: int = Field(description="from 1: what the notes and the answers name it by")
    day: date | None
    area_sqm: Money | None
    price: Money | None = Field(description="of the share sold")
    share: Money | None = Field(description="of the ownership; null: nothing was said of it")
    rooms: Money | None
    floor: int | None
    built: int | None = Field(description="the year")
    kind: str | None = Field(description="the type of home, in the source's words")
    land_parcel: str | None = Field(
        description="its block, parcel and sub-parcel (`10001-20-3`, or `10001-20` with no "
        "sub-parcel); null: not said"
    )
    source_text: str | None = Field(description="the words of the document it was read from")
    unclear: list[str] = Field(description="the fields that couldn't be read with confidence")
    left_out: bool


class AddedSalesOut(BaseModel):
    """Sales of similar homes that an assistant prepared, and the estimate tik makes of them."""

    assistant: str | None = Field(description="the name the assistant gave itself")
    source: str = Field(description="what the document is")
    currency: str
    area_sqm: Money | None = Field(description="the property's own size")
    land_parcel: str | None = Field(
        description="the property's own; a sale with the same first two numbers is in its building"
    )
    sales: list[AddedSaleOut]
    counted: list[int] = Field(
        description="the numbers of the sales compared, in the order of `comparison`"
    )
    comparison: ComparisonOut | None = Field(description="null when they can't be compared")
    asked_of: str = Field(description="which sales the checks are about: sent back with an answer")
    agreed: list[str] = Field(description="the `key` of each check that was answered")


class AddedFigureOut(BaseModel):
    """A figure of a mortgage's document, as the assistant read it."""

    name: str = Field(
        description="of a loan's year: month_1 to month_12, paid, principal, "
        "principal_indexation, interest, interest_indexation, other_payments, "
        "early_repayment_fees, late_interest, parts, owed_principal, owed_indexation, "
        "owed_arrears, owed_late_interest and owed; of a notice: interest, fees, interest_total"
    )
    amount: Money | None = Field(description="null: it couldn't be read")
    source_text: str | None = Field(description="the words of the document it was read from")
    unclear: bool = Field(description="it couldn't be read with confidence")


class AddedLoanOut(BaseModel):
    number: str
    figures: list[AddedFigureOut]


class AddedMortgageOut(BaseModel):
    """What a mortgage's document that an assistant prepared says: a yearly statement (`year` and
    `loans`) or a monthly notice (`month`, `bank_account` and `figures`)."""

    assistant: str | None = Field(description="the name the assistant gave itself")
    source: str = Field(description="what the document is")
    year: int | None
    loans: list[AddedLoanOut]
    month: date | None = Field(description="its first day")
    bank_account: str | None
    figures: list[AddedFigureOut]


class PreviewOut(BaseModel):
    account_question: AccountQuestionOut | None
    unknown_actions: list[UnknownActionOut]
    estimated_rows: list[EstimatedRowOut]
    warnings: list[NoteOut]
    conflicts: list[NoteOut] = Field(description="what stops it being committed as it is")
    blockers: list[str] = Field(description="what's left before it can be committed")
    diff: DiffOut | None = Field(description="transactions files with an account and period")
    holdings_new: int
    holdings_replaced: int
    ready: bool = Field(
        description="nothing left to ask and nothing already saved is removed or rewritten: the "
        "file can be approved together with others (`batch` in the commit)"
    )
    token: str = Field(description="stands for what this preview says: `seen` in a batch commit")
    file_rows: list[FileRowOut] = Field(
        default=[], description="of a manual file: its rows that look like ones a batch added"
    )
    added: AddedBatchOut | None = Field(
        default=None, description="a batch of rows that an assistant prepared; null for a file"
    )
    values: AddedValuesOut | None = Field(
        default=None, description="a batch of a property's values that an assistant prepared"
    )
    sales: AddedSalesOut | None = Field(
        default=None, description="similar homes' sales that an assistant prepared"
    )
    mortgage: AddedMortgageOut | None = Field(
        default=None, description="a mortgage's document that an assistant prepared"
    )


class SentByOut(BaseModel):
    """The assistant that sent an original file, or asked tik to fetch a report."""

    assistant: str | None = Field(description="what it calls itself")
    fetched: bool = Field(description="tik fetched the report itself, because the assistant asked")


class ImportOut(BaseModel):
    id: int
    file_name: str
    institution: Institution | None
    report_kind: ReportKind | None
    status: ImportStatus
    imported_at: datetime
    account_id: int | None
    period_from: date | None
    period_to: date | None
    period_source: Literal["file", "suggested", "user"] | None = Field(
        description='"file", "suggested" or "user"'
    )
    period_basis: Literal["rows", "upload", "continues"] | None = Field(
        description="how a suggested period was chosen: from the first row to the last, to the "
        "upload day, or from the day after what the account already covers (null: not said)"
    )
    as_of: date | None
    as_of_source: Literal["report", "file", "user"] | None = Field(
        description='"report" (stated in it), "file" (its own date: confirm it) or "user"'
    )
    rows: int | None
    preview: PreviewOut | None = Field(
        description="while staged: the one stored when the file was staged or last recomputed "
        "(null while `preview_outdated` and none was stored yet)"
    )
    preview_outdated: bool = Field(
        description="staged, and the stored preview is being recomputed (something it reads "
        "changed) or none is stored yet: it may be out of date until the next read",
    )
    error: ErrorOut | None = Field(description="why it failed (status failed)")
    in_run: bool = Field(
        description="staged and waiting in a run of files approved together: the worker saves it "
        "next (it can't be changed, saved or discarded meanwhile: 409 `import_in_run`)"
    )
    sent_by: SentByOut | None = Field(
        description="the assistant that sent this file or asked tik to fetch it; null: a person "
        "added it, tik fetched it otherwise, or it is a batch that an assistant prepared"
    )


class AddedAnswerIn(In):
    """What a person says of rows of a batch, or of a manual file, that waits."""

    rows: list[int] = Field(min_length=1, max_length=200)
    answer: Literal["leave_out", "reset", "same", "different"] = Field(
        description="leave_out; reset: keep it, and ask again what was answered about it; same or "
        "different: of one row, beside the movement `other`. Of a property's values and "
        "of similar sales only the first two; of a manual file's rows not the first"
    )
    other: str | None = Field(default=None, max_length=64, description="the movement's `key`")


class AddedAgreeIn(In):
    """What a person said is right of what is asked about similar sales."""

    of: str = Field(max_length=64, description="the `asked_of` of what was shown")
    keys: list[Annotated[str, Field(max_length=40)]] = Field(
        max_length=1000, description="the `key` of every check answered, instead of those before"
    )


class AddedPatch(In):
    answers: list[AddedAnswerIn] = Field(default=[], max_length=200)
    confirm_totals: str | None = Field(
        default=None, max_length=64, description="the `totals_key` of the differences shown"
    )
    agree: AddedAgreeIn | None = None


class SavedBatchOut(BaseModel):
    """A saved batch of rows that an assistant prepared."""

    id: int
    account_id: int
    account_name: str
    source: str
    assistant: str | None
    sent_at: datetime
    rows: int
    first: date
    last: date
    mortgage: bool = Field(
        False, description="a mortgage's document: its rows are the payments, none of a notice"
    )


class NeedsPeriodOut(BaseModel):
    import_id: int
    source: str
    rows: int


class LeftElsewhereOut(BaseModel):
    """A row that another saved batch left out as the same as one of these."""

    import_id: int
    source: str
    number: int
    day: date
    action: str
    currency: str
    amount: Money
    same_as: int = Field(
        description="the number of the row to be removed that it is the same as: of those with the "
        "same one, at most one may be added"
    )
    may_add: bool = Field(
        description="false: its day takes no row any more, or it is half of a conversion"
    )


class RemovalOut(BaseModel):
    """What removing the rows of a saved batch does."""

    rows: int
    first: date
    last: date
    period_from: date | None = Field(description="the days the batch says it covers")
    period_to: date | None
    needed_by: list[NeedsPeriodOut] = Field(
        description="other batches with rows on those days only: then the days stay covered"
    )
    left_elsewhere: list[LeftElsewhereOut]
    token: str = Field(description="stands for all this: `seen` when removing")


class AddBackIn(In):
    import_id: Id
    number: int = Field(ge=1, le=200)


class RemoveRowsIn(In):
    seen: str = Field(max_length=64, description="the `token` of what was shown")
    add_back: list[AddBackIn] = Field(
        default=[], max_length=200, description="rows of `left_elsewhere` to add now"
    )


class QueueCountsOut(BaseModel):
    """Where the portfolio's unfinished files stand, for the Data page (one request)."""

    queued: int = Field(description="uploaded, waiting for the worker")
    processing: int = Field(description="being read now")
    ready: int = Field(description="staged, nothing left to ask: can be approved")
    needs_answer: int = Field(description="staged, with something the user must settle")
    updating: int = Field(description="staged, its preview is being recomputed or not stored yet")
    failed: int = Field(description="couldn't be read: the reason is in `error`")
    saving: int = Field(
        description="staged, approved and waiting in a run to be saved (not counted as ready or "
        "needs_answer)"
    )


NotSavedCode = Literal[
    "import_blocked",
    "needs_answer",
    "would_replace_rows",
    "confirm_removals",
    "preview_changed",
    "replaced_since_staged",
    "commit_failed",
    "import_not_staged",
    "import_not_found",
    "not_allowed",
]


class ImportNotSavedOut(BaseModel):
    """A file of a run that was not saved: it is left as it was, staged (unless it is gone)."""

    id: int
    file_name: str = Field(description="empty for a file that is not one of the portfolio's")
    code: NotSavedCode = Field(
        description="why: `import_blocked`, `needs_answer`, `would_replace_rows`, "
        "`confirm_removals`, `preview_changed`, `replaced_since_staged`, `commit_failed` (it is "
        "in the error log), `import_not_staged` (discarded or saved meanwhile), "
        "`import_not_found`, or `not_allowed` (the user who approved no longer manages the "
        "portfolio)"
    )


class ImportRunOut(BaseModel):
    """Staged files approved together and saved one by one by the server (`POST
    /imports/approve`). Progress is `saved` + `not_saved` out of `count`."""

    id: int
    count: int = Field(description="the files approved")
    saved: int
    not_saved: list[ImportNotSavedOut]
    finished: bool
    created_at: datetime
    finished_at: datetime | None


class ApproveFileIn(In):
    id: Id
    seen: str = Field(
        max_length=20_000, description="the `token` of the preview the user approved for this file"
    )


class ApproveIn(In):
    files: list[ApproveFileIn] = Field(
        min_length=1, max_length=5000, description="the files approved, any order"
    )


class PendingImportsOut(BaseModel):
    counts: QueueCountsOut
    run: ImportRunOut | None = Field(
        description="the portfolio's latest run of approved files (finished or not); null when "
        "there has been none. While it is not `finished` the page polls for its progress"
    )
    imports: list[ImportOut] = Field(
        description="queued, processing, failed and staged files, newest first, each staged one "
        "with its stored preview"
    )


class PriceMismatchOut(BaseModel):
    """A day on which a price file disagrees with a price already stored."""

    day: date
    file_price: Money = Field(description="agorot")
    stored_price: Money
    stored_unit: PriceUnit
    source: str = Field(description="a price source, or holdings_report")


class PriceFileSecurityOut(BaseModel):
    security_id: int
    name: str
    tase_number: str


class PriceFileOut(BaseModel):
    """A price history downloaded by hand, a fund's from Maya or a bond's from TASE's site, checked
    against what's stored (nothing is written until it's committed). Prices are market data, shared
    by every portfolio."""

    key: str = Field(description="the file's id in the raw store; commit it with this")
    source: Literal[PriceSource.MAYA_FILE, PriceSource.TASE_FILE]
    title: str | None = Field(
        description="what a file from TASE's site calls the security: it doesn't say its number"
    )
    security_id: int
    name: str
    tase_number: str
    first: date
    last: date
    rows: int
    new_days: int = Field(
        description="days not stored from such a file yet; like the counts below, only of the days "
        "this portfolio needs (the file may start earlier)"
    )
    already_stored: int
    agreeing_days: int = Field(description="new days that agree with another stored source")
    mismatches: int = Field(description="days that disagree: the file is refused if any")
    first_mismatch: PriceMismatchOut | None
    estimated_replaced: int | None = Field(
        None, description="after saving: held days priced between known prices that are now exact"
    )
    estimated_left: int | None = Field(
        None, description="after saving: held days still priced between known prices"
    )
    warnings: list[NoteOut] = Field(
        default_factory=list, description="what the file's prices are saved in spite of"
    )
    possible_securities: list[PriceFileSecurityOut] = Field(
        default_factory=list,
        description="a bond's file doesn't say its number: the portfolio's bonds that its prices "
        "don't rule out, for the person to say that it is another one (`previewPriceFile`); empty "
        "when there is no other, and once the file is saved",
    )


class SavedPriceFileOut(BaseModel):
    """A bond's price history from TASE's site that this portfolio saved. An admin can take it back
    (`takeBackPriceFile`)."""

    key: str = Field(description="the file's id in the raw store")
    security_id: int
    name: str
    tase_number: str | None
    saved_at: datetime


class PriceFileChoiceOut(BaseModel):
    """A bond's price history from TASE's site that neither its title nor its prices match to one of
    the portfolio's bonds: the person says which one it is (`previewPriceFile`, then the commit)."""

    key: str = Field(description="the file's id in the raw store")
    title: str = Field(description="what the file calls the security")
    first: date
    last: date
    rows: int
    securities: list[PriceFileSecurityOut] = Field(
        description="the portfolio's bonds that the file's prices don't rule out"
    )


class TrackFileOut(BaseModel):
    """A Pensia-net or Gemel-net file (the track CSVs, or the asset-mix XML), checked against what
    is stored (nothing is written until it's committed). Track data is public, shared by every
    portfolio; gemel tracks are only stored for now. A "track-month" is one track in
    one month (for the XML: its asset mix that month); a stored one that differs is replaced when
    committed."""

    key: str = Field(description="the file's id while it waits; commit it with this")
    dataset: Literal["pensia", "gemel"]
    file_type: Literal["csv", "mix"]
    first_month: date
    last_month: date
    months: int
    tracks: int
    new_tracks: int = Field(description="tracks not stored yet")
    rows: int = Field(description="track-months in the file")
    new: int = Field(description="track-months not stored yet")
    equal: int = Field(description="track-months already stored, the same")
    differing: int = Field(description="track-months already stored with other values")
    updated_tracks: int = Field(
        description="stored tracks whose name or description (for the XML: whose fund) this "
        "file changes"
    )
    first_differing_track: int | None
    first_differing_month: date | None
    first_differing_name: str | None


class UploadUrlIn(In):
    file_name: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    size: int = Field(ge=1, description="the file's size in bytes")


class UploadUrlOut(BaseModel):
    object: str = Field(description="the staging object the file will be, for `from-staging`")
    url: str = Field(description="PUT the file's bytes here, with the content type below")
    content_type: str
    headers: dict[str, str] = Field(description="send these headers with the PUT, as given")
    expires_in_seconds: int


class FromStagingIn(In):
    object: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    file_name: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    modified: int | None = Field(None, description="the file's last-modified time (ms)")


class NewAccountIn(In):
    display_name: Name | None = Field(None, description="defaults to the institution's name")
    account_kind: OfferedKind | None = Field(None, description="needed for Spark")
    account_number: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] | None
    ) = Field(None, description="for display, when the file has none")


class PeriodIn(In):
    start: date
    end: date


def _known(value: TransactionType) -> TransactionType:
    if value is TransactionType.UNKNOWN:
        raise ValueError("map the action to a type other than UNKNOWN")
    return value


class MappingIn(In):
    raw_action: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
    ]
    description: str | None = Field(None, max_length=500)
    type: Annotated[TransactionType, AfterValidator(_known)]


class RowDateIn(In):
    file_row_index: Annotated[int, Field(ge=0, le=MAX_ID)]
    date: date


class ImportPatch(In):
    account_id: Id | None = None
    new_account: NewAccountIn | None = None
    period: PeriodIn | None = None
    as_of: date | None = None
    row_dates: list[RowDateIn] = Field(
        default_factory=list, description="dates for estimated_rows, within their period"
    )
    mappings: list[MappingIn] = Field(
        default_factory=list, description="remembered for later files from the institution too"
    )


class CommitIn(In):
    confirm_removals: bool = Field(False, description="needed when the diff has a warning")
    batch: Literal["first", "next"] | None = Field(
        None,
        description="one of several files approved together: saved only if it is still `ready` "
        "(409 `needs_answer` or `would_replace_rows` otherwise) and does what its preview said "
        "(409 `preview_changed`; `seen` is required). `next` once a file of the same "
        "approval was saved: the backup taken before that one covers them all",
    )
    seen: str | None = Field(
        None,
        max_length=20_000,
        description="the `token` of the preview the user approved. Also for "
        "a file saved on its own: 409 `preview_changed` when it would now change a security that "
        "others hold, replace a currency or a kind the user picked, or move dividends to another "
        "security, and that preview didn't say so",
    )

    @model_validator(mode="after")
    def _batch_was_seen(self) -> Self:
        if self.batch is not None and self.seen is None:
            raise ValueError("a batch commit needs the approved preview's token (seen)")
        return self


class RefreshResultOut(BaseModel):
    """One thing a market data refresh did or hit: a note the UI words (`code`, `params`, with
    the English `text` as the fallback), about one of the portfolio's securities or about none."""

    security_id: int | None = Field(description="None for CPI and exchange rates")
    security_name: str | None
    level: Literal["info", "warning", "failure"]
    code: str
    params: dict[str, str | int]
    text: str


class RebuildCountsOut(BaseModel):
    imports_replayed: int
    answers_reapplied: int
    answers_dropped: int = Field(
        description="answers whose rows no longer match; their questions return"
    )
    maya_files: int
    held_kept: int = Field(description="held files that couldn't be read again, left as they were")
    securities_merged: int = Field(
        default=0,
        description="securities that had transactions or holdings before and none after: merged "
        "into another with the same symbol",
    )
    corrections_left_out: int = Field(
        default=0,
        description="rows entered by hand that counted before and are now left out, as a report "
        "states the figures of their days",
    )


class RebuildProgressOut(BaseModel):
    """How far a running rebuild is, counted over every portfolio's files."""

    done: int = Field(
        description="files read; equal to `total` once only what follows them is left"
    )
    total: int = Field(description="files to read")


class RebuildProblemOut(BaseModel):
    code: str = Field(
        description="'file_missing', 'file_missing_other', 'price_file', "
        "'price_file_other', 'price_file_unheld', 'job_running', 'data_busy'",
    )
    file: str | None = Field(default=None, description="the report file that is missing")


class JobOut(BaseModel):
    id: int
    kind: JobKind
    status: JobStatus
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    lines: list[str] = Field(description="what the job did, source by source (the CLI's text)")
    results: list[RefreshResultOut] = Field(
        description="a market data refresh's results, structured: only the portfolio's own"
        " securities",
    )
    error: str | None
    import_id: int | None = Field(description="a fetch's import, once it has one")
    saved: bool = Field(
        default=False, description="a fetch's report was saved at once: nothing to confirm"
    )
    error_code: str | None = Field(description="a fetch's failure, as a code ('keys_missing')")
    error_names: list[str] = Field(description="the environment variables a fetch needs")
    problems: list[RebuildProblemOut] = Field(
        default_factory=list, description="what stopped a rebuild from starting"
    )
    rebuild: RebuildCountsOut | None = Field(
        default=None, description="what a finished rebuild did"
    )
    rebuild_progress: RebuildProgressOut | None = Field(
        default=None, description="how far a running rebuild is, when that is known"
    )


class PortfolioPatch(In):
    name: Name | None = None
    locale: Locale | None = None


class SettingsOut(BaseModel):
    version: str
    data_dir: str = Field(description="where the database, raw files and backups live")
    read_only: bool = Field(description="another machine uses the data directory")
    cpi_convention: str = Field(description='"known" index (the one published by each day)')
    rebuild_backup: bool = Field(description="a rebuild copies the database first (SQLite only)")


class FeedbackElementIn(In):
    """The part of the screen the user picked. Label and text are masked again on the server;
    role, key and path are identifiers from the app's own code, so their characters are limited."""

    model_config = ConfigDict(extra="forbid")

    role: str | None = Field(default=None, max_length=40, pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")
    label: str | None = Field(default=None, max_length=300)
    key: str | None = Field(default=None, max_length=200, pattern=r"^[A-Za-z0-9_.:-]+$")
    path: str | None = Field(default=None, max_length=300, pattern=r"^[A-Za-z0-9_./>:\- ]+$")
    text: str | None = Field(default=None, max_length=1000)

    @field_validator("path")
    @classmethod
    def _no_long_digit_runs(cls, value: str | None) -> str | None:
        # The path is made of the app's own tags; digits that long are an id or a number.
        if value is not None and LONG_DIGITS.search(value):
            raise ValueError("a path never holds a run of four digits")
        return value


class FeedbackIn(In):
    model_config = ConfigDict(extra="forbid")

    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]
    portfolio_id: int | None = Field(
        default=None, ge=1, le=MAX_ID, description="the portfolio open on screen"
    )
    element: FeedbackElementIn | None = None
    route: str | None = Field(default=None, max_length=100, pattern=r"^/[A-Za-z0-9_/-]*$")
    params: dict[str, Annotated[str, Field(max_length=200)]] = Field(
        default_factory=dict, max_length=30, description="the URL's query; only known ones are kept"
    )
    language: Locale | None = None
    theme: Literal["light", "dark"] | None = None
    viewport_w: int | None = Field(default=None, ge=1, le=20000)
    viewport_h: int | None = Field(default=None, ge=1, le=20000)
    pointer: Literal["fine", "coarse"] | None = None
    app_version: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9._+-]+$")


class ClientCrashIn(In):
    """A screen that failed to render: the exception's type, the names of the error boundaries it
    passed (outside in) and the route template. Never a message, a stack, props or state: any
    other field is refused."""

    model_config = ConfigDict(extra="forbid")

    type: str = Field(pattern=r"^[A-Za-z_$][A-Za-z0-9_$]{0,59}$", description="e.g. TypeError")
    path: str = Field(
        max_length=CRASH_PATH_MAX,
        pattern=r"^[a-z][a-z0-9:_-]{0,39}( > [a-z][a-z0-9:_-]{0,39}){0,7}$",
        description="the error boundaries' names joined by ' > ', e.g. shell > page:home",
    )
    route: str = Field(
        max_length=100,
        pattern=r"^/[A-Za-z:_/-]*$",
        description="the route template of one of the app's pages, never a concrete path",
    )

    @field_validator("route")
    @classmethod
    def _known_route(cls, route: str) -> str:
        if route not in CRASH_ROUTES:
            raise ValueError("not one of the app's pages")
        return route


class FeedbackItemOut(BaseModel):
    """One of the caller's own items: what they wrote and where it stands (never the PR)."""

    id: int
    created_at: datetime
    note: str
    status: FeedbackStatus
    closed_on: date | None = Field(description="when it was fixed or closed")
    reply: str | None = Field(description="why it won't be fixed, as written")


class ErrorItemOut(BaseModel):
    """An error the caller's own action caused, as a plain kind."""

    id: int
    kind: ErrorKind
    status: FeedbackStatus
    first_seen: datetime
    last_seen: datetime
    closed_on: date | None


class MyFeedbackOut(BaseModel):
    feedback: list[FeedbackItemOut]
    errors: list[ErrorItemOut]


class TagIn(In):
    name: str


class TagsIn(In):
    tag_ids: list[Id]


class TagOut(BaseModel):
    id: int
    name: str
    security_ids: list[int] = Field(description="the securities carrying the tag")
