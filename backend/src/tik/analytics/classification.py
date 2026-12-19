"""What a holding is made of and where: asset class, region, style and manager.

See docs/plan/10-analytics.md, "Classification" (old#126). Derived at read time from the committed
catalogs (`fund_catalog.json`, `tickers.json`) and the security's kind, never from a name; the
user's own tag (`SecurityClassification`) wins per dimension. The mappings from the catalog's
strings are explicit tables, and a test walks every distinct string in the committed catalog, so a
rebuild with a new string fails loudly instead of landing in the wrong class.

`Classifier.of` takes plain values (security id, the holding's value in the scope's currency, the
account's kind and institution, the day) and returns a `HoldingClass`: the value split into
parts (exact Decimal money that adds up to the value, with a negative `leverage` part when a
fund's parts exceed 100%), a region, a style, a manager and what concentration it counts toward.
The aggregation functions at the end are pure functions over those.

Defaults by holding: a TASE share is stocks, Israel, single stock; an IBKR stock's region comes
from its ISIN's country (an ISIN is the security's own, else the one the portfolio's import records
state, `FundFacts.isin`); a fund in the fund catalog is looked through (`FundFacts.split`) with its
region and style from the catalog's classification; a money market fund is money market as a
whole; a fund bought abroad (no catalog entry by number) takes the classification of the one
Foreign ETFs entry with its ISIN, else Yahoo's asset mix (stocks, bonds, cash; an estimate, no
region or style), else is unclassified, as is a pension or gemel balance; a coin is
crypto; cash is cash; a loan (negative cash) is not exposure and has no class.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, localcontext
from enum import Enum, StrEnum
from typing import Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics import pension_mix
from tik.analytics.fund_metadata import FUND_KINDS, FundFacts
from tik.db.enums import (
    BALANCE_ACCOUNTS,
    IRA_ACCOUNTS,
    AssetClass,
    Institution,
    Region,
    SecurityKind,
    Style,
)
from tik.db.models import Account, HoldingsSnapshot, Security, SecurityClassification, Transaction
from tik.marketdata import catalog, fund_catalog
from tik.marketdata.fund_catalog import FundEntry
from tik.marketdata.tase import tase_number
from tik.text import normalize_text

ZERO = Decimal(0)
HUNDRED = Decimal(100)
LEVERAGE: Final = "leverage"
Part = AssetClass | Literal["leverage"]

CLASS_ORDER: tuple[Part, ...] = (*AssetClass, LEVERAGE)
OVER_SHARE = Decimal("0.25")  # a line above this share of the exposure is flagged
LINES = 10

# --- the catalog's strings (case-folded, `normalize_text`ed) ---


class UnmappedClassification(KeyError):
    """A string of the fund catalog that no table below covers: add it to a table or to the
    explicit unclassified set."""


def _n(text: str | None) -> str:
    return normalize_text(text or "").casefold()


# Strings that stay unclassified on purpose (mutual fund majors, ETF classifications).
UNCLASSIFIED_MAJORS = frozenset(
    {"flexible", "for foreign residents only", "fund of funds", "other", "leveraged and strategic"}
)
UNCLASSIFIED_ETF = frozenset({"", "closed fund - hitech fund", "other"})
# "Leveraged and Strategic" mains: leveraged ones get the leveraged style.
LEVERAGED_MAINS = frozenset({"leveraged, high-risk", "leveraged, other"})
STRATEGIC_MAINS = frozenset({"strategic (not leveraged)"})

ISRAELI_BOND_MAJORS = frozenset(
    {
        "israeli bonds - general",
        "israeli bonds - government bonds",
        "israeli bonds - corporate and convertibles",
        "israeli composite bonds",
    }
)
ISRAELI_SHARES_MAIN_STYLE: dict[str, Style] = {
    "stocks by market cap": Style.SIZE,
    "stocks by sector": Style.SECTOR,
    "stocks by sectors": Style.SECTOR,
    "stocks, general": Style.BROAD,
    "stocks in israel, composite": Style.BROAD,
}
# "Stocks by Market Cap" secondaries that are diversified (the others are a size bet).
BROAD_MARKET_CAPS = frozenset({"all cap stocks", "mid & large cap stocks"})
MONEY_MARKET_MAIN_REGION: dict[str, Region] = {
    "non-linked money market": Region.ISRAEL,
    "renewing money market": Region.ISRAEL,
    "fx money market with corporate": Region.ABROAD,
}
# Mutual funds' "Foreign Shares" mains: (region, style); a region of None is read from the
# secondary (GEOGRAPHY).
FOREIGN_SHARES_MAIN: dict[str, tuple[Region | None, Style]] = {
    "fx geographical stocks": (None, Style.BROAD),
    "fx-hedged geographical stocks": (None, Style.BROAD),
    "geographical stocks": (None, Style.BROAD),
    "fx stocks by sector abroad": (Region.ABROAD, Style.SECTOR),
    "fx-hedged stocks by sector abroad": (Region.ABROAD, Style.SECTOR),
    "stocks by sectors - foreign": (Region.ABROAD, Style.SECTOR),
    "fx global stocks": (Region.GLOBAL, Style.BROAD),
    "fx hedged global stocks": (Region.GLOBAL, Style.BROAD),
    "foreign stocks - general": (Region.GLOBAL, Style.BROAD),
    "stocks abroad, composite": (Region.ABROAD, Style.BROAD),
}
GEOGRAPHY: dict[str, Region] = {
    "america - developed markets": Region.NORTH_AMERICA,
    "america - general": Region.NORTH_AMERICA,
    "us fx": Region.NORTH_AMERICA,
    "us fx-hedged": Region.NORTH_AMERICA,
    "europe - developed markets": Region.EUROPE,
    "europe - general": Region.EUROPE,
    "asia and pacific - general": Region.ASIA_PACIFIC,
    "asia and pacific - developed markets": Region.ASIA_PACIFIC,
    "asia and the pacific - emerging markets": Region.EMERGING,
    "global - emerging markets": Region.EMERGING,
    "global - developed markets": Region.GLOBAL,
    "global - general": Region.GLOBAL,
    "fx geographical stocks - other": Region.ABROAD,
}
# Mutual funds' "Foreign Stocks - General" secondaries.
GENERAL_ABROAD_SECONDARY = frozenset(
    {"stocks general abroad - fx", "stocks general abroad - fx-hedged",
     "stocks general abroad - nominal fx"}
)  # fmt: skip
# TASE ETFs' classification, by prefix, first match: (region, style).
ETF_PREFIXES: tuple[tuple[str, Region, Style], ...] = (
    ("israeli shares - stocks by sector", Region.ISRAEL, Style.SECTOR),
    ("israeli shares - stocks, general", Region.ISRAEL, Style.BROAD),
    ("foreign shares - fx stocks by sector abroad", Region.ABROAD, Style.SECTOR),
    ("foreign shares - fx-hedged stocks by sector abroad", Region.ABROAD, Style.SECTOR),
    ("foreign shares - fx stocks, general abroad", Region.GLOBAL, Style.BROAD),
    ("foreign shares - fx-hedged stocks, general abroad", Region.GLOBAL, Style.BROAD),
    ("foreign shares - fx geographical stocks", Region.ABROAD, Style.BROAD),
    ("foreign shares - fx-hedged geographical stocks", Region.ABROAD, Style.BROAD),
    ("foreign shares - stocks abroad, composite", Region.ABROAD, Style.BROAD),
    ("commodities", Region.NONE, Style.NONE),
)
# Foreign ETFs' classification ("Foreign Shares-<main>-<secondary>"), by prefix.
FOREIGN_ETF_GEO_PREFIX = "foreign shares-fx geographical stocks-"
FOREIGN_ETF_PREFIXES: tuple[tuple[str, Region, Style], ...] = (
    ("foreign shares-fx stocks by sector abroad-", Region.ABROAD, Style.SECTOR),
    ("foreign shares-fx global stocks", Region.GLOBAL, Style.BROAD),
)


def _bond_style(text: str) -> Style:
    if "government" in text:
        return Style.GOVERNMENT
    if "corporate" in text:
        return Style.CORPORATE
    return Style.MIXED_BONDS


def _mutual_dims(entry: FundEntry) -> tuple[Region, Style]:
    major, main, secondary = _n(entry.class_major), _n(entry.class_main), _n(entry.class_secondary)
    if major in UNCLASSIFIED_MAJORS:
        if major == "leveraged and strategic":
            if main in LEVERAGED_MAINS:
                return Region.UNCLASSIFIED, Style.LEVERAGED
            if main not in STRATEGIC_MAINS:
                raise UnmappedClassification(main)
        return Region.UNCLASSIFIED, Style.UNCLASSIFIED
    if major in ISRAELI_BOND_MAJORS:
        return Region.ISRAEL, _bond_style(f"{major} {main}")
    if major == "foreign bonds":
        return Region.ABROAD, _bond_style(f"{major} {main}")
    if major == "israeli shares":
        if main not in ISRAELI_SHARES_MAIN_STYLE:
            raise UnmappedClassification(main)
        if main == "stocks by market cap" and secondary in BROAD_MARKET_CAPS:
            return Region.ISRAEL, Style.BROAD  # all caps or mid and large: diversified
        return Region.ISRAEL, ISRAELI_SHARES_MAIN_STYLE[main]
    if major == "foreign shares":
        if main not in FOREIGN_SHARES_MAIN:
            raise UnmappedClassification(main)
        region, style = FOREIGN_SHARES_MAIN[main]
        if main == "foreign stocks - general" and secondary not in GENERAL_ABROAD_SECONDARY:
            raise UnmappedClassification(secondary)
        if region is None:
            if secondary not in GEOGRAPHY:
                raise UnmappedClassification(secondary)
            region = GEOGRAPHY[secondary]
        return region, style
    if major == "money market fund":
        if main not in MONEY_MARKET_MAIN_REGION:
            raise UnmappedClassification(main)
        return MONEY_MARKET_MAIN_REGION[main], Style.NONE
    if major in ("commodities", "digital assets"):
        return Region.NONE, Style.NONE
    raise UnmappedClassification(major)


def _etf_dims(entry: FundEntry) -> tuple[Region, Style]:
    cls = _n(entry.classification)
    if cls in UNCLASSIFIED_ETF:
        return Region.UNCLASSIFIED, Style.UNCLASSIFIED
    if cls.startswith("leveraged - "):
        region = Region.UNCLASSIFIED
        if "stocks abroad" in cls:
            region = Region.ABROAD
        elif "in israel" in cls:
            region = Region.ISRAEL
        return region, Style.LEVERAGED
    for prefix, region, style in ETF_PREFIXES:
        if cls.startswith(prefix):
            return region, style
    if cls.startswith(("israeli bonds", "israeli composite bonds")):
        return Region.ISRAEL, _bond_style(cls)
    if cls.startswith("foreign bonds"):
        return Region.ABROAD, _bond_style(cls)
    raise UnmappedClassification(cls)


def _foreign_etf_dims(entry: FundEntry) -> tuple[Region, Style]:
    cls = _n(entry.classification)
    if cls.startswith(FOREIGN_ETF_GEO_PREFIX):
        geo = cls.removeprefix(FOREIGN_ETF_GEO_PREFIX)
        if geo not in GEOGRAPHY:
            raise UnmappedClassification(geo)
        return GEOGRAPHY[geo], Style.BROAD
    for prefix, region, style in FOREIGN_ETF_PREFIXES:
        if cls.startswith(prefix):
            return region, style
    if cls.startswith("foreign bonds-"):
        return Region.ABROAD, _bond_style(cls)
    raise UnmappedClassification(cls)


def catalog_dims(entry: FundEntry) -> tuple[Region, Style]:
    """A catalog entry's region and style by the explicit tables; raises `UnmappedClassification`
    for a string no table covers."""
    if entry.kind == fund_catalog.MUTUAL_FUND:
        return _mutual_dims(entry)
    if entry.kind == fund_catalog.FOREIGN_ETF:
        return _foreign_etf_dims(entry)
    return _etf_dims(entry)


def is_unclassified_entry(entry: FundEntry) -> bool:
    """True when the catalog's string is one of the explicit unclassified ones."""
    if entry.kind == fund_catalog.MUTUAL_FUND:
        return _n(entry.class_major) in UNCLASSIFIED_MAJORS
    cls = _n(entry.classification)
    return cls in UNCLASSIFIED_ETF or cls.startswith("leveraged - ")


# --- IBKR stocks' region from the ISIN's country ---

ISIN_REGIONS: dict[str, Region] = {
    **dict.fromkeys(("US", "CA"), Region.NORTH_AMERICA),
    "IL": Region.ISRAEL,
    **dict.fromkeys(
        ("GB", "DE", "FR", "NL", "IE", "CH", "ES", "IT", "SE", "DK", "NO", "FI", "BE", "AT", "LU"),
        Region.EUROPE,
    ),
    **dict.fromkeys(("JP", "AU", "HK", "SG", "KR", "NZ"), Region.ASIA_PACIFIC),
    **dict.fromkeys(("CN", "IN", "BR", "TW", "MX", "ZA"), Region.EMERGING),
}


def isin_region(isin: str | None) -> Region:
    """The region of a stock's ISIN country; abroad for a country the table doesn't list,
    unclassified without an ISIN."""
    if not isin or len(isin) < 2 or not isin[:2].isalpha():
        return Region.UNCLASSIFIED
    return ISIN_REGIONS.get(isin[:2].upper(), Region.ABROAD)


# --- managers ---

# TASE ETFs' ticker prefix -> the manager's name in the fund catalog (only where certain); any
# other prefix (TCH, MTF) is shown as it is.
ETF_MANAGER_ALIASES: dict[str, str] = {
    "HRL": "HAREL",
    "IBI": "I.B.I",
    "IBITEC": "I.B.I",
    "YELN": "YALIN LAPIDOT",
    "ANLT": "ANALYST",
    "KSM": "KSM",
    "MORE": "MORE",
}
_PREFIX = re.compile(r"[A-Za-z]+")


class ManagerKind(StrEnum):
    MANAGER = "manager"
    DIRECT = "direct"  # a share held directly: its own issuer
    INSTITUTION = "institution"  # a pension or gemel balance: the account's institution
    NONE = "none"  # cash, crypto
    UNCLASSIFIED = "unclassified"


@dataclass(frozen=True)
class ManagerKey:
    kind: ManagerKind
    name: str | None = None  # as the source wrote it; the first one seen names a group
    institution: Institution | None = None
    security_id: int | None = None  # a direct holding: its own security

    @property
    def key(self) -> str:
        """What groups managers: the same name in any case or spacing is one manager; each
        direct holding is its own group (its issuer), like in concentration."""
        if self.kind is ManagerKind.DIRECT and self.security_id is not None:
            return f"direct:{self.security_id}"
        if self.kind is ManagerKind.MANAGER:
            return "manager:" + _n(self.name)
        if self.kind is ManagerKind.INSTITUTION:
            return "institution:" + (self.institution.value if self.institution else "")
        return self.kind.value


def manager_key(name: str) -> ManagerKey:
    return ManagerKey(ManagerKind.MANAGER, name.strip())


def etf_manager(number: str | None) -> ManagerKey | None:
    """A TASE ETF's manager from the ticker catalog's symbol prefix (`KSM-F247.TA` -> KSM)."""
    ticker = catalog.catalog().get((number or "").lstrip("0"))
    match = _PREFIX.match(ticker) if ticker else None
    if match is None:
        return None
    prefix = match.group(0).upper()
    return manager_key(ETF_MANAGER_ALIASES.get(prefix, prefix))


# --- a security's classification ---


class Source(StrEnum):
    MANUAL = "manual"
    LOOK_THROUGH = "look_through"
    CATALOG = "catalog"
    KIND = "kind"
    NONE = "none"


@dataclass(frozen=True)
class Resolved:
    """A security's classification, before it is applied to a value. `classes` are percent
    points of the value (a negative `leverage` part when the fund's parts exceed 100)."""

    kind: SecurityKind | None  # None: cash held without a security
    classes: dict[Part, Decimal]
    region: Region
    style: Style
    manager: ManagerKey
    guaranteed: bool
    class_source: Source
    region_source: Source
    style_source: Source
    manager_source: Source
    estimated: bool
    as_of: date | None
    guaranteed_pct: Decimal | None = None  # a part of the bonds that is guaranteed (a track's)

    @property
    def asset_class(self) -> AssetClass:
        """The class with the largest part (unclassified when there is none)."""
        best: AssetClass = AssetClass.UNCLASSIFIED
        top = ZERO
        for c, p in self.classes.items():
            if isinstance(c, AssetClass) and p > top:
                best, top = c, p
        return best


@dataclass(frozen=True)
class HoldingClass:
    """A holding's value split into parts that add up to the value."""

    security_id: int | None
    kind: SecurityKind | None
    balance: bool  # cash in a pension or gemel balance account
    value: Decimal
    parts: dict[Part, Decimal]
    region: Region
    style: Style
    manager: ManagerKey
    guaranteed_value: Decimal
    class_source: Source
    estimated: bool
    as_of: date | None
    manual: bool  # any dimension comes from the user's tag
    property_account: int | None = None  # a property: the account it is


def _unresolved(kind: SecurityKind | None, manager: ManagerKey | None = None) -> Resolved:
    return Resolved(kind, {AssetClass.UNCLASSIFIED: HUNDRED}, Region.UNCLASSIFIED,
                    Style.UNCLASSIFIED, manager or ManagerKey(ManagerKind.UNCLASSIFIED), False,
                    Source.NONE, Source.NONE, Source.NONE, Source.NONE, False, None)  # fmt: skip


def _whole(kind: SecurityKind | None, cls: AssetClass, region: Region, style: Style,
           manager: ManagerKey) -> Resolved:  # fmt: skip
    k = Source.KIND
    return Resolved(kind, {cls: HUNDRED}, region, style, manager, False, k, k, k, k, False, None)


PROPERTY_REGIONS = {"IL": Region.ISRAEL, "US": Region.NORTH_AMERICA}


class Classifier:
    """Per security, loaded once on first use. One per request or report."""

    def __init__(self, session: Session, facts: FundFacts | None = None) -> None:
        self.session = session
        self.facts = facts or FundFacts(session)
        self._securities: dict[int, Security | None] = {}
        self._manual: dict[int, SecurityClassification] | None = None
        self._mixes: dict[int, dict[date, pension_mix.Lines]] = {}

    def track_mix(self, track_id: int, day: date) -> pension_mix.TrackMix | None:
        """The linked track's usable asset mix for `day` (its latest usable month on or before it,
        else the earliest usable after), None without one."""
        if track_id not in self._mixes:
            self._mixes[track_id] = pension_mix.load_mixes(self.session, track_id)
        return pension_mix.usable_on(self._mixes[track_id], day)

    def track_class(self, mix: pension_mix.TrackMix, institution: Institution | None) -> Resolved:
        """A pension balance looked through by its track's mix: the classes as the mix splits
        them, always an estimate; region and style are not in the mix, the manager is the
        institution."""
        classes: dict[Part, Decimal] = {}
        for cls, pct in mix.classes.items():
            classes[cls] = pct
        if mix.leverage != 0:
            classes[LEVERAGE] = mix.leverage
        base = self.cash_class(True, institution)
        look = Source.LOOK_THROUGH
        return Resolved(None, classes, Region.UNCLASSIFIED, Style.UNCLASSIFIED, base.manager,
                        mix.designated > 0, look, Source.NONE, Source.NONE, Source.NONE, True,
                        mix.month, mix.designated)  # fmt: skip

    def _security(self, security_id: int) -> Security | None:
        if security_id not in self._securities:
            self._securities[security_id] = self.session.get(Security, security_id)
        return self._securities[security_id]

    def manual(self, security_id: int) -> SecurityClassification | None:
        if self._manual is None:
            self._manual = {
                r.security_id: r for r in self.session.scalars(select(SecurityClassification))
            }
        return self._manual.get(security_id)

    def manual_stock_figure(self, security_id: int) -> Decimal | _NotSet | None:
        """`manual_stock_figure` from the tags this classifier already loaded."""
        return _figure_of_tag(self.manual(security_id))  # no query: None means no tag

    def derived(self, security_id: int, day: date) -> Resolved:
        """The classification without the user's tag."""
        sec = self._security(security_id)
        if sec is None:
            return _unresolved(None)
        kind = sec.kind
        if kind is SecurityKind.CASH:
            return self.cash_class(False)
        if kind is SecurityKind.CRYPTO:
            return _whole(kind, AssetClass.CRYPTO, Region.NONE, Style.NONE,
                          ManagerKey(ManagerKind.NONE))  # fmt: skip
        if kind is SecurityKind.STOCK:
            region = Region.ISRAEL if tase_number(sec) else isin_region(self.facts.isin(sec))
            return _whole(kind, AssetClass.STOCKS, region, Style.SINGLE_STOCK,
                          ManagerKey(ManagerKind.DIRECT, sec.name, None, sec.id))  # fmt: skip
        if kind is SecurityKind.BOND:  # held directly: its class by kind, government or
            # corporate (the style) only from a catalog, never guessed. Its ISIN says where it
            # is from; without one, a shekel bond with a number is Israeli. A foreign bond's
            # number may be the broker's own (Otsar, old#564), so it never says Israel by itself.
            if isin := self.facts.isin(sec):
                region = isin_region(isin)
            elif tase_number(sec):
                region = Region.ISRAEL
            else:
                region = Region.UNCLASSIFIED
            k = Source.KIND
            return Resolved(kind, {AssetClass.BONDS: HUNDRED}, region, Style.UNCLASSIFIED,
                            ManagerKey(ManagerKind.DIRECT, sec.name, None, sec.id), False,
                            k, k, Source.NONE, k, False, None)  # fmt: skip
        if kind in FUND_KINDS:
            return self._fund(sec, day)
        return _unresolved(kind)

    @staticmethod
    def cash_class(balance: bool, institution: Institution | None = None) -> Resolved:
        """Cash: its own class; in a pension or gemel balance account: unclassified, with the
        account's institution as its manager."""
        if balance:
            manager = (ManagerKey(ManagerKind.INSTITUTION, None, institution)
                       if institution else ManagerKey(ManagerKind.UNCLASSIFIED))  # fmt: skip
            return _unresolved(None, manager)
        return _whole(None, AssetClass.CASH, Region.NONE, Style.NONE, ManagerKey(ManagerKind.NONE))

    @staticmethod
    def property_class(account_id: int, value: Decimal, country: str) -> HoldingClass:
        """A property: real estate in its country, with nobody managing it as a fund is."""
        k = Source.KIND
        return HoldingClass(
            None, None, False, value, {AssetClass.REAL_ESTATE: value},
            PROPERTY_REGIONS.get(country, Region.UNCLASSIFIED), Style.NONE,
            ManagerKey(ManagerKind.NONE), ZERO, k, False, None, False, account_id,
        )  # fmt: skip

    def _fund(self, sec: Security, day: date) -> Resolved:
        entry = self.facts.class_entry(sec.id)  # by number, else a Foreign ETFs entry's ISIN
        if entry is None and sec.kind is SecurityKind.MONEY_MARKET:  # a kind someone set
            return _whole(sec.kind, AssetClass.MONEY_MARKET, Region.UNCLASSIFIED, Style.NONE,
                          ManagerKey(ManagerKind.UNCLASSIFIED))  # fmt: skip
        region, style = Region.UNCLASSIFIED, Style.UNCLASSIFIED
        manager = ManagerKey(ManagerKind.UNCLASSIFIED)
        if entry is not None:
            with suppress(UnmappedClassification):  # the coverage test fails first; no guess
                region, style = catalog_dims(entry)
            if entry.manager:
                manager = manager_key(entry.manager)
            else:
                manager = etf_manager(entry.number) or manager
        c = Source.CATALOG if entry is not None else Source.NONE
        if sec.kind is SecurityKind.MONEY_MARKET:  # decided: the whole value, no look-through
            as_of = fund_catalog.entry_date(entry) if entry else None
            return Resolved(sec.kind, {AssetClass.MONEY_MARKET: HUNDRED}, region, style, manager,
                            False, c, c, c, c, False, as_of)  # fmt: skip
        split = self.facts.split(sec.id, day)
        if split is None:
            return Resolved(sec.kind, {AssetClass.UNCLASSIFIED: HUNDRED}, region, style, manager,
                            False, Source.NONE, c, c, c, False, None)  # fmt: skip
        pcts = {
            AssetClass.STOCKS: split.stocks, AssetClass.BONDS: split.bonds,
            AssetClass.MONEY_MARKET: split.money_market, AssetClass.COMMODITIES: split.commodities,
            AssetClass.CRYPTO: split.crypto, AssetClass.UNCLASSIFIED: split.unclassified,
        }  # fmt: skip
        classes: dict[Part, Decimal] = {k: p for k, p in pcts.items() if p != 0}
        total = sum(classes.values(), ZERO)
        if total > HUNDRED:
            classes[LEVERAGE] = HUNDRED - total
        return Resolved(sec.kind, classes, region, style, manager, False, Source.LOOK_THROUGH,
                        c, c, c, split.estimated, split.as_of)  # fmt: skip

    def effective(self, security_id: int, day: date) -> Resolved:
        """The classification with the user's tag applied, dimension by dimension."""
        base = self.derived(security_id, day)
        row = self.manual(security_id)
        if row is None:
            return base
        classes, class_source = base.classes, base.class_source
        estimated, as_of = base.estimated, base.as_of
        if row.asset_class is not None:
            classes, class_source = {row.asset_class: HUNDRED}, Source.MANUAL
            estimated, as_of = False, None
        manager, manager_source = base.manager, base.manager_source
        if row.manager:
            manager, manager_source = manager_key(row.manager), Source.MANUAL
        return Resolved(
            base.kind, classes,
            row.region if row.region is not None else base.region,
            row.style if row.style is not None else base.style,
            manager, row.guaranteed, class_source,
            Source.MANUAL if row.region is not None else base.region_source,
            Source.MANUAL if row.style is not None else base.style_source,
            manager_source, estimated, as_of,
        )  # fmt: skip

    def of(
        self,
        security_id: int | None,
        value: Decimal,
        fund_balance: bool,
        day: date,
        institution: Institution | None = None,
        track_id: int | None = None,
    ) -> HoldingClass | None:
        """A holding's classification; None for a loan (negative cash), which is not exposure.
        `security_id` None is cash in the account; `fund_balance` says it is a managed fund's
        balance (`fund_balance_accounts`), not cash, and `institution` whose; `track_id` is the
        track the account is linked to, whose asset mix the balance is looked through by."""
        balance = security_id is None and fund_balance
        if security_id is None:
            res = self.cash_class(balance, institution)
            mix = self.track_mix(track_id, day) if balance and track_id is not None else None
            if mix is not None:
                res = self.track_class(mix, institution)
        else:
            res = self.effective(security_id, day)
        if security_id is None and value < 0:  # a loan: `Allocation.is_loan`
            return None
        return HoldingClass(
            security_id=security_id,
            kind=res.kind,
            balance=balance,
            value=value,
            parts=split_value(value, res.classes),
            region=res.region,
            style=res.style,
            manager=res.manager,
            guaranteed_value=guaranteed_value(value, res),
            class_source=res.class_source,
            estimated=res.estimated,
            as_of=res.as_of,
            manual=Source.MANUAL in (res.class_source, res.region_source, res.style_source,
                                     res.manager_source),
        )  # fmt: skip


def split_value(value: Decimal, classes: dict[Part, Decimal]) -> dict[Part, Decimal]:
    """The value split by percent points, in exact Decimal and adding up to the value: the
    leverage part (negative) is what the other parts exceed it by; any rounding goes to it, or to
    the largest part."""
    with localcontext() as ctx:
        ctx.prec = 60
        parts = {c: value * p / HUNDRED for c, p in classes.items() if p != 0}
        diff = value - sum(parts.values(), ZERO)
    if diff != 0 and parts:
        target = LEVERAGE if LEVERAGE in parts else max(parts, key=lambda c: abs(parts[c]))
        parts[target] += diff
    return parts


def guaranteed_value(value: Decimal, res: Resolved) -> Decimal:
    """The part of the value that is a designated (guaranteed) bond: the bonds part of a
    holding flagged so."""
    if res.guaranteed_pct is not None:  # a track's designated bonds, a part of its bonds
        with localcontext() as ctx:
            ctx.prec = 60
            return value * res.guaranteed_pct / HUNDRED
    if not res.guaranteed:
        return ZERO
    pct = res.classes.get(AssetClass.BONDS, ZERO)
    return split_value(value, {AssetClass.BONDS: pct}).get(AssetClass.BONDS, ZERO)


def fund_balance_accounts(session: Session, accounts: Iterable[Account]) -> set[int]:
    """The ids of the accounts whose cash is a managed fund's balance: of a pension, gemel or
    hishtalmut kind (`BALANCE_ACCOUNTS`) that has never held a security (no transaction and no
    holdings row with one, on any day). An account of such a kind that holds or held a security
    is self-directed: a brokerage in all but tax, its cash is cash."""
    ids = [a.id for a in accounts if a.account_kind in BALANCE_ACCOUNTS]
    if not ids:
        return set()
    held: set[int] = set()
    for model in (Transaction, HoldingsSnapshot):
        held.update(
            session.scalars(
                select(model.account_id)
                .where(model.account_id.in_(ids), model.security_id.is_not(None))
                .distinct()
            )
        )
    return set(ids) - held


def ira_accounts(session: Session, accounts: Iterable[Account]) -> set[int]:
    """The ids of the accounts run as an IRA (the holder picks the securities): of a gemel,
    gemel lehashkaa or hishtalmut kind (`IRA_ACCOUNTS`) whose cash is not a managed fund's
    balance, so one that holds or held a security. Never a taxable account, which is
    self-directed by nature."""
    able = [a for a in accounts if a.account_kind in IRA_ACCOUNTS]
    return {a.id for a in able} - fund_balance_accounts(session, able)


# --- the stock share's manual figure ---


class _NotSet(Enum):
    NOT_SET = "not_set"


NOT_SET: Final = _NotSet.NOT_SET


def manual_stock_figure(
    session: Session, security_id: int, row: SecurityClassification | None = None
) -> Decimal | _NotSet | None:
    """What the user's class tag says of the stock share: 100 for stocks, 0 for any other class,
    None (unknown) for a tag that says unclassified, NOT_SET without a class tag (then the
    resolver's figure answers). `row` is the tag, when the caller has loaded it."""
    return _figure_of_tag(row or session.get(SecurityClassification, security_id))


def _figure_of_tag(row: SecurityClassification | None) -> Decimal | _NotSet | None:
    if row is None or row.asset_class is None:
        return NOT_SET
    if row.asset_class is AssetClass.UNCLASSIFIED:
        return None
    return HUNDRED if row.asset_class is AssetClass.STOCKS else ZERO


# --- concentration ---

DIVERSIFIED_STYLES = frozenset({Style.BROAD, Style.GOVERNMENT, Style.CORPORATE, Style.MIXED_BONDS})


class ConcentrationKind(StrEnum):
    SECURITY = "security"
    MANAGER = "manager"
    PROPERTY = "property"
    DIVERSIFIED = "diversified"
    CASH = "cash"


@dataclass(frozen=True)
class ConcentrationKey:
    kind: ConcentrationKind
    security_id: int | None = None
    manager: ManagerKey | None = None
    account_id: int | None = None  # a property's

    @property
    def key(self) -> str:
        if self.kind is ConcentrationKind.PROPERTY:
            return f"property:{self.account_id}"
        if self.kind is ConcentrationKind.SECURITY:
            return f"security:{self.security_id}"
        if self.kind is ConcentrationKind.MANAGER and self.manager is not None:
            return self.manager.key
        return self.kind.value


def concentration_key(h: HoldingClass) -> ConcentrationKey:
    """What a holding's value counts toward: a direct share, bond or coin, the security itself;
    a broad, government, corporate or mixed-bond fund, a money market fund and a pension or gemel
    balance, the diversified bucket; any other fund, its manager (the fund itself when it has
    none); a property, itself; cash, its own line, never flagged."""
    if h.property_account is not None:
        return ConcentrationKey(ConcentrationKind.PROPERTY, account_id=h.property_account)
    if h.security_id is None:
        return ConcentrationKey(
            ConcentrationKind.DIVERSIFIED if h.balance else ConcentrationKind.CASH
        )
    if h.kind is SecurityKind.CASH:
        return ConcentrationKey(ConcentrationKind.CASH)
    if h.kind in FUND_KINDS:
        whole = {c for c, v in h.parts.items() if v != 0}
        if h.style in DIVERSIFIED_STYLES or whole in (
            {AssetClass.MONEY_MARKET},
            {AssetClass.BONDS},
        ):
            return ConcentrationKey(ConcentrationKind.DIVERSIFIED)
        if h.manager.kind is ManagerKind.MANAGER:
            return ConcentrationKey(ConcentrationKind.MANAGER, None, h.manager)
    return ConcentrationKey(ConcentrationKind.SECURITY, h.security_id)


# --- aggregation: pure functions over classified holdings (loans already left out) ---


@dataclass(frozen=True)
class ClassSlice:
    key: str  # an AssetClass value or "leverage"
    value: Decimal
    share: Decimal | None
    estimated: bool
    guaranteed_value: Decimal
    guaranteed_share: Decimal | None = None  # of the exposure; None without a guaranteed value


@dataclass(frozen=True)
class Slice:
    key: str
    name: str | None
    value: Decimal
    share: Decimal | None
    security_id: int | None = None  # by manager: the security held directly


@dataclass(frozen=True)
class ConcentrationLine:
    key: str
    security_id: int | None
    manager: str | None
    value: Decimal
    share: Decimal | None
    account_id: int | None = None  # a property's


@dataclass(frozen=True)
class Concentration:
    lines: list[ConcentrationLine]  # the top 10, largest first
    diversified: Slice
    cash: Slice
    top5_share: Decimal | None
    top10_share: Decimal | None
    over: list[str]  # the keys of the lines above 25% of the exposure


@dataclass
class Aggregate:
    exposure: Decimal
    by_class: list[ClassSlice] = field(default_factory=list)
    by_region: list[Slice] = field(default_factory=list)
    by_style: list[Slice] = field(default_factory=list)
    by_manager: list[Slice] = field(default_factory=list)
    concentration: Concentration | None = None


def _share(value: Decimal, exposure: Decimal) -> Decimal | None:
    return value / exposure if exposure > 0 else None


def exposure_of(holdings: Iterable[HoldingClass]) -> Decimal:
    return sum((h.value for h in holdings), ZERO)


def by_class(holdings: list[HoldingClass]) -> list[ClassSlice]:
    """Value per class in the fixed order, non-zero only; the leverage line is negative."""
    exposure = exposure_of(holdings)
    value: dict[Part, Decimal] = defaultdict(Decimal)
    estimated: dict[Part, bool] = defaultdict(bool)
    guaranteed = ZERO
    for h in holdings:
        for c, v in h.parts.items():
            value[c] += v
            if h.estimated and v != 0:
                estimated[c] = True
        guaranteed += h.guaranteed_value
    return [
        ClassSlice(str(c), value[c], _share(value[c], exposure), estimated[c],
                   guaranteed if c == AssetClass.BONDS else ZERO,
                   _share(guaranteed, exposure) if c == AssetClass.BONDS and guaranteed else None)
        for c in CLASS_ORDER if value[c] != 0
    ]  # fmt: skip


def _slices(
    holdings: list[HoldingClass], group: Callable[[HoldingClass], tuple[str, str | None]]
) -> list[Slice]:
    exposure = exposure_of(holdings)
    value: dict[str, Decimal] = defaultdict(Decimal)
    names: dict[str, str | None] = {}
    for h in holdings:
        key, name = group(h)
        value[key] += h.value
        names.setdefault(key, name)
    ordered = sorted(value, key=lambda k: (-value[k], k))
    return [Slice(k, names[k], value[k], _share(value[k], exposure)) for k in ordered if value[k]]


def by_region(holdings: list[HoldingClass]) -> list[Slice]:
    return _slices(holdings, lambda h: (h.region.value, None))


def by_style(holdings: list[HoldingClass]) -> list[Slice]:
    return _slices(holdings, lambda h: (h.style.value, None))


def by_manager(holdings: list[HoldingClass]) -> list[Slice]:
    """Value per manager, the first raw name seen naming the group."""
    direct = {h.manager.key: h.manager.security_id for h in holdings}
    slices = _slices(holdings, lambda h: (h.manager.key, h.manager.name))
    return [replace(s, security_id=direct[s.key]) for s in slices]


def concentration(holdings: list[HoldingClass]) -> Concentration:
    exposure = exposure_of(holdings)
    value: dict[str, Decimal] = defaultdict(Decimal)
    first: dict[str, ConcentrationKey] = {}
    names: dict[str, str | None] = {}
    for h in holdings:
        ck = concentration_key(h)
        value[ck.key] += h.value
        first.setdefault(ck.key, ck)
        names.setdefault(ck.key, ck.manager.name if ck.manager else None)
    lines = [
        ConcentrationLine(
            k, first[k].security_id, names[k], v, _share(v, exposure), first[k].account_id
        )
        for k, v in value.items()
        if first[k].kind not in (ConcentrationKind.DIVERSIFIED, ConcentrationKind.CASH) and v > 0
    ]
    lines.sort(key=lambda ln: (-ln.value, ln.key))

    def top(n: int) -> Decimal | None:
        return _share(sum((ln.value for ln in lines[:n]), ZERO), exposure)

    def bucket(key: str) -> Slice:
        v = value.get(key, ZERO)
        return Slice(key, None, v, _share(v, exposure))

    return Concentration(
        lines=lines[:LINES],
        diversified=bucket(ConcentrationKind.DIVERSIFIED.value),
        cash=bucket(ConcentrationKind.CASH.value),
        top5_share=top(5),
        top10_share=top(10),
        over=[ln.key for ln in lines if ln.share is not None and ln.share > OVER_SHARE],
    )


def aggregate(holdings: list[HoldingClass]) -> Aggregate:
    return Aggregate(
        exposure_of(holdings), by_class(holdings), by_region(holdings), by_style(holdings),
        by_manager(holdings), concentration(holdings),
    )  # fmt: skip
