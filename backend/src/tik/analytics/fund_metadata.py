"""A fund's equity, FX and bond exposure and its yearly fee on a day, with where each came from.

See docs/plan/09-fund-metadata.md, "Fund metadata". Allocation's stock share and Costs' fund fees
use it (old#125). Unknown is None, never 0; nothing is decided from a security's name. Only fund
kinds (ETF, mutual fund, money market) get figures.

`Figure.as_of` is the manual row's `as_of`, the Funder row's date, the date of the Maya stretch's
last covered day (`date_to`), or the catalog's date for its kind (`tase_list`, `classification`,
`band`; for a fund that left TASE's lists, the last list that had it; a mutual fund's `tase_list`
fee is dated by its own `rates_as_of` where the list has it);
None where there is none (a manual row without a date, the kind default). A Funder figure may be
dated after the day asked for (the earliest-after rule): callers must not assume as_of <= day.

Equity, first figure wins: manual, Funder (latest row on or before the day, else the earliest
after it, null cells skipped, used as is), catalog classification (ETFs only), TASE share band
midpoint, kind default (money market 0). FX: manual, Funder, FX band midpoint. Bonds: manual,
then Funder (#280).
Leveraged and reverse funds get no estimate (only manual or Funder). A fund bought abroad (no
entry by number) takes the classification facts of the one Foreign ETFs entry with its ISIN (its
own, else the one the portfolio's import records state, `FundFacts.isin`)
(`class_entry`: equity, FX band, asset class; ISIN only, never a name; nothing else of the entry,
so fees, kind, prices and identity stay as for any fund bought abroad). Below that, for an ETF
with no entry at all, Yahoo's asset mix (`FundYahooMix`, old#261): stocks = its stockPosition, bonds
= bondPosition (a manual bond figure wins over it), cash to money market, the rest unclassified;
an estimate, the latest on or before
the day, else the earliest after it. Order of sources: manual, Funder, catalog by number, catalog
by ISIN, Yahoo, unknown. Fee (percent points a year):
manual (`ter_pct`, else `mgmt_fee_pct`), the Maya stretch covering the day (management + trustee,
both filled; mutual funds and money market), the catalog (mutual fund: management + trustee, both
known; ETF: management fee), and for an ETF with no catalog entry (bought abroad) Yahoo's expense
ratio (`FundFee`, source YAHOO, an estimate), below the manual entry. A foreign ETF listed on TASE
has no fee in TASE's file: the issuer's own figure where `fee_listings.json` has one (basis
`issuer`, not an estimate, dated), else Yahoo's expense ratio of the same ISIN's listing abroad
(`fee_listings`), the same way as above.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import AssetClass, FeeSource, SecurityKind
from tik.db.models import FundExposure, FundFee, FundMetadata, FundYahooMix, Security
from tik.marketdata import fee_listings, fund_catalog
from tik.marketdata.fund_catalog import FundEntry
from tik.marketdata.stated_isin import isin_of
from tik.marketdata.tase import tase_number


class Basis(StrEnum):
    MANUAL = "manual"
    FUNDER = "funder"
    MAYA_FILE = "maya_file"
    ISSUER = "issuer"
    YAHOO = "yahoo"
    TASE_LIST = "tase_list"
    CLASSIFICATION = "classification"
    BAND = "band"
    KIND_DEFAULT = "kind_default"


ESTIMATED = frozenset({Basis.YAHOO, Basis.CLASSIFICATION, Basis.BAND, Basis.KIND_DEFAULT})
FUND_KINDS = frozenset({SecurityKind.ETF, SecurityKind.MUTUAL_FUND, SecurityKind.MONEY_MARKET})

# Midpoints of TASE's exposure bands (ceilings of the absolute exposure: 10, 30, 50, 120, 200);
# the top band has no upper bound, so it is unknown.
SHARE_MIDPOINTS = {"0": 0, "1": 5, "2": 20, "3": 40, "4": 85, "5": 160}
FX_MIDPOINTS = {"0": 0, "A": 5, "B": 20, "C": 40, "D": 85, "E": 160}

_SHARES_PREFIXES = ("israeli shares", "foreign shares")
_BONDS_PREFIXES = ("israeli bonds", "israeli composite bonds", "foreign bonds")
_COMMODITIES_PREFIX = "commodities"
_CRYPTO_PREFIX = "digital assets"


@dataclass(frozen=True)
class Figure:
    pct: Decimal
    basis: Basis
    estimated: bool
    as_of: date | None = None
    detail: str | None = None  # the band character or classification string, where that was it


def _figure(pct: Decimal | int, basis: Basis, as_of: date | None = None,
            detail: str | None = None) -> Figure:  # fmt: skip
    return Figure(Decimal(pct), basis, basis in ESTIMATED, as_of, detail)


def _leveraged(entry: FundEntry | None) -> bool:
    if entry is None:
        return False
    for feature in entry.features:
        low = feature.strip().lower()
        if "leveraged" in low or low.startswith("reverse exposure fund"):
            return True
    cls = (entry.classification or "").strip().lower()
    return cls.startswith("leveraged") or entry.class_major == "Leveraged and Strategic"


def _classified_equity(classification: str | None) -> int | None:
    low = (classification or "").strip().lower()
    if low.startswith(_SHARES_PREFIXES):
        return 100
    if low.startswith(_BONDS_PREFIXES) and ("equity" not in low or "no equity" in low):
        return 0
    return None


# TASE classes that hold no stocks whatever their share band says (crypto, commodities).
_NO_STOCKS_PREFIXES = ("digital assets", "commodities")


def _no_stocks_class(entry: FundEntry | None) -> bool:
    if entry is None:
        return False
    return (
        (entry.class_major or entry.classification or "")
        .strip()
        .lower()
        .startswith(_NO_STOCKS_PREFIXES)
    )


@dataclass(frozen=True)
class AssetSplit:
    """A fund's value as percent points of asset classes. Not used by any page yet (the
    classification, old#126, will). The parts add up to 100 unless equity + bonds exceed it (see
    `FundFacts.split`); a part can be negative where a figure is (derivatives). A commodities
    or digital-assets fund's rest lands in `commodities` or `crypto`.
    `estimated`: the equity figure is an estimate, the bond figure is unknown, or a rest was
    assigned by class; `equity_basis` and `bonds_basis` (None: unknown) say where they came from."""

    stocks: Decimal
    bonds: Decimal
    money_market: Decimal
    unclassified: Decimal
    as_of: date | None  # the latest date among the figures used, None if none is dated
    estimated: bool
    equity_basis: Basis
    bonds_basis: Basis | None
    commodities: Decimal = Decimal(0)
    crypto: Decimal = Decimal(0)


def main_class(entry: FundEntry | None) -> AssetClass | None:
    """The TASE classification's main asset class (stocks, bonds, money market, commodities or
    crypto), or None (flexible, fund of funds, leveraged, other, unknown: never guessed)."""
    if entry is None:
        return None
    low = (entry.class_major or entry.classification or "").strip().lower()
    if low.startswith(_SHARES_PREFIXES):
        return AssetClass.STOCKS
    if low.startswith(_BONDS_PREFIXES):
        return AssetClass.BONDS
    if low.startswith("money market"):
        return AssetClass.MONEY_MARKET
    if low.startswith(_COMMODITIES_PREFIX):
        return AssetClass.COMMODITIES
    if low.startswith(_CRYPTO_PREFIX):
        return AssetClass.CRYPTO
    return None


@dataclass
class _Facts:
    kind: SecurityKind
    entry: FundEntry | None  # the TASE catalog's, by number: it alone decides fees
    manual: FundMetadata | None
    exposures: list[FundExposure]  # by date
    fees: list[FundFee]  # by date_from
    fee_starts: list[date] = field(default_factory=list)
    yahoo_fees: list[FundFee] = field(default_factory=list)  # by date_from
    # Where the classification facts come from: `entry`, else the Foreign ETFs entry with the
    # security's ISIN (a fund bought abroad). Never used for fees, kinds or identity.
    class_entry: FundEntry | None = None
    yahoo_mix: list[FundYahooMix] = field(default_factory=list)  # by date
    yahoo_dates: list[date] = field(default_factory=list)
    # Per exposure field, the rows that have it and their dates (built once: asked per day).
    funder: dict[str, tuple[list[FundExposure], list[date]]] = field(default_factory=dict)


class FundFacts:
    """Per security, loaded once on first use (Costs asks per day over years). `portfolio_id`:
    whose figures these are, so whose import records may state an ISIN (None: none's, as in the
    refresh job, which works for every portfolio)."""

    def __init__(self, session: Session, portfolio_id: int | None = None) -> None:
        self.session = session
        self._portfolios = () if portfolio_id is None else (portfolio_id,)
        self._facts: dict[int, _Facts | None] = {}

    def isin(self, security: Security) -> str | None:
        """The security's ISIN, its own or else the one the portfolio's records state."""
        return isin_of(self.session, security, self._portfolios)

    def _load(self, security_id: int) -> _Facts | None:
        if security_id in self._facts:
            return self._facts[security_id]
        sec = self.session.get(Security, security_id)
        facts: _Facts | None = None
        if sec is not None and sec.kind in FUND_KINDS:
            number = tase_number(sec)  # a broker's own number for a foreign fund: not looked up
            entry = fund_catalog.lookup(number) if number else None
            manual = self.session.get(FundMetadata, security_id)
            if manual is not None and not manual.is_manual:
                manual = None
            exposures = list(self.session.scalars(
                select(FundExposure).where(FundExposure.security_id == security_id)
                .order_by(FundExposure.date)))  # fmt: skip
            fees = list(self.session.scalars(
                select(FundFee).where(FundFee.security_id == security_id)
                .order_by(FundFee.date_from)))  # fmt: skip
            maya = [f for f in fees if f.source is FeeSource.MAYA_FILE]
            yahoo = [f for f in fees if f.source is FeeSource.YAHOO]
            facts = _Facts(sec.kind, entry, manual, exposures, maya, [f.date_from for f in maya],
                           yahoo)  # fmt: skip
            facts.class_entry = entry
            if entry is None:  # no number, or one TASE's lists don't have (a broker's own)
                facts.class_entry = fund_catalog.foreign_etf_by_isin(self.isin(sec))
            if entry is None and sec.kind is SecurityKind.ETF:
                facts.yahoo_mix = list(self.session.scalars(
                    select(FundYahooMix).where(FundYahooMix.security_id == security_id)
                    .order_by(FundYahooMix.date)))  # fmt: skip
                facts.yahoo_dates = [m.date for m in facts.yahoo_mix]
            for attr in ("equity_exposure_pct", "fx_exposure_pct", "bond_exposure_pct"):
                have = [r for r in exposures if getattr(r, attr) is not None]
                facts.funder[attr] = (have, [r.date for r in have])
        self._facts[security_id] = facts
        return facts

    @staticmethod
    def _funder(facts: _Facts, attr: str, day: date) -> Figure | None:
        have, dates = facts.funder[attr]
        if not have:
            return None
        i = bisect_right(dates, day)
        row = have[i - 1] if i else have[0]
        return _figure(getattr(row, attr), Basis.FUNDER, row.date)

    def class_entry(self, security_id: int) -> FundEntry | None:
        """The catalog entry whose classification facts apply: the one by TASE number, else (a
        fund bought abroad) the single Foreign ETFs entry with the security's ISIN. For region,
        style, manager and asset class only; never for fees, kind, price or identity."""
        f = self._load(security_id)
        return None if f is None else f.class_entry

    def is_fund(self, security_id: int) -> bool:
        """Whether the security is a fund kind (the kinds that have figures)."""
        return self._load(security_id) is not None

    def equity(self, security_id: int, day: date) -> Figure | None:
        f = self._load(security_id)
        if f is None:
            return None
        if f.manual is not None and f.manual.equity_exposure_pct is not None:
            return _figure(f.manual.equity_exposure_pct, Basis.MANUAL, f.manual.as_of)
        if (got := self._funder(f, "equity_exposure_pct", day)) is not None:
            return got
        entry = f.class_entry
        if _no_stocks_class(entry):
            # Crypto and commodity funds: their TASE class wins over the share band (which
            # reads 85% for them): 0% stocks, estimated (decided with the maintainer, 28/11/2026).
            assert entry is not None
            return _figure(0, Basis.CLASSIFICATION, fund_catalog.entry_date(entry),
                           entry.class_major or entry.classification)  # fmt: skip
        if _leveraged(entry):
            return None
        if entry is not None:
            if entry.kind in (fund_catalog.ETF, fund_catalog.FOREIGN_ETF) and (
                (pct := _classified_equity(entry.classification)) is not None
            ):
                return _figure(pct, Basis.CLASSIFICATION, fund_catalog.entry_date(entry),
                               entry.classification)  # fmt: skip
            band = entry.share_band
            if band in SHARE_MIDPOINTS:
                return _figure(SHARE_MIDPOINTS[band], Basis.BAND, fund_catalog.entry_date(entry),
                               band)  # fmt: skip
        if f.kind is SecurityKind.MONEY_MARKET:
            return _figure(0, Basis.KIND_DEFAULT)
        if f.entry is None and (mix := self._yahoo(f, day)) and mix.stock_pct is not None:
            return _figure(mix.stock_pct, Basis.YAHOO, mix.date)
        return None

    @staticmethod
    def _yahoo(facts: _Facts, day: date) -> FundYahooMix | None:
        """Yahoo's mix for the day: the latest on or before it, else the earliest after it."""
        if not facts.yahoo_mix:
            return None
        i = bisect_right(facts.yahoo_dates, day)
        return facts.yahoo_mix[i - 1 if i else 0]

    def fx(self, security_id: int, day: date) -> Figure | None:
        f = self._load(security_id)
        if f is None:
            return None
        if f.manual is not None and f.manual.fx_exposure_pct is not None:
            return _figure(f.manual.fx_exposure_pct, Basis.MANUAL, f.manual.as_of)
        if (got := self._funder(f, "fx_exposure_pct", day)) is not None:
            return got
        entry = f.class_entry
        if entry is None or _leveraged(entry) or entry.fx_band not in FX_MIDPOINTS:
            return None
        return _figure(FX_MIDPOINTS[entry.fx_band], Basis.BAND, fund_catalog.entry_date(entry),
                       entry.fx_band)  # fmt: skip

    def bonds(self, security_id: int, day: date) -> Figure | None:
        """The bond exposure: the manual figure, else Funder's (#280); nothing estimates it."""
        f = self._load(security_id)
        if f is None:
            return None
        if f.manual is not None and f.manual.bond_exposure_pct is not None:
            return _figure(f.manual.bond_exposure_pct, Basis.MANUAL, f.manual.as_of)
        return self._funder(f, "bond_exposure_pct", day)

    def split(self, security_id: int, day: date) -> AssetSplit | None:
        """A mixed fund's split: stocks = exactly what `equity()` returns (whatever its basis, so
        every consumer agrees), bonds = what `bonds()` returns, the manual figure, else Funder's
        (unknown counts 0 here), and the
        rest (100 minus both, never negative) goes to the TASE classification's main asset class
        (bonds, money market, commodities, crypto), else to unclassified: a shares fund's rest too,
        so that stocks agree with the stock share everywhere. When equity + bonds exceed 100
        (derivatives) both stay as they are and the rest is 0. None when there is no equity
        figure: unknown, never 0."""
        f = self._load(security_id)
        eq = self.equity(security_id, day)
        if f is None or eq is None:
            return None
        if eq.basis is Basis.YAHOO:
            return self._yahoo_split(f, eq, day)
        bd = self.bonds(security_id, day)
        stocks = eq.pct
        bonds = bd.pct if bd is not None else Decimal(0)
        rest = max(Decimal(0), 100 - stocks - bonds)
        parts = {c: Decimal(0) for c in AssetClass}
        parts[AssetClass.STOCKS], parts[AssetClass.BONDS] = stocks, bonds
        rest_class = main_class(f.class_entry) or AssetClass.UNCLASSIFIED
        if rest_class is AssetClass.STOCKS:  # stocks stay exactly equity(): the rest is unknown
            rest_class = AssetClass.UNCLASSIFIED
        parts[rest_class] += rest
        dates = [x.as_of for x in (eq, bd) if x is not None and x.as_of is not None]
        return AssetSplit(parts[AssetClass.STOCKS], parts[AssetClass.BONDS],
                          parts[AssetClass.MONEY_MARKET], parts[AssetClass.UNCLASSIFIED],
                          max(dates) if dates else None, eq.estimated or bd is None or rest > 0,
                          eq.basis, bd.basis if bd is not None else None,
                          parts[AssetClass.COMMODITIES], parts[AssetClass.CRYPTO])  # fmt: skip

    def _yahoo_split(self, f: _Facts, eq: Figure, day: date) -> AssetSplit:
        """Yahoo's mix as a split: stocks = `eq` (stockPosition), bonds = the manual bond figure,
        else bondPosition (a missing key counts 0 here and leaves the basis None), cash = money
        market, the rest unclassified. Always an estimate. The mix is the same row `eq` came
        from."""
        mix = self._yahoo(f, day)
        assert mix is not None
        manual = f.manual.bond_exposure_pct if f.manual is not None else None
        bonds_basis: Basis | None = Basis.YAHOO if mix.bond_pct is not None else None
        bond_pct = mix.bond_pct
        if manual is not None:
            bond_pct, bonds_basis = manual, Basis.MANUAL
        bonds = bond_pct if bond_pct is not None else Decimal(0)
        cash = mix.cash_pct if mix.cash_pct is not None else Decimal(0)
        rest = max(Decimal(0), 100 - eq.pct - bonds - cash)
        return AssetSplit(eq.pct, bonds, cash, rest, mix.date, True, Basis.YAHOO,
                          bonds_basis)  # fmt: skip

    def fee(self, security_id: int, day: date) -> Figure | None:
        f = self._load(security_id)
        if f is None:
            return None
        m = f.manual
        if m is not None:
            pct = m.ter_pct if m.ter_pct is not None else m.mgmt_fee_pct
            if pct is not None:
                return _figure(pct, Basis.MANUAL, m.as_of)
        entry = f.entry
        israeli_mutual = (
            entry.kind == fund_catalog.MUTUAL_FUND
            if entry is not None
            else f.kind in (SecurityKind.MUTUAL_FUND, SecurityKind.MONEY_MARKET)
        )
        if israeli_mutual:
            i = bisect_right(f.fee_starts, day)
            if i:
                stretch = f.fees[i - 1]
                if (
                    day <= stretch.date_to
                    and stretch.mgmt_fee_pct is not None
                    and stretch.trustee_fee_pct is not None
                ):
                    return _figure(stretch.mgmt_fee_pct + stretch.trustee_fee_pct,
                                   Basis.MAYA_FILE, stretch.date_to)  # fmt: skip
        if entry is None or entry.kind == fund_catalog.FOREIGN_ETF:
            # A foreign ETF bought abroad, or listed in Tel Aviv (through the same ISIN's listing
            # abroad): the issuer's own figure where the committed file has one, else Yahoo's
            # expense ratio, the latest on or before the day, else the earliest after it.
            yahoo = f.yahoo_fees
            if entry is not None:
                listing = fee_listings.listing_for(entry.number)
                if listing is None or (listing.ticker is None and listing.issuer is None):
                    return None
                if listing.issuer is not None:
                    return _figure(listing.issuer.pct, Basis.ISSUER, listing.issuer.date)
            if yahoo and f.kind is SecurityKind.ETF:
                i = bisect_right([y.date_from for y in yahoo], day)
                row = yahoo[i - 1 if i else 0]
                if row.mgmt_fee_pct is not None:
                    return _figure(row.mgmt_fee_pct, Basis.YAHOO, row.date_to)
            return None
        asof = fund_catalog.entry_date(entry)
        if entry.kind == fund_catalog.MUTUAL_FUND:
            if entry.management_fee is not None and entry.trustee_fee is not None:
                # Dated by the fund's own rates where the list gives them, not by the download.
                return _figure(entry.management_fee + entry.trustee_fee, Basis.TASE_LIST,
                               entry.rates_as_of or asof)  # fmt: skip
        elif entry.kind == fund_catalog.ETF and entry.management_fee is not None:
            return _figure(entry.management_fee, Basis.TASE_LIST, asof)
        return None
