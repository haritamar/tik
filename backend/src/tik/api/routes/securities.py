"""Securities the portfolio holds or traded: tickers and manual prices."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from urllib.parse import urlsplit

from fastapi import APIRouter
from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik import access, shared_facts, suggestions
from tik.analytics.classification import Classifier, Resolved, Source
from tik.analytics.fund_metadata import FUND_KINDS, FundFacts
from tik.api.deps import (
    AdminOnly,
    PortfolioDep,
    SessionDep,
    UserDep,
    WritablePortfolioDep,
    WritableSessionDep,
    WritableUserDep,
)
from tik.api.errors import ApiError, not_found
from tik.api.guard import NoRebuild
from tik.api.schemas import (
    AbroadPricesOut,
    ApprovedFactOut,
    CheckedFactOut,
    ClassificationDetailsOut,
    ClassificationManualIn,
    ClassificationManualOut,
    ClassificationOut,
    ClassPartOut,
    DisplayNamesOut,
    FactOut,
    FundDetailsOut,
    FundManualIn,
    FundManualOut,
    Id,
    LookThroughOut,
    ManagerOut,
    PriceIn,
    PriceOut,
    SecurityOut,
    SecurityPatch,
    SourceLinkOut,
    SplitIn,
    SplitOut,
    SuggestionIn,
    SuggestionOut,
    SuggestionsOut,
    figure_out,
)
from tik.connections import lock_user
from tik.db.enums import AssetClass, CurrencySource, PriceSource, Region, SecurityKind, Style
from tik.db.models import (
    FundMetadata,
    Portfolio,
    Price,
    Security,
    SecurityClassification,
    SecuritySplit,
    User,
)
from tik.ingest.claims import lock_securities, open_claims, overruled_currencies
from tik.marketdata.edit import (
    PriceDateError,
    SplitRefused,
    UnitMismatchError,
    needs_reset,
    remove_manual_split,
    set_manual_price,
    set_manual_split,
    set_ticker,
    ticker_origins,
)
from tik.marketdata.fund_catalog import managers
from tik.marketdata.names import display_names
from tik.marketdata.other_listings import other_listings
from tik.marketdata.prices import PRIORITY, PriceError
from tik.marketdata.refresh import first_needed_days
from tik.reconcile.early_reports import Cut, early_cuts
from tik.reconcile.freshness import local_today
from tik.shared_facts import EXPOSURE_LIMIT, FEE_MAX, Fact, FactError, percent

router = APIRouter(tags=["securities"])


def portfolio_security_ids(session: Session, portfolio: Portfolio) -> set[int]:
    """Securities in the portfolio's transactions or holdings reports (see `tik.access`)."""
    return access.portfolio_security_ids(session, portfolio.id)


def currency_code(text: str) -> str:
    """A currency as typed, as the code tik stores."""
    try:
        return shared_facts.currency_code(text)
    except FactError as e:
        raise ApiError(422, e.code, str(e)) from None


def _security(session: Session, portfolio: Portfolio, security_id: int) -> Security:
    security = session.get(Security, security_id)
    if security is None or security_id not in portfolio_security_ids(session, portfolio):
        raise not_found("security", security_id)
    return security


@dataclass(frozen=True)
class Latest:
    """A security's latest stored price: its day, every source on it, and the one that counts."""

    day: date
    sources: list[PriceSource]
    price: Price


def _latest_prices(session: Session, ids: set[int]) -> dict[int, Latest]:
    latest = (
        select(Price.security_id, func.max(Price.date).label("day"))
        .where(Price.security_id.in_(ids))
        .group_by(Price.security_id)
        .subquery()
    )
    rows = session.scalars(
        select(Price).join(
            latest, (Price.security_id == latest.c.security_id) & (Price.date == latest.c.day)
        )
    )
    on_day: dict[int, list[Price]] = defaultdict(list)
    for price in rows:
        on_day[price.security_id].append(price)
    return {
        i: Latest(
            day=prices[0].date,
            sources=sorted(p.source for p in prices),
            price=min(prices, key=lambda p: PRIORITY[p.source]),
        )
        for i, prices in on_day.items()
    }


def _abroad_spans(session: Session, needed: Mapping[int, date]) -> dict[int, tuple[date, date]]:
    """Per security, the first and last day of its other-listing prices from its needed day on,
    in one query."""
    if not needed:
        return {}
    since = case(needed, value=Price.security_id)
    rows = session.execute(
        select(Price.security_id, func.min(Price.date), func.max(Price.date))
        .where(
            Price.security_id.in_(needed),
            Price.source == PriceSource.OTHER_LISTING,
            Price.date >= since,
        )
        .group_by(Price.security_id)
    )
    return {i: (first, last) for i, first, last in rows if first is not None and last is not None}


def names_out(security: Security) -> DisplayNamesOut:
    return DisplayNamesOut.model_validate(display_names(security))


def securities_out(
    session: Session,
    portfolio: Portfolio,
    securities: Sequence[Security],
    cuts: Mapping[int, Cut] | None = None,
) -> list[SecurityOut]:
    """The securities' details, in their order, in a fixed number of queries whatever their
    number. `cuts`: the portfolio's `early_cuts`, when already known."""
    ids = {s.id for s in securities}
    latest = _latest_prices(session, ids)
    checked: dict[int, list[CheckedFactOut]] = defaultdict(list)
    for claim in open_claims(session, portfolio.id):
        checked[claim.security_id].append(CheckedFactOut(field=claim.field, value=claim.value))
    overruled = overruled_currencies(session, portfolio.id)
    origins = ticker_origins(session, securities)
    # Only the days this portfolio's own holdings need: prices are shared, and the stored ones reach
    # back as far as the earliest portfolio's (a date another portfolio's holdings would give away).
    spans = _abroad_spans(session, first_needed_days(session, ids, portfolio.id, cuts))
    out = []
    for security in securities:
        ticker, origin = origins[security.id]
        last = latest.get(security.id)
        listing = other_listings().get(ticker or "")
        abroad = None
        if (span := spans.get(security.id)) is not None:
            abroad = AbroadPricesOut(first=span[0], last=span[1],
                                     place=listing.place if listing else None)  # fmt: skip
        out.append(SecurityOut(
            id=security.id,
            name=security.name,
            display_names=names_out(security),
            tase_number=security.tase_number,
            isin=security.isin,
            symbol=security.symbol,
            kind=security.kind,
            currency=security.currency,
            currency_source=None if security.currency is None else security.currency_source,
            price_unit=security.price_unit,
            ticker=ticker,
            ticker_origin=origin,
            no_ticker=security.no_ticker,
            unit_changed=needs_reset(security, ticker),
            last_price_date=last.day if last else None,
            last_price_sources=last.sources if last else [],
            last_price=last.price.close if last else None,
            last_price_unit=last.price.unit if last else None,
            last_price_currency=last.price.currency if last else None,
            abroad_prices=abroad,
            checked=checked.get(security.id, []),
            overruled_currencies=overruled.get(security.id, []),
        ))  # fmt: skip
    return out


@router.get("/securities", operation_id="listSecurities")
def list_securities(session: SessionDep, portfolio: PortfolioDep) -> list[SecurityOut]:
    ids = portfolio_security_ids(session, portfolio)
    found = session.scalars(
        select(Security)
        .where(Security.id.in_(ids), Security.kind != SecurityKind.CASH)
        .order_by(Security.id)
    ).all()
    return securities_out(session, portfolio, found, early_cuts(session, portfolio.id))


@router.patch(
    "/securities/{security_id}",
    dependencies=[AdminOnly, NoRebuild],
    operation_id="updateSecurity",
)
def update_security(
    security_id: Id,
    body: SecurityPatch,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
) -> SecurityOut:
    """Set or clear the ticker, set the currency of a security whose currency is unknown or
    was picked by hand (one a report states answers `currency_known`), and answer (or undo) that
    it has no Yahoo ticker (old#565; a ticker set clears that answer).
    Prices fetched with the old ticker are dropped. They stay when the symbol in use is still the
    same one, unless its unit changed (`unit_changed`): then sending it again is the reset. The
    next market data refresh fetches the new prices. Securities are shared: this applies to every
    portfolio holding it."""
    security = _security(session, portfolio, security_id)
    if "currency" in body.model_fields_set and body.currency is not None:
        currency = currency_code(body.currency)
        if (
            security.currency is not None
            and security.currency != currency
            and security.currency_source is CurrencySource.REPORT
        ):  # a report stated it: only another report changes it
            raise ApiError(409, "currency_known", "a report states the security's currency")
        if security.currency != currency:  # unknown, or the user's own pick being corrected
            security.currency = currency
            security.currency_source = CurrencySource.MANUAL
    if "no_ticker" in body.model_fields_set and body.no_ticker is not None:
        security.no_ticker = body.no_ticker  # shared, like the ticker (old#565)
    if "ticker" in body.model_fields_set:
        try:
            set_ticker(session, security, body.ticker)
        except PriceError as e:
            raise ApiError(422, "bad_ticker", str(e)) from None
    session.commit()
    [out] = securities_out(session, portfolio, [security])
    return out


@router.post(
    "/securities/{security_id}/prices",
    dependencies=[AdminOnly, NoRebuild],
    operation_id="addSecurityPrice",
    status_code=201,
)
def add_price(
    security_id: Id, body: PriceIn, session: WritableSessionDep, portfolio: WritablePortfolioDep
) -> PriceOut:
    """A manual price for a day (replacing the earlier manual one for that day), in the
    security's currency. Securities are shared: every portfolio holding it sees the price. One over
    20x off the stored price nearest its day (the wrong unit, most likely) answers unit_mismatch,
    with that price in the details, unless the body confirms it."""
    security = _security(session, portfolio, security_id)
    try:
        price = set_manual_price(
            session, security, body.date, Decimal(body.close), body.unit, body.confirm
        )
    except UnitMismatchError as e:
        nearest = e.nearest
        raise ApiError(
            422,
            "unit_mismatch",
            str(e),
            {
                "nearest_date": nearest.date.isoformat(),
                "nearest_close": str(nearest.close),
                "nearest_unit": nearest.unit.value,
                "nearest_currency": nearest.currency,
                "agorot": e.agorot,
            },
        ) from None
    except PriceDateError as e:
        raise ApiError(422, "future_date" if e.future else "bad_date", str(e)) from None
    except PriceError as e:
        raise ApiError(422, "bad_price", str(e)) from None
    session.commit()
    return PriceOut.model_validate(price)


def _splits(session: Session, security: Security) -> list[SecuritySplit]:
    return list(
        session.scalars(
            select(SecuritySplit)
            .where(SecuritySplit.security_id == security.id)
            .order_by(SecuritySplit.date)
        )
    )


@router.get("/securities/{security_id}/splits", operation_id="listSecuritySplits")
def list_splits(security_id: Id, session: SessionDep, portfolio: PortfolioDep) -> list[SplitOut]:
    """The stock splits stored for the security: Yahoo's and the ones recorded by hand."""
    security = _security(session, portfolio, security_id)
    return [SplitOut.model_validate(s) for s in _splits(session, security)]


@router.post(
    "/securities/{security_id}/splits",
    dependencies=[AdminOnly, NoRebuild],
    operation_id="addSecuritySplit",
    status_code=201,
)
def add_split(
    security_id: Id, body: SplitIn, session: WritableSessionDep, portfolio: WritablePortfolioDep
) -> SplitOut:
    """Record (or replace) a split by hand: `ratio` new units per old one (100 for 1:100, 0.1 for
    a reverse split), from `date`, the first day trading at the new terms. Never removed by a
    refresh. A day the price source lists a split for keeps it (another ratio answers
    split_listed); a coin or currency answers split_not_supported. Securities are shared:
    every portfolio holding it sees it."""
    security = _security(session, portfolio, security_id)
    for attempt in (1, 2):
        try:
            set_manual_split(session, security, body.date, Decimal(body.ratio))
            session.commit()
            break
        except PriceDateError as e:
            raise ApiError(422, "future_date" if e.future else "bad_date", str(e)) from None
        except SplitRefused as e:
            raise ApiError(422, e.code, str(e)) from None
        except PriceError as e:
            raise ApiError(422, "bad_split", str(e)) from None
        except IntegrityError:  # another request recorded the same day first: look again
            session.rollback()
            if attempt == 2:
                raise ApiError(
                    409, "split_conflict", "another request is recording this split"
                ) from None
    split = session.get(SecuritySplit, (security.id, body.date))
    assert split is not None
    return SplitOut.model_validate(split)


@router.delete(
    "/securities/{security_id}/splits/{day}",
    dependencies=[AdminOnly, NoRebuild],
    operation_id="removeSecuritySplit",
    status_code=204,
)
def remove_split(
    security_id: Id,
    day: date,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
) -> None:
    """Remove a split recorded by hand (a fetched one is Yahoo's, not removable here)."""
    security = _security(session, portfolio, security_id)
    try:
        remove_manual_split(session, security, day)
    except PriceError as e:
        raise ApiError(404, "split_not_found", str(e)) from None
    session.commit()


# Fund details: the resolver's figures for today, and the manual entry that outranks every other
# source. Securities are shared across portfolios, so a manual entry applies to all of them.


def _fund(session: Session, portfolio: Portfolio, security_id: int) -> Security:
    security = _security(session, portfolio, security_id)
    if security.kind not in FUND_KINDS:
        raise ApiError(422, "not_a_fund", "only an ETF or a fund has fund details")
    return security


def _percent(text: str | None, code: str, low: Decimal, high: Decimal) -> Decimal | None:
    try:
        return percent(text, code, low, high)
    except FactError as e:
        raise ApiError(422, e.code, str(e)) from None


def fund_details(session: Session, portfolio: Portfolio, security: Security) -> FundDetailsOut:
    day = local_today()
    facts = FundFacts(session, portfolio.id)
    row = session.get(FundMetadata, security.id)
    manual = None
    if row is not None and row.is_manual:
        manual = FundManualOut(
            fee_pct=row.ter_pct if row.ter_pct is not None else row.mgmt_fee_pct,
            equity_exposure_pct=row.equity_exposure_pct,
            fx_exposure_pct=row.fx_exposure_pct,
            bond_exposure_pct=row.bond_exposure_pct,
            source_url=row.source_url,
            as_of=row.as_of,
        )
    return FundDetailsOut(
        security_id=security.id,
        kind=security.kind,
        day=day,
        fee=figure_out(facts.fee(security.id, day)),
        equity=figure_out(facts.equity(security.id, day)),
        fx=figure_out(facts.fx(security.id, day)),
        bonds=figure_out(facts.bonds(security.id, day)),
        manual=manual,
    )


@router.get("/securities/{security_id}/fund", operation_id="getFundDetails")
def get_fund_details(
    security_id: Id, session: SessionDep, portfolio: PortfolioDep
) -> FundDetailsOut:
    """An ETF's or fund's yearly fee and equity, FX and bond exposure for today, each with its
    basis (manual, the issuer, Funder, Yahoo, Maya fee history, TASE list, band, classification or
    the default for its kind) and whether it is an estimate. A figure no source has is null:
    unknown, never 0. Only for the fund kinds (otherwise 422 not_a_fund)."""
    return fund_details(session, portfolio, _fund(session, portfolio, security_id))


@router.put(
    "/securities/{security_id}/fund",
    dependencies=[AdminOnly, NoRebuild],
    operation_id="setFundDetails",
)
def set_fund_details(
    security_id: Id,
    body: FundManualIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
) -> FundDetailsOut:
    """Save the manual entry (replacing the earlier one): the fund's total yearly fee (for an
    Israeli mutual fund, management plus trustee; stored in `ter_pct`, which the resolver reads as
    the whole fee), equity, FX and bond exposure, the source link and its date. A blank field is no
    manual figure, so the next source answers for it. Securities are shared: every portfolio
    holding the fund sees it."""
    security = _fund(session, portfolio, security_id)
    fee = _percent(body.fee_pct, "bad_fee", Decimal(0), FEE_MAX)
    equity = _percent(body.equity_exposure_pct, "bad_exposure", -EXPOSURE_LIMIT, EXPOSURE_LIMIT)
    fx = _percent(body.fx_exposure_pct, "bad_exposure", -EXPOSURE_LIMIT, EXPOSURE_LIMIT)
    bonds = _percent(body.bond_exposure_pct, "bad_exposure", -EXPOSURE_LIMIT, EXPOSURE_LIMIT)
    url = (body.source_url or "").strip() or None
    if url is not None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ApiError(422, "bad_url", "the source link must start with http:// or https://")
    if body.as_of is not None and body.as_of > local_today():
        raise ApiError(422, "future_date", "the date is in the future")
    if fee is None and equity is None and fx is None and bonds is None:
        raise ApiError(422, "empty_entry", "enter at least one figure, or clear the entry")
    for attempt in (1, 2):  # another request may insert the row between the look and the save
        row = session.get(FundMetadata, security.id)
        if row is None:
            row = FundMetadata(security_id=security.id)
            session.add(row)
        row.mgmt_fee_pct = None  # the fee is the whole yearly fee, in ter_pct
        row.ter_pct = fee
        row.equity_exposure_pct = equity
        row.fx_exposure_pct = fx
        row.bond_exposure_pct = bonds
        row.source_url = url
        row.as_of = body.as_of
        row.is_manual = True
        try:
            session.commit()
            break
        except IntegrityError:
            session.rollback()
            if attempt == 2:
                raise
    return fund_details(session, portfolio, security)


@router.delete(
    "/securities/{security_id}/fund",
    dependencies=[AdminOnly, NoRebuild],
    operation_id="clearFundDetails",
)
def clear_fund_details(
    security_id: Id, session: WritableSessionDep, portfolio: WritablePortfolioDep
) -> FundDetailsOut:
    """Delete the manual entry: the other sources answer again."""
    security = _fund(session, portfolio, security_id)
    row = session.get(FundMetadata, security.id)
    if row is not None and row.is_manual:
        session.delete(row)
        session.commit()
    return fund_details(session, portfolio, security)


# Classification: what tik derives for a security and the user's tag over it. Securities are
# shared across portfolios, so a tag applies to every portfolio holding the security.

MANAGER_MAX = 100


def _classification_out(res: Resolved) -> ClassificationOut:
    return ClassificationOut(
        classes=[ClassPartOut(asset_class=c, pct=p) for c, p in res.classes.items()],
        asset_class=res.asset_class,
        region=res.region,
        style=res.style,
        manager=ManagerOut(
            kind=res.manager.kind, name=res.manager.name, institution=res.manager.institution
        ),
        guaranteed=res.guaranteed,
        class_source=res.class_source,
        region_source=res.region_source,
        style_source=res.style_source,
        manager_source=res.manager_source,
        estimated=res.estimated,
        as_of=res.as_of,
    )


def classification_details(
    session: Session, portfolio: Portfolio, security: Security
) -> ClassificationDetailsOut:
    day = local_today()
    classifier = Classifier(session, FundFacts(session, portfolio.id))
    derived = classifier.derived(security.id, day)
    row = classifier.manual(security.id)
    manual = None
    if row is not None:
        manual = ClassificationManualOut(asset_class=row.asset_class, guaranteed=row.guaranteed,
                                         region=row.region, style=row.style,
                                         manager=row.manager)  # fmt: skip
    look = None
    if derived.class_source is Source.LOOK_THROUGH:
        look = LookThroughOut(
            classes=[ClassPartOut(asset_class=c, pct=p) for c, p in derived.classes.items()],
            estimated=derived.estimated,
            as_of=derived.as_of,
        )
    return ClassificationDetailsOut(
        security_id=security.id,
        kind=security.kind,
        derived=_classification_out(derived),
        manual=manual,
        effective=_classification_out(classifier.effective(security.id, day)),
        look_through=look,
    )


@router.get("/securities/{security_id}/classification", operation_id="getClassification")
def get_classification(
    security_id: Id, session: SessionDep, portfolio: PortfolioDep
) -> ClassificationDetailsOut:
    """A security's asset class (as parts: a fund is looked through), region, style and manager,
    as tik derives them, the user's tag where there is one, and the result (the tag wins per
    dimension). A 404 when the portfolio doesn't hold the security."""
    return classification_details(session, portfolio, _security(session, portfolio, security_id))


@router.put(
    "/securities/{security_id}/classification",
    dependencies=[AdminOnly, NoRebuild],
    operation_id="setClassification",
)
def set_classification(
    security_id: Id,
    body: ClassificationManualIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
) -> ClassificationDetailsOut:
    """Save the tag (replacing the earlier one): a null field is no override, so the derived
    value counts. A tag with every field null and `guaranteed` false removes it. A class tag
    wins over the fund's look-through and over a manual equity percent: it feeds the stock
    share (stocks 100%, any other class 0%). Securities are shared: every portfolio holding it
    sees the tag. Errors: bad_class, bad_region, bad_style (`unclassified` is not a choice),
    guaranteed_not_bonds, bad_manager (blank, or over 100 characters)."""
    security = _security(session, portfolio, security_id)
    if body.asset_class is AssetClass.UNCLASSIFIED:
        raise ApiError(422, "bad_class", "unclassified is not a class to choose")
    if body.region is Region.UNCLASSIFIED:
        raise ApiError(422, "bad_region", "unclassified is not a region to choose")
    if body.style is Style.UNCLASSIFIED:
        raise ApiError(422, "bad_style", "unclassified is not a style to choose")
    if body.guaranteed and body.asset_class is not AssetClass.BONDS:
        raise ApiError(422, "guaranteed_not_bonds", "only bonds can be marked guaranteed")
    manager = None
    if body.manager is not None:
        manager = body.manager.strip()
        if not manager or len(manager) > MANAGER_MAX:
            raise ApiError(422, "bad_manager", f"the manager is 1 to {MANAGER_MAX} characters")
    row = session.get(SecurityClassification, security.id)
    empty = (body.asset_class is None and body.region is None and body.style is None
             and manager is None and not body.guaranteed)  # fmt: skip
    if empty:
        if row is not None:
            session.delete(row)
            session.commit()
        return classification_details(session, portfolio, security)
    for attempt in (1, 2):  # another request may insert the row between the look and the save
        row = session.get(SecurityClassification, security.id)
        if row is None:
            row = SecurityClassification(security_id=security.id)
            session.add(row)
        row.asset_class = body.asset_class
        row.region = body.region
        row.style = body.style
        row.guaranteed = body.guaranteed
        row.manager = manager
        row.updated_at = datetime.now(UTC)
        try:
            session.commit()
            break
        except IntegrityError:
            session.rollback()
            if attempt == 2:
                raise
    return classification_details(session, portfolio, security)


# What people suggest for a shared security (#308): an admin decides (`api/routes/admin.py`).


def fact_out(fact: Fact) -> FactOut:
    return FactOut(value=fact.value, day=fact.day, unit=fact.unit, currency=fact.currency)


def links_out(urls: Iterable[str]) -> list[SourceLinkOut]:
    return [SourceLinkOut(url=u, domain=suggestions.domain(u)) for u in urls]


def _suggestions_out(
    session: Session, portfolio: Portfolio, user: User, security: Security
) -> SuggestionsOut:
    choices = {f: list(codes) for f, codes in shared_facts.CHOICES.items()}
    return SuggestionsOut(
        fields=shared_facts.offered(session, security),
        choices=choices,
        managers=list(managers()),
        mine=[
            SuggestionOut(
                id=s.id, field=s.field, suggested=fact_out(s.fact), link=s.url, reason=s.reason,
                sent_at=s.sent_at, status=s.seen.value,
            )
            for s in suggestions.sent_by(
                session, user.id, datetime.now(UTC), portfolio_id=portfolio.id,
                security_id=security.id,
            )
        ],
        approved=[
            ApprovedFactOut(field=a.field, value=fact_out(a.fact), links=links_out(a.urls))
            for a in suggestions.approved(
                session, security, portfolio.id, user.id, user.is_admin
            )
        ],
    )  # fmt: skip


@router.get("/securities/{security_id}/suggestions", operation_id="listSuggestions")
def list_suggestions(
    security_id: Id, session: SessionDep, portfolio: PortfolioDep, user: UserDep
) -> SuggestionsOut:
    """What may be suggested for the security, what the signed-in person suggested from this
    portfolio, and which values in use an admin approved."""
    return _suggestions_out(session, portfolio, user, _security(session, portfolio, security_id))


@router.post(
    "/securities/{security_id}/suggestions",
    dependencies=[NoRebuild],
    operation_id="suggestSecurityFact",
    status_code=201,
)
def suggest(
    security_id: Id,
    body: SuggestionIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    user: WritableUserDep,
) -> SuggestionsOut:
    """Suggest a value for a fact that every portfolio shares. Nothing changes until an admin
    accepts it. Errors: those of the admin's own forms, `bad_link`, `unknown_manager`,
    `day_not_needed` (a price from before the portfolio held the security), `already_known`,
    `declined` (the same value with the same source) and `too_many_open` (20 for each person).
    `replaces` takes back one of theirs that waits, only when this one is taken (its errors: those
    of `withdrawSuggestion`)."""
    security = _held_for_suggestion(session, portfolio, user, security_id)
    if body.replaces is not None:
        _of_security(session, portfolio, user, security_id, body.replaces)
    try:
        suggestions.send(
            session, user.id, portfolio.id, security, body.field, body.value, body.link,
            body.reason, datetime.now(UTC), day=body.day, unit=body.unit, replaces=body.replaces,
        )  # fmt: skip
    except FactError as e:
        raise ApiError(422, e.code, str(e)) from None
    except suggestions.NotWaitingError:
        raise _not_waiting() from None
    session.commit()
    return _suggestions_out(session, portfolio, user, security)


def _held_for_suggestion(
    session: Session, portfolio: Portfolio, user: User, security_id: int
) -> Security:
    """The security, with the person and it held, for a manager's own suggestion."""
    _security(session, portfolio, security_id)
    lock_user(session, user.id)
    lock_securities(session, security_id)
    session.expire_all()
    security = _security(session, portfolio, security_id)
    if not access.still_manages(session, user, portfolio):
        raise ApiError(403, "forbidden", "you can view this portfolio but not change it")
    return security


def _of_security(
    session: Session, portfolio: Portfolio, user: User, security_id: int, sent_id: int
) -> None:
    if suggestions.securities_of(session, user.id, portfolio.id, [sent_id]) != {security_id}:
        raise ApiError(404, "suggestion_not_found", f"no suggestion {sent_id} of yours")


def _not_waiting() -> ApiError:
    return ApiError(409, "suggestion_not_waiting", "it doesn't wait any more")


@router.delete(
    "/securities/{security_id}/suggestions/{suggestion_id}",
    dependencies=[NoRebuild],
    operation_id="withdrawSuggestion",
)
def withdraw_suggestion(
    security_id: Id,
    suggestion_id: Id,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    user: WritableUserDep,
) -> SuggestionsOut:
    """Take back what the signed-in person suggested from this portfolio, while it shows as waiting
    (`suggestion_id`: its id in `mine`). The answer is the same whoever else suggested it and
    whatever an admin did. Errors: `suggestion_not_found` (404), `suggestion_not_waiting` (409)."""
    security = _held_for_suggestion(session, portfolio, user, security_id)
    _of_security(session, portfolio, user, security_id, suggestion_id)
    try:
        suggestions.withdraw(session, user.id, portfolio.id, suggestion_id, datetime.now(UTC))
    except suggestions.NotWaitingError:
        raise _not_waiting() from None
    session.commit()
    return _suggestions_out(session, portfolio, user, security)
