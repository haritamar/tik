"""Merging two securities that turn out to be one: the same ISIN, stored twice because no file
linked them until now (IBKR's by ISIN, and a TASE number first seen without its ISIN).

Everything pointing at the duplicate moves to the survivor: transactions, staged rows, holdings,
what an import's names were matched to, prices (the survivor's own price wins on a day both have,
per source; of closes fetched with two tickers, only those of the one in use after the merge), fund
metadata (the survivor's figures win; its empty ones are filled from what was entered by hand on the
duplicate, a fee with its date and link), Funder exposure days (the survivor's own win), fee rows
(per source: the survivor's own, else the duplicate's, with the log row saying which ticker a Yahoo
fee came from), Maya price files, classification (the survivor's wins), tags (each portfolio's links
move), what reports say and people suggest that an admin decides (`SecurityClaim`,
`tik.suggestions`) and refresh jobs' lines (the
survivor's wins where both have the same kind). The survivor keeps its own fields and fills what it
lacks (symbol, unless it is the ISIN that stood in for one, ticker, currency, and where the same
currency came from). Securities are shared by portfolios, so the move covers every
portfolio's rows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from tik.db.enums import (
    ClaimField,
    ClaimStatus,
    CurrencySource,
    FeeSource,
    KindSource,
    PriceUnit,
    SecurityKind,
    SplitSource,
)
from tik.db.models import (
    FundExposure,
    FundFee,
    FundMetadata,
    FundYahooMix,
    HoldingsSnapshot,
    ImportSecurity,
    Job,
    MarketdataFetch,
    Price,
    PriceFile,
    Security,
    SecurityClaim,
    SecurityClaimSource,
    SecurityClassification,
    SecuritySplit,
    SecuritySuggestion,
    SecurityTag,
    StagedTransaction,
    StatementChange,
    Transaction,
)
from tik.marketdata.edit import forget_prices, has_fetched_prices
from tik.marketdata.refresh import SEPARATE
from tik.marketdata.report_tickers import default_ticker
from tik.marketdata.stated_isin import AN_ISIN
from tik.marketdata.yahoo_mix import MARK as MIX_MARK
from tik.marketdata.yahoo_ter import MARK


class MergeConflictError(ValueError):
    pass


def same_prices(stored: Security, price_unit: PriceUnit, currency: str | None) -> bool:
    """The same price unit and a compatible currency: a share listed in shekels at TASE and in
    dollars abroad is two listings, priced apart."""
    currencies = {stored.currency, currency} - {None}
    return stored.price_unit == price_unit and len(currencies) <= 1


def same_listing(stored: Security, price_unit: PriceUnit, currency: str | None) -> bool:
    """Whether a security stored by ISIN alone is the listing a TASE number names: it has no
    TASE number of its own, and the same prices."""
    return stored.tase_number is None and same_prices(stored, price_unit, currency)


def can_merge(duplicate: Security, survivor: Security) -> bool:
    return same_listing(duplicate, survivor.price_unit, survivor.currency)


def real_symbol(security: Security) -> str | None:
    """The symbol, unless it is an ISIN: a security stored by its ISIN without a symbol has that
    in its place (also a listing of its own, which has no ISIN), which yields to a report's real
    one as a missing symbol does."""
    symbol = security.symbol
    return (
        None if symbol is None or symbol == security.isin or AN_ISIN.fullmatch(symbol) else symbol
    )


def one_by_symbol(older: Security, newer: Security) -> bool:
    """Whether the newer symbol-only security's rows would find the older one by symbol when
    imported again (`Matching._by_symbol`): a coin only a coin, and a compatible currency
    (a currency that isn't report-stated, on either side, doesn't rule it out)."""
    if (older.price_unit is PriceUnit.CRYPTO) != (newer.price_unit is PriceUnit.CRYPTO):
        return False
    if older.price_unit is PriceUnit.CRYPTO:
        return True
    if len({older.currency, newer.currency} - {None}) <= 1:
        return True
    return (
        newer.currency_source is not CurrencySource.REPORT
        and older.currency_source is not CurrencySource.REPORT
    )


def symbol_is_anothers(session: Session, security: Security, symbol: str) -> bool:
    """Whether a listing without an ISIN can't take the symbol: another security with neither a
    TASE number nor an ISIN is found by it, so reports that name the symbol alone couldn't tell the
    two apart, and a rebuild would merge them (`same_symbol_pairs`)."""
    if security.isin is not None or security.tase_number is not None:
        return False
    others = session.scalars(
        select(Security).where(
            Security.tase_number.is_(None),
            Security.isin.is_(None),
            Security.symbol == symbol,
            Security.id != security.id,
        )
    )
    return any(one_by_symbol(o, security) or one_by_symbol(security, o) for o in others)


def merged_symbol(duplicate: Security, survivor: Security) -> str | None:
    """The real symbol after a merge: the survivor's, else the duplicate's."""
    return real_symbol(survivor) or real_symbol(duplicate)


def merged_currency(duplicate: Security, survivor: Security) -> str | None:
    return survivor.currency or duplicate.currency


def _merge_fund_metadata(session: Session, old: int, new: int) -> None:
    """One row per security. A manual row replaces one that isn't, and of two manual rows the
    survivor's figures win and its empty ones are filled from the duplicate's. The row has one
    date and link for all its figures: the duplicate's come with its fee (even when empty: the
    survivor's never described that fee), or when the survivor had no figure at all; otherwise
    the survivor's stay."""
    mine, theirs = session.get(FundMetadata, new), session.get(FundMetadata, old)
    if theirs is None:
        return
    if mine is None or (theirs.is_manual and not mine.is_manual):
        if mine is not None:
            session.delete(mine)
            session.flush()
        session.execute(
            update(FundMetadata).where(FundMetadata.security_id == old).values(security_id=new)
        )
        return
    if theirs.is_manual:
        # The fee is one figure in two columns (`ter_pct`, else `mgmt_fee_pct`): never mixed.
        no_fee = mine.ter_pct is None and mine.mgmt_fee_pct is None
        takes_fee = no_fee and (theirs.ter_pct is not None or theirs.mgmt_fee_pct is not None)
        empty = no_fee and all(
            v is None
            for v in (mine.equity_exposure_pct, mine.fx_exposure_pct, mine.bond_exposure_pct)
        )
        if takes_fee:
            mine.ter_pct, mine.mgmt_fee_pct = theirs.ter_pct, theirs.mgmt_fee_pct
        if takes_fee or empty:
            mine.as_of, mine.source = theirs.as_of, theirs.source
            mine.source_url = theirs.source_url
        if mine.equity_exposure_pct is None:
            mine.equity_exposure_pct = theirs.equity_exposure_pct
        if mine.fx_exposure_pct is None:
            mine.fx_exposure_pct = theirs.fx_exposure_pct
        if mine.bond_exposure_pct is None:
            mine.bond_exposure_pct = theirs.bond_exposure_pct
    session.delete(theirs)
    session.flush()


def _merge_exposure(session: Session, old: int, new: int) -> None:
    kept = set(session.scalars(select(FundExposure.date).where(FundExposure.security_id == new)))
    for row in session.scalars(select(FundExposure).where(FundExposure.security_id == old)).all():
        if row.date in kept:
            session.delete(row)
        else:
            row.security_id = new
    session.flush()


def _merge_yahoo_mix(session: Session, old: int, new: int) -> None:
    """Yahoo's mix rows per day (the survivor's own win), with their log row (which ticker they
    came from): moved only when the duplicate's rows moved; the duplicate's own never outlives
    it."""
    kept = set(session.scalars(select(FundYahooMix.date).where(FundYahooMix.security_id == new)))
    moved = False
    for row in session.scalars(select(FundYahooMix).where(FundYahooMix.security_id == old)).all():
        if row.date in kept:
            session.delete(row)
        else:
            row.security_id = new
            moved = True
    marks = MarketdataFetch.source == MIX_MARK
    mine = MarketdataFetch.key.endswith(f"|{new}")
    theirs = MarketdataFetch.key.endswith(f"|{old}")
    if moved and not session.scalars(select(MarketdataFetch).where(marks, mine)).first():
        for mark in session.scalars(select(MarketdataFetch).where(marks, theirs)).all():
            mark.key = f"{mark.key.rsplit('|', 1)[0]}|{new}"
    session.execute(delete(MarketdataFetch).where(marks, theirs))
    session.flush()


def _merge_fees(session: Session, old: int, new: int) -> None:
    """Fee rows per source: the survivor's own, else the duplicate's. A Yahoo fee's log row (which
    ticker it came from) goes with its rows; the duplicate's own never outlives its id."""
    have = set(session.scalars(select(FundFee.source).where(FundFee.security_id == new)))
    moved_yahoo = False
    for fee in session.scalars(select(FundFee).where(FundFee.security_id == old)).all():
        if fee.source in have:
            session.delete(fee)
        else:
            fee.security_id = new
            moved_yahoo = moved_yahoo or fee.source is FeeSource.YAHOO
    marks = MarketdataFetch.source == MARK
    mine = MarketdataFetch.key.endswith(f"|{new}")
    theirs = MarketdataFetch.key.endswith(f"|{old}")
    if moved_yahoo:
        session.execute(delete(MarketdataFetch).where(marks, mine))
        for mark in session.scalars(select(MarketdataFetch).where(marks, theirs)).all():
            mark.key = f"{mark.key.rsplit('|', 1)[0]}|{new}"
    session.execute(delete(MarketdataFetch).where(marks, theirs))
    session.flush()


def _merge_claims(session: Session, old: int, new: int) -> None:
    """What reports said of the duplicate (old#335) is said of the survivor. A claim both have is
    one, with both's imports; an admin's answer to either stands. Except a kind accepted for the
    duplicate that the survivor doesn't have: that is asked again. A currency accepted for the
    duplicate stands where it is the one stored after the merge."""
    survivor = session.get_one(Security, new)
    kept_kind = survivor.kind
    currency = merged_currency(session.get_one(Security, old), survivor)
    mine = {
        (c.field, c.value): c
        for c in session.scalars(select(SecurityClaim).where(SecurityClaim.security_id == new))
    }
    for claim in session.scalars(
        select(SecurityClaim).where(SecurityClaim.security_id == old)
    ).all():
        same = mine.get((claim.field, claim.value))
        if same is None:
            claim.security_id = new
            if (
                claim.field is ClaimField.KIND
                and claim.status is ClaimStatus.ACCEPTED
                and claim.value != kept_kind.value
            ):
                claim.status, claim.answered_at = ClaimStatus.PENDING, None
                claim.replaced_value = claim.replaced_source = claim.settled_by = None
            continue
        session.execute(
            update(SecurityClaim)
            .where(SecurityClaim.settled_by == claim.id)
            .values(settled_by=same.id)
        )
        session.execute(
            update(SecuritySuggestion)
            .where(SecuritySuggestion.settled_by == claim.id)
            .values(settled_by=same.id)
        )
        have = select(SecurityClaimSource.import_id).where(SecurityClaimSource.claim_id == same.id)
        session.execute(
            update(SecurityClaimSource)
            .where(
                SecurityClaimSource.claim_id == claim.id,
                SecurityClaimSource.import_id.not_in(have),
            )
            .values(claim_id=same.id)
        )
        if same.status is ClaimStatus.PENDING and claim.status is ClaimStatus.KEPT:
            same.status, same.answered_at = claim.status, claim.answered_at
        elif (
            same.status is ClaimStatus.PENDING
            and claim.status is ClaimStatus.ACCEPTED
            and claim.field is ClaimField.CURRENCY
            and claim.value == currency
        ):  # (an import may only have said it of the survivor, never a question there)
            same.status, same.answered_at, same.final = claim.status, claim.answered_at, claim.final
            same.price_unit = claim.price_unit
            same.replaced_value, same.replaced_source = claim.replaced_value, claim.replaced_source
            same.replaced_unit = claim.replaced_unit
        session.delete(claim)
    session.flush()


# What a refresh says of a security's prices themselves: each security it asked about has one.
PRICE_OUTCOMES = SEPARATE | {"prices_new", "prices_failed", "no_ticker", "default_ticker_unknown"}


def _merge_job_result(result: dict[str, Any], old: int, new: int) -> dict[str, Any] | None:
    """A stored refresh with its lines about `old` on `new` (None: it has none). They name
    securities by id: a deleted id would hide them, and SQLite may give it to a new security,
    which would show them to another portfolio.

    Where the refresh said the same kind of thing of both (one code, source and day; in `scoped`,
    to one portfolio), the survivor's line stays and the duplicate's goes, also from `securities`,
    which repeats the text of `results`.

    A line for later holders only (`RefreshReport.for_others`: in `results`, not in `securities`)
    says that the holders' own rows rejected the prices, or that there are new prices (each
    holder has its own count). It goes when the other security has a price outcome of its own: that
    one's holders would be told of a failure or a fetch that isn't theirs. New prices are one: of
    two such lines, a rejection goes and new prices stay."""
    lines = result.get("securities", [])
    notes = {k: result[k] for k in ("results", "scoped") if k in result}
    if not any(i == old for i, _ in lines) and not any(
        n["security_id"] == old for found in notes.values() for n in found
    ):
        return None

    def kind(note: dict[str, Any]) -> tuple[object, ...]:
        # Both codes of a fund priced separately say one thing: how new its prices are.
        if note["code"] in SEPARATE:
            return ("prices_separate",)
        params = note["params"]
        return note.get("portfolio_id"), note["code"], params.get("provider"), params.get("date")

    told = {(i, text) for i, text in lines}
    if "results" in notes:
        outcomes = {
            n["security_id"]
            for n in notes["results"]
            if n["code"] in PRICE_OUTCOMES and (n["security_id"], n["text"]) in told
        }
        fetched = {n["security_id"] for n in notes["results"] if n["code"] == "prices_new"}
        other = {old: new, new: old}

        def stays(n: dict[str, Any]) -> bool:
            if (n["security_id"], n["text"]) in told:
                return True
            than = other.get(n["security_id"])
            return than not in outcomes and not (n["code"] == "prices_failed" and than in fetched)

        notes["results"] = [n for n in notes["results"] if stays(n)]

    moved: dict[str, Any] = {}
    dropped: set[str] = set()  # the texts of the duplicate's lines in `results` that go
    for key, found in notes.items():
        said = {kind(n) for n in found if n["security_id"] == new}
        moved[key] = []
        for note in found:
            if note["security_id"] != old:
                moved[key].append(note)
            elif kind(note) not in said:
                moved[key].append({**note, "security_id": new})
            elif key == "results":
                dropped.add(note["text"])
    if "securities" in result:
        dropped |= {text for i, text in lines if i == new}
        moved["securities"] = [
            [new if i == old else i, text] for i, text in lines if i != old or text not in dropped
        ]
    return {**result, **moved}


def held_together(session: Session, old: int, new: int) -> bool:
    """Whether an account holds both securities on the same day, so they can't be merged."""

    def days(security_id: int) -> set[tuple[int, object]]:
        rows = session.execute(
            select(HoldingsSnapshot.account_id, HoldingsSnapshot.as_of).where(
                HoldingsSnapshot.security_id == security_id
            )
        )
        return {(a, d) for a, d in rows}

    return bool(days(old) & days(new))


@dataclass(frozen=True)
class _Fetched:
    """A security's fetched closes before a merge: whether it has any, and their ticker, if known
    (its default stands in for closes from before `priced_ticker` was recorded)."""

    any: bool
    ticker: str | None


def _fetched(session: Session, security: Security) -> _Fetched:
    ticker = security.priced_ticker or default_ticker(session, security)
    return _Fetched(has_fetched_prices(session, security), ticker)


def _merge_prices(
    session: Session, duplicate: Security, survivor: Security, theirs: _Fetched, mine: _Fetched
) -> None:
    """Prices and splits move, the survivor's own winning. Closes fetched with two tickers are never
    mixed (#275): those of the ticker in use after the merge stay, else the survivor's. Called once
    everything that decides that ticker has moved."""
    old, new = duplicate.id, survivor.id
    recorded = survivor.priced_ticker  # empty: the next refresh judges its closes by the fetch log
    if theirs.any and not mine.any:
        recorded = duplicate.priced_ticker
    elif theirs.any and theirs.ticker != mine.ticker:
        if theirs.ticker is not None and theirs.ticker == default_ticker(session, survivor):
            recorded = duplicate.priced_ticker
            forget_prices(session, survivor)
        else:
            forget_prices(session, duplicate)
    survivor.priced_ticker = recorded
    # About the closes that stay: `forget_prices` cleared it for the ones dropped.
    survivor.unit_changed = survivor.unit_changed or duplicate.unit_changed
    kept = {
        (p.date, p.source) for p in session.scalars(select(Price).where(Price.security_id == new))
    }
    for price in session.scalars(select(Price).where(Price.security_id == old)).all():
        if (price.date, price.source) in kept:
            session.delete(price)
        else:
            price.security_id = new
    # Splits are per security and day: the survivor keeps its own, except that the portfolio's
    # manual one wins over a fetched one.
    have = {sp.date: sp for sp in session.scalars(
        select(SecuritySplit).where(SecuritySplit.security_id == new))}  # fmt: skip
    for split in session.scalars(select(SecuritySplit).where(SecuritySplit.security_id == old)):
        own = have.get(split.date)
        if own is None:
            split.security_id = new
        elif own.source is not SplitSource.MANUAL and split.source is SplitSource.MANUAL:
            own.ratio, own.source = split.ratio, split.source
            session.delete(split)
        else:
            session.delete(split)
    session.flush()


def merge_security(session: Session, duplicate: Security, survivor: Security) -> None:
    """Move everything from `duplicate` to `survivor` and delete it (its ISIN goes with it, so
    the caller can then give the survivor that ISIN)."""
    from tik import suggestions  # it reads claims, which merge securities

    old, new = duplicate.id, survivor.id
    session.flush()

    if held_together(session, old, new):
        raise MergeConflictError(
            "two securities share an ISIN, but an account holds both on the same day: "
            "check the reports"
        )
    theirs, mine = _fetched(session, duplicate), _fetched(session, survivor)
    for model in (Transaction, StagedTransaction, HoldingsSnapshot, ImportSecurity):
        session.execute(update(model).where(model.security_id == old).values(security_id=new))
    # The answers about changes between old statements; one given for both keeps the survivor's.
    answered = {
        (c.account_id, c.start, c.end)
        for c in session.scalars(select(StatementChange).where(StatementChange.security_id == new))
    }
    for change in session.scalars(
        select(StatementChange).where(StatementChange.security_id == old)
    ).all():
        if (change.account_id, change.start, change.end) in answered:
            session.delete(change)
        else:
            change.security_id = new
    session.flush()
    _merge_fund_metadata(session, old, new)
    session.execute(update(PriceFile).where(PriceFile.security_id == old).values(security_id=new))
    _merge_exposure(session, old, new)
    _merge_fees(session, old, new)
    _merge_yahoo_mix(session, old, new)
    _merge_claims(session, old, new)
    # The user's own answers: a portfolio's tags on the duplicate move to the survivor (one it
    # already has is dropped), and the survivor's own classification wins over the duplicate's.
    have_tags = set(session.scalars(
        select(SecurityTag.portfolio_tag_id).where(SecurityTag.security_id == new)))  # fmt: skip
    for link in session.scalars(select(SecurityTag).where(SecurityTag.security_id == old)):
        if link.portfolio_tag_id in have_tags:
            session.delete(link)
        else:
            session.execute(
                update(SecurityTag)
                .where(SecurityTag.security_id == old,
                       SecurityTag.portfolio_tag_id == link.portfolio_tag_id)
                .values(security_id=new)
            )  # fmt: skip
    session.flush()
    if session.get(SecurityClassification, new) is None:
        session.execute(
            update(SecurityClassification)
            .where(SecurityClassification.security_id == old)
            .values(security_id=new)
        )
    session.execute(delete(SecurityClassification).where(SecurityClassification.security_id == old))
    for job in session.scalars(select(Job).where(Job.result_json.is_not(None))):
        moved = _merge_job_result(job.result_json or {}, old, new)
        if moved is not None:
            job.result_json = moved
    survivor.symbol = merged_symbol(duplicate, survivor) or survivor.symbol
    survivor.ticker = survivor.ticker or duplicate.ticker
    survivor.gsheet_ticker = survivor.gsheet_ticker or duplicate.gsheet_ticker
    survivor.found_ticker = survivor.found_ticker or duplicate.found_ticker
    # A ticker answers the question the "no ticker" answer settled (as `set_ticker` keeps it).
    survivor.no_ticker = (survivor.no_ticker or duplicate.no_ticker) and survivor.ticker is None
    # Not one that an admin said is something else (#494): the survivor keeps its kind, as the
    # question about the merge says, and the kind rule would make it a bond.
    corrected = duplicate.kind_source is KindSource.MANUAL and (
        duplicate.kind is not SecurityKind.BOND
    )
    survivor.found_bond = survivor.found_bond or (duplicate.found_bond and not corrected)
    survivor.cusip = survivor.cusip or duplicate.cusip
    if survivor.currency is None:
        survivor.currency = duplicate.currency
        survivor.currency_source = duplicate.currency_source
    elif (
        survivor.currency == duplicate.currency
        and survivor.currency_source is not CurrencySource.REPORT
        and duplicate.currency_source is not None
    ):  # the same currency, better known: stated by a report, or picked where it was assumed
        survivor.currency_source = duplicate.currency_source
    _merge_prices(session, duplicate, survivor, theirs, mine)
    suggestions.merge(session, old, new)  # last: it reads what tik uses for the survivor now
    session.delete(duplicate)
    session.flush()
