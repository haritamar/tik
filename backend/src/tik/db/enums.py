"""Enumerations stored as strings (with CHECK constraints) in the DB."""

from enum import StrEnum


class Locale(StrEnum):
    HE = "he"
    EN = "en"


class Role(StrEnum):
    """What a member may do in a portfolio: manage it (import, confirm, edit) or only view it."""

    MANAGE = "manage"
    VIEW = "view"


class ReportCadence(StrEnum):
    """How often an account's reports are expected (see "Staying up to date"): a monthly,
    quarterly or yearly report, or data fetched through an API whenever the user fetches it."""

    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    YEARLY = "yearly"
    ON_FETCH = "on_fetch"


class Institution(StrEnum):
    OTSAR = "otsar"
    EXCELLENCE = "excellence"
    SPARK = "spark"
    KRAKEN = "kraken"
    PHOENIX = "phoenix"  # הפניקס: pension funds (reports state balances, not units)
    IBKR = "ibkr"  # Interactive Brokers: Flex Query reports (XML)
    CLAL = "clal"  # כלל: pension funds (the same kind of reports as Phoenix's, in visual order)
    MANUAL = "manual"  # none: an account kept by hand that no institution reports (a property)

    @property
    def is_pension(self) -> bool:
        """A pension fund: its reports state balances and make only pension accounts."""
        return self in (Institution.PHOENIX, Institution.CLAL)

    @property
    def track_company(self) -> str | None:
        """The word that names this fund's managing company in the regulator's track data
        (a whole word of `PensionTrack.managing_corporation`), for a pension institution."""
        return {Institution.PHOENIX: "הפניקס", Institution.CLAL: "כלל"}.get(self)

    @property
    def default_cadence(self) -> ReportCadence:
        """The expected report, detected from the source: the pension funds (Phoenix, Clal)
        report quarterly, Kraken and IBKR are fetched through their APIs, brokers and funds
        report monthly. An account no institution reports has no report on a schedule (and no
        check asks for one: `reported_accounts`). An account's own reports can say otherwise
        (`tik.reconcile.cadence.detected_cadence`)."""
        if self.is_pension:
            return ReportCadence.QUARTERLY
        if self in (Institution.KRAKEN, Institution.IBKR, Institution.MANUAL):
            return ReportCadence.ON_FETCH
        return ReportCadence.MONTHLY


class PortfolioGroup(StrEnum):
    """Which total an account counts in: money the user invests, or retirement savings with a
    different horizon (a provident fund, a pension), or properties, whose values are estimates.
    Defaults from the kind; the user can move an account."""

    INVESTMENTS = "investments"
    RETIREMENT = "retirement"
    REAL_ESTATE = "real_estate"


class AccountKind(StrEnum):
    BANK_SECURITIES = "bank_securities"
    BROKERAGE = "brokerage"
    GEMEL = "gemel"  # קופת גמל (a regular provident fund, including one managed as an IRA)
    GEMEL_LEHASHKAA = "gemel_lehashkaa"  # קופת גמל להשקעה
    HISHTALMUT = "hishtalmut"
    CRYPTO = "crypto"
    PENSION = "pension"  # קרן פנסיה: valued by the balances its reports state
    PROPERTY = "property"  # a home or another property: one per account, with a `properties` row

    @property
    def default_group(self) -> PortfolioGroup:
        if self is AccountKind.PROPERTY:
            return PortfolioGroup.REAL_ESTATE
        retirement = self in (AccountKind.GEMEL, AccountKind.PENSION)
        return PortfolioGroup.RETIREMENT if retirement else PortfolioGroup.INVESTMENTS

    @property
    def tax_advantaged(self) -> bool:
        """Provident and study funds: v1 shows their returns before tax. The kind decides this,
        not the institution (Spark, for example, also offers ordinary taxable accounts)."""
        return self in (
            AccountKind.GEMEL,
            AccountKind.GEMEL_LEHASHKAA,
            AccountKind.HISHTALMUT,
            AccountKind.PENSION,
        )


# A property is added with its details (`tik.properties`), never as a plain account or by a file.
NOT_OFFERED: frozenset[StrEnum] = frozenset({Institution.MANUAL, AccountKind.PROPERTY})


class Occupancy(StrEnum):
    """How a property is used: always stated by the user, never told from its rent rows."""

    RENTED = "rented"
    LIVED_IN = "lived_in"


class AddressCheck(StrEnum):
    """How far the lookup of a property's address got (`tik.marketdata.geocode`). None: it wasn't
    looked up."""

    WAITING = "waiting"
    SUGGESTED = "suggested"  # found an address that reads differently: the user is asked
    CONFIRMED = "confirmed"
    NOT_FOUND = "not_found"  # nothing found, or the user said that it is another place
    FAILED = "failed"  # no answer: it can be asked again


class PropertyValueKind(StrEnum):
    """Where a property's dated value came from. The purchase price is the first one, if known."""

    PURCHASE = "purchase"
    KNOWN_VALUE = "known_value"  # a value the user knows, with no purchase (an inheritance, say)
    APPRAISAL = "appraisal"
    COMPARABLE_SALES = "comparable_sales"
    TAX_ASSESSMENT = "tax_assessment"


class PropertyItem(StrEnum):
    """What a row of a property is (docs/plan/05-parsers/07-manual-history.md, "A property's rows"):
    the words its type has no room for. Its `TransactionType` says how it counts."""

    RENT = "rent"
    MANAGEMENT_FEE = "management_fee"
    REPAIR = "repair"
    INSURANCE = "insurance"
    PROPERTY_TAX = "property_tax"
    ACCOUNTING = "accounting"
    OTHER_COST = "other_cost"
    IMPROVEMENT = "improvement"  # a renovation or an addition: raises the property's value
    PURCHASE_COSTS = "purchase_costs"  # purchase tax, lawyer, broker: money put in, no value
    WITHDRAWAL = "withdrawal"  # a manager's payout to the owner
    DEPOSIT = "deposit"  # money the owner sent the manager
    # What the owner paid the bank that month, from its statement (`tik.analytics.loans`).
    MORTGAGE_PAYMENT = "mortgage_payment"
    # A payment of the price, typed in the form or in a manual file (#397): until the price is
    # paid in full, the rest is owed to the seller.
    PURCHASE_PAYMENT = "purchase_payment"
    # Tax on the rent, not on the property itself (that is `PROPERTY_TAX`, a running cost): it
    # counts as tax, on the day it was paid or given back (#465).
    INCOME_TAX = "income_tax"
    INCOME_TAX_REFUND = "income_tax_refund"


class PaidBy(StrEnum):
    """Who paid a payment of a property's price (`PropertyRow.paid_by`, #397)."""

    OWNER = "owner"
    MORTGAGE = "mortgage"  # the loan was paid out to the seller


class CostKind(StrEnum):
    """What a cost of buying a property typed in its form was (`PropertyRow.kind`). A label only:
    every kind counts as `PropertyItem.PURCHASE_COSTS` does."""

    PURCHASE_TAX = "purchase_tax"
    LAWYER = "lawyer"
    AGENT = "agent"
    INDEX_LINKAGE = "index_linkage"  # on the contract price, paid on top of it
    OTHER = "other"


# Account kinds whose cash is a managed fund's balance, unless the account holds or held a
# security (then it is self-directed: `analytics.classification.fund_balance_accounts`). A
# balance is unknown (unclassified) unless a linked track looks through it, never 0% stocks.
BALANCE_ACCOUNTS = frozenset(
    {AccountKind.PENSION, AccountKind.GEMEL, AccountKind.GEMEL_LEHASHKAA, AccountKind.HISHTALMUT}
)
# Account kinds that can be run as an IRA (`analytics.classification.ira_accounts`).
IRA_ACCOUNTS = BALANCE_ACCOUNTS - {AccountKind.PENSION}


class CashModel(StrEnum):
    INSIDE = "inside"
    OUTSIDE = "outside"


class FeeSource(StrEnum):
    MAYA_FILE = "maya_file"  # the fee columns of a fund's price file downloaded from Maya
    YAHOO = "yahoo"  # a foreign ETF's expense ratio from Yahoo, one dated row per refresh day


class TrackDataset(StrEnum):
    """Which public dataset a pension or gemel track comes from (their ids never overlap)."""

    PENSIA = "pensia"
    GEMEL = "gemel"


class PriceUnit(StrEnum):
    AGOROT = "agorot"
    MAJOR = "major"
    CRYPTO = "crypto"


class CurrencySource(StrEnum):
    """Where a security's currency came from: a report states it, or the user picked it."""

    REPORT = "report"
    MANUAL = "manual"


class KindSource(StrEnum):
    """Where a security's kind came from, when the kind rule needs to know
    (`tik.marketdata.kinds`): a report says it, the user answered it, or TASE's bond lists have the
    number. NULL: the default or the rule's own, which it may change."""

    REPORT = "report"
    MANUAL = "manual"
    CATALOG = "catalog"


class ClaimField(StrEnum):
    """A shared fact of a security that a report may say (old#335). An ISIN another security has
    means the two are one; a kind is only ever a bond (#61)."""

    ISIN = "isin"
    SYMBOL = "symbol"
    CURRENCY = "currency"
    KIND = "kind"


class ClaimStatus(StrEnum):
    PENDING = "pending"  # the admin hasn't answered
    KEPT = "kept"  # what is stored stays: a report that says it again doesn't ask
    ACCEPTED = "accepted"


class SecurityKind(StrEnum):
    ETF = "etf"
    MUTUAL_FUND = "mutual_fund"
    MONEY_MARKET = "money_market"
    STOCK = "stock"
    BOND = "bond"  # a single bond (government or corporate), held directly: not a bond fund
    CRYPTO = "crypto"
    CASH = "cash"


class AssetClass(StrEnum):
    """What a holding is made of, for the allocation (see "Classification"). `UNCLASSIFIED` is
    unknown, never a guess; a designated (guaranteed) bond is `BONDS` with a flag."""

    STOCKS = "stocks"
    BONDS = "bonds"
    MONEY_MARKET = "money_market"
    CASH = "cash"
    CRYPTO = "crypto"
    COMMODITIES = "commodities"
    REAL_ESTATE = "real_estate"
    UNCLASSIFIED = "unclassified"


class Region(StrEnum):
    ISRAEL = "israel"
    NORTH_AMERICA = "north_america"
    EUROPE = "europe"
    ASIA_PACIFIC = "asia_pacific"
    EMERGING = "emerging"
    GLOBAL = "global"
    ABROAD = "abroad"  # foreign, region not given
    NONE = "none"  # cash, crypto, commodities: no region
    UNCLASSIFIED = "unclassified"


class Style(StrEnum):
    BROAD = "broad"
    SECTOR = "sector"
    SIZE = "size"
    SINGLE_STOCK = "single_stock"
    GOVERNMENT = "government"
    CORPORATE = "corporate"
    MIXED_BONDS = "mixed_bonds"
    LEVERAGED = "leveraged"
    NONE = "none"
    UNCLASSIFIED = "unclassified"


class ReportKind(StrEnum):
    TRANSACTIONS = "transactions"
    HOLDINGS = "holdings"


class ImportStatus(StrEnum):
    # An uploaded file waiting for the import worker, then being read by it (old#502); a file it
    # couldn't read is `failed`, with its reason, until the user dismisses it.
    QUEUED = "queued"
    PROCESSING = "processing"
    FAILED = "failed"
    STAGED = "staged"
    COMMITTED = "committed"
    DISCARDED = "discarded"


class TransferOutcome(StrEnum):
    """What happened to units that left an account with no arrival in any other: the portfolio's
    answer, which only stops the question (the out row stays a flow at market value)."""

    SOLD = "sold"  # sold, and the money left the portfolio
    GIVEN = "given"  # given to someone else
    ELSEWHERE = "elsewhere"  # moved to an account of the portfolio's that isn't in tik
    NOT_A_TRANSFER = "not_a_transfer"  # a cash out the user said wasn't moved to their account


class TransactionType(StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    CASH_DEPOSIT = "CASH_DEPOSIT"
    CASH_WITHDRAWAL = "CASH_WITHDRAWAL"
    SECURITY_TRANSFER_IN = "SECURITY_TRANSFER_IN"
    SECURITY_TRANSFER_OUT = "SECURITY_TRANSFER_OUT"
    DIVIDEND = "DIVIDEND"
    INTEREST = "INTEREST"
    STAKING_REWARD = "STAKING_REWARD"
    FEE_MGMT = "FEE_MGMT"
    FEE_ACCOUNT = "FEE_ACCOUNT"
    FEE_CUSTODY = "FEE_CUSTODY"
    FEE_OTHER = "FEE_OTHER"
    TAX = "TAX"
    TAX_REFUND = "TAX_REFUND"
    CRYPTO_BUY = "CRYPTO_BUY"
    INTERNAL_TRANSFER = "INTERNAL_TRANSFER"  # units moved inside the account (wallets, an exchange)
    FX_CONVERSION = "FX_CONVERSION"  # one currency's cash for another's, inside the account
    FUND_RETURN = "FUND_RETURN"  # a fund's credited gain or loss (pension: no units, no prices)
    INSURANCE = "INSURANCE"  # a pension's insurance premium: money leaving to pay for cover
    UNKNOWN = "UNKNOWN"


class MappingCondition(StrEnum):
    """Extra row-level condition on an action mapping, beyond action and description."""

    ANY = "any"
    AMOUNT_POSITIVE = "amount_positive"
    AMOUNT_NEGATIVE = "amount_negative"
    HAS_SECURITY = "has_security"
    NO_SECURITY = "no_security"


class CashSource(StrEnum):
    REPORTED = "reported"
    DERIVED = "derived"
    MANUAL = "manual"


class PriceSource(StrEnum):
    YFINANCE = "yfinance"
    FUNDER = "funder"  # Israeli mutual funds, read from funder.co.il fund pages
    GSHEET = "gsheet"
    HOLDINGS_REPORT = "holdings_report"
    TRANSACTION = "transaction"  # approximate: a nearby trade's price
    MANUAL = "manual"
    OTHER_LISTING = "other_listing"  # the same fund listed abroad, converted (checked to track)
    MAYA_FILE = "maya_file"  # a fund's price history downloaded by hand from Maya (TASE)
    TASE_FILE = "tase_file"  # a bond's closing prices downloaded by hand from TASE's site


class SplitSource(StrEnum):
    YFINANCE = "yfinance"
    MANUAL = "manual"


class FxSource(StrEnum):
    BOI = "boi"
    YFINANCE = "yfinance"
    MANUAL = "manual"


class NotificationKind(StrEnum):
    """What a user may be told on a device, each with a switch (old#357, old#360; `tik.notify`)."""

    # These three are told together, as one summary in the morning.
    REPORT_DUE = "report_due"
    QUESTIONS = "questions"
    FILES_WAITING = "files_waiting"
    INVITATIONS = "invitations"
    APPROVALS = "approvals"  # admins only, as the next
    UPDATES_FAILING = "updates_failing"


class JobKind(StrEnum):
    MARKETDATA_REFRESH = "marketdata_refresh"
    REBUILD = "rebuild"
    FETCH_KRAKEN = "fetch_kraken"
    FETCH_IBKR = "fetch_ibkr"
    IMPORT_QUEUE = "import_queue"  # the worker that reads uploaded files (old#502)


class JobStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class FetchStatus(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    ERROR = "error"


class ProposalStatus(StrEnum):
    """Where an answer that an assistant proposed stands (docs/plan/21, "Proposed answers")."""

    WAITING = "waiting"
    APPROVED = "approved"
    DECLINED = "declined"
    ENDED = "ended"  # its question was answered otherwise, changed or went away, or 30 days passed


class SentKind(StrEnum):
    """What an original file that an assistant sent is (`tik.sent_files`)."""

    REPORT = "report"  # waits as an import
    PRICES = "prices"  # these wait on their own row, as no import is made of them
    SALES = "sales"


class SentStatus(StrEnum):
    """Where one stands. Of a report only that it arrived: its import says the rest."""

    ADDRESS = "address"  # only an address was given: no file yet
    WAITING = "waiting"
    SAVED = "saved"
    DECLINED = "declined"
    ENDED = "ended"  # nobody answered for 30 days
    REFUSED = "refused"  # not a file tik takes this way: nothing of it was kept


class AccountSetting(StrEnum):
    """What an assistant may change of an account at once (#309; `tik.account_changes`)."""

    NAME = "name"
    EXPECTED_REPORT = "expected_report"


class SuggestionField(StrEnum):
    """A shared fact of a security that a person may suggest (#308; `tik.shared_facts`)."""

    TICKER = "ticker"
    CURRENCY = "currency"
    PRICE = "price"  # on a day
    SPLIT = "split"
    FEE = "fee"
    EQUITY = "equity"
    FX = "fx"
    BONDS = "bonds"
    ASSET_CLASS = "asset_class"
    REGION = "region"
    STYLE = "style"
    MANAGER = "manager"
    # The ticker question's other answers (#492). Read, and not sent before the next release.
    KIND = "kind"  # that it is a bond
    NO_TICKER = "no_ticker"


class SuggestionStatus(StrEnum):
    """Where a suggestion stands for the admin. What its senders see is `suggestions.Seen`."""

    WAITING = "waiting"
    ACCEPTED = "accepted"
    DECLINED = "declined"


class FeedbackStatus(StrEnum):
    """Where a feedback item or a logged error stands: open, fixed (with its PR), or won't fix
    (with a reason)."""

    OPEN = "open"
    DONE = "done"
    WONT_FIX = "wont_fix"


class ErrorKind(StrEnum):
    """What went wrong, in terms a user can be told (docs/plan/19-feedback-and-error-log.md)."""

    IMPORT_READ = "import_read"  # a file couldn't be detected or read
    IMPORT_PARSE = "import_parse"
    IMPORT_COMMIT = "import_commit"
    SERVER_ERROR = "server_error"  # an unexpected 500
    REBUILD_FAILED = "rebuild_failed"
    FETCH_FAILED = "fetch_failed"
    PRICE_FILE_FAILED = "price_file_failed"
    CLIENT_CRASH = "client_crash"  # a screen failed to render (type and component path only)
