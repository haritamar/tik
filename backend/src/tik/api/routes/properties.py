"""Properties: adding one, its details, and the values it was worth on a day. Reads for every
member; writes for managers. See docs/plan/11-api.md."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Query, UploadFile
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik import proposals, sent_files
from tik.access import lock_portfolio
from tik.analytics.comparable_sales import Part, Sale
from tik.analytics.flows import View
from tik.analytics.loan_interest import InterestBasis, LoanInterest, last_due
from tik.analytics.loans import prepared_years
from tik.analytics.market import Market
from tik.analytics.property_returns import Figures, Standing, property_figures, try_value
from tik.analytics.property_value import (
    FOR_PURCHASE,
    PropertyEstimate,
    load_home,
    missing_notices,
    suggested_notices,
)
from tik.analytics.returns import Return
from tik.api.analytics_schemas import PropertyEstimateOut, ReturnOut
from tik.api.deps import (
    DatabaseDep,
    PortfolioDep,
    SessionDep,
    SettingsDep,
    WritablePortfolioDep,
    WritableSessionDep,
)
from tik.api.errors import ApiError, FileApiError, not_found
from tik.api.figures_cache import cached
from tik.api.guard import NoRebuild
from tik.api.import_queue import kick_if_work
from tik.api.property_schemas import (
    AddressAnswerIn,
    CashOnCashOut,
    IndexAreaOut,
    MortgageMonthOut,
    MortgageOut,
    MortgageYearOut,
    PlacesOut,
    PropertiesFiguresOut,
    PropertyFiguresOut,
    PropertyIn,
    PropertyLocationOut,
    PropertyOut,
    PropertyPatch,
    PropertyPeriodOut,
    PropertyTrialIn,
    PropertyTrialOut,
    PropertyValueIn,
    PropertyValueOut,
    PurchaseCostIn,
    PurchaseCostOut,
    PurchasePaymentIn,
    PurchasePaymentOut,
    SalesFileOut,
    SalesIn,
    SalesSaveIn,
    TownOut,
    TrialDifferenceOut,
    TrialFiguresOut,
    TrialPointOut,
)
from tik.api.routes.analytics import summary_figures
from tik.api.schemas import MAX_ID, ComparisonOut, Id
from tik.config import Settings
from tik.db.enums import AddressCheck, PaidBy, PropertyItem, SentKind, SentStatus
from tik.db.models import Account, Portfolio, Property, PropertyValue, Transaction
from tik.file_codes import FileCode
from tik.importers.tax_sales import MAX_BYTES, SalesFileError
from tik.ingest.queue import mark_previews_due
from tik.ingest.raw_store import raw_store
from tik.ingest.sales_file import COUNTRY, match, read_sales
from tik.marketdata.geocode import ask
from tik.marketdata.house_index import FHFA, ISRAELI, NATIONAL
from tik.marketdata.house_places import places, series_of_town
from tik.marketdata.streets import unlisted
from tik.properties import (
    DETAILS,
    PropertyError,
    Value,
    add_property,
    after_added,
    check_area,
    check_parcel,
    compare_sales,
    delete_property,
    delete_value,
    hold,
    index_of,
    nadlan_page,
    nadlan_url,
    release_files,
    rows_of,
    save_sales,
    set_costs,
    set_details,
    set_payments,
    set_start,
    set_value,
    tried_value,
    values_of,
)
from tik.reconcile.freshness import local_today
from tik.reconcile.typed_rows import (
    Cost,
    Payment,
    costs_of,
    is_typed,
    payments_of,
    purchase_day,
    replace_costs,
    replace_payments,
    stated_by_file,
)

router = APIRouter(tags=["properties"])


CONFLICTS = {
    "purchase_exists", "value_exists", "last_value", "has_rows", "rows_before",
    "sales_unanswered", "estimate_changed",
}  # fmt: skip


def _refused(e: PropertyError) -> ApiError:
    return ApiError(409 if e.code in CONFLICTS else 422, e.code, str(e))


def _save(session: Session) -> None:
    try:
        session.commit()
    except IntegrityError as e:  # another request changed the property in between
        session.rollback()
        raise ApiError(409, "property_changed", "it changed at the same time: try again") from e


def _details(session: Session, portfolio_id: int, account_id: int) -> Property:
    account = session.get(Account, account_id)
    details = session.get(Property, account_id)
    if details is None or account is None or account.portfolio_id != portfolio_id:
        raise not_found("property", account_id)
    return details


def writable_details(
    account_id: Id, session: WritableSessionDep, portfolio: WritablePortfolioDep
) -> Property:
    return _details(session, portfolio.id, account_id)


WritablePropertyDep = Annotated[Property, Depends(writable_details)]


def _preview_again(db: DatabaseDep, settings: SettingsDep) -> Callable[[], None]:
    return partial(kick_if_work, None, db, settings)


# Called after a commit that changes what the previews of waiting files say.
PreviewAgainDep = Annotated[Callable[[], None], Depends(_preview_again)]


def _value(session: Session, details: Property, value_id: int) -> PropertyValue:
    value = session.get(PropertyValue, value_id)
    if value is None or value.account_id != details.account_id:
        raise not_found("value", value_id)
    return value


def _location(details: Property) -> PropertyLocationOut:
    sure = details.address_check is AddressCheck.CONFIRMED
    # A lookup that is on its way or found something is what the user hears of instead.
    unanswered = details.address_check in (None, AddressCheck.NOT_FOUND, AddressCheck.FAILED)
    similar = None
    if unanswered and details.country == "IL" and details.city and details.street:
        similar = unlisted(details.city, details.street)
    return PropertyLocationOut(
        check=details.address_check, matched=details.matched_address,
        latitude=details.latitude if sure else None,
        longitude=details.longitude if sure else None,
        street_unlisted=similar is not None, similar_streets=list(similar or ()),
    )  # fmt: skip


def _out(session: Session, details: Property) -> PropertyOut:
    account = session.get_one(Account, details.account_id)
    rows = session.scalars(select(Transaction).where(Transaction.account_id == account.id)).all()
    home = load_home(session, account, rows)
    bought = purchase_day(session, account.id)
    found = None if home is None else PropertyEstimate.of(account.id, home, local_today())
    return PropertyOut(
        account_id=account.id, name=account.display_name, country=details.country,
        currency=account.base_currency, city=details.city, street=details.street,
        area_sqm=details.area_sqm, occupancy=details.occupancy,
        has_mortgage=details.has_mortgage, index_series=details.index_series,
        costs=[PurchaseCostOut(id=c.id, amount=c.amount, date=c.date, kind=c.kind)
               for c in costs_of(session, account.id)],
        payments=[PurchasePaymentOut(id=p.id, date=p.date or bought, amount=p.amount,
                                     paid_by=p.paid_by or PaidBy.OWNER)
                  for p in payments_of(session, account.id) if bought is not None],
        payments_in_rows=stated_by_file(session, account.id, PropertyItem.PURCHASE_PAYMENT),
        paid_days_in_rows=sorted({t.value_date for t in rows
                                  if t.property_item in FOR_PURCHASE and not is_typed(t)}),
        to_pay=None if home is None or not home.payments else home.to_seller(local_today()),
        nadlan_url=nadlan_url(details.nadlan_page), land_parcel=details.land_parcel,
        location=_location(details),
        values=[PropertyValueOut.model_validate(v) for v in values_of(session, account.id)],
        estimate=None if found is None else PropertyEstimateOut.of(found),
        mortgage=None if home is None or home.interest is None
        else _mortgage(home.interest, details.notices_dismissed_to,
                       prepared_years(session, account.id)),
        rows=rows_of(session, account.id),
    )  # fmt: skip


def _mortgage(interest: LoanInterest, dismissed_to: date | None, prepared: set[int]) -> MortgageOut:
    years = [
        MortgageYearOut(
            year=y.year, statement=y.statement, prepared=y.year in prepared,
            months=[MortgageMonthOut(month=m.month, paid=m.paid, interest=m.interest,
                                     basis=m.basis) for m in y.months],
            paid=y.paid, principal=y.principal, indexation=y.indexation, interest=y.interest,
            fees=y.fees, rest=y.rest,
            rest_months=sum(m.basis is InterestBasis.UNKNOWN for m in y.months),
            difference=y.difference,
        )
        for y in reversed(interest.years(last_due(local_today())))
    ]  # fmt: skip
    missing = suggested_notices(interest, dismissed_to, local_today())
    return MortgageOut(years=years, missing_notices=missing)


def _given(body: PropertyValueIn) -> Value:
    return Value(body.date, Decimal(body.amount), body.kind, body.month_only)


def _costs(given: list[PurchaseCostIn]) -> list[Cost]:
    return [Cost(Decimal(c.amount), c.date, c.kind) for c in given]


def _payments(given: list[PurchasePaymentIn]) -> list[Payment]:
    return [Payment(p.date, Decimal(p.amount), p.paid_by) for p in given]


def _area(text: str | None) -> Decimal | None:
    return None if text is None else check_area(Decimal(text))


def _page(country: str, link: str | None) -> str | None:
    return None if link is None else nadlan_page(country, link)


def _parcel(country: str, text: str | None) -> str | None:
    return None if text is None else check_parcel(country, text)


@router.get("/properties", operation_id="listProperties")
def list_properties(session: SessionDep, portfolio: PortfolioDep) -> list[PropertyOut]:
    """The portfolio's properties, with their values and what each is worth today."""
    found = session.scalars(
        select(Property)
        .join(Account, Account.id == Property.account_id)
        .where(Account.portfolio_id == portfolio.id)
        .order_by(Property.account_id)
    )
    return [_out(session, details) for details in found.all()]


def _return(r: Return | None) -> ReturnOut | None:
    return None if r is None else ReturnOut(
        rate=r.rate, annualized=r.annualized, days=r.days, cumulative=r.cumulative)  # fmt: skip


def _figures_out(account_id: int, f: Figures) -> PropertyFiguresOut:
    return PropertyFiguresOut(
        account_id=account_id, value_ils=f.value_ils, owed_ils=f.owed_ils,
        to_seller_ils=f.to_seller_ils,
        equity_ils=None if f.value_ils is None or f.owed_ils is None else f.value_ils - f.owed_ils,
        cash_on_cash=None if f.cash_on_cash is None
        else CashOnCashOut.model_validate(f.cash_on_cash),
        periods=[PropertyPeriodOut.model_validate(p) for p in f.periods],
        first_value=f.first_value, put_in=f.put_in, change=f.change, net_rent=f.net_rent,
        income_tax=f.income_tax,
        purchase_costs=f.purchase_costs, costs_in_rows=f.costs_in_rows, last_rent=f.last_rent,
        held=f.held, xirr=_return(f.xirr), xirr_ils=_return(f.xirr_ils),
        missing_rate=f.missing_rate,
    )  # fmt: skip


@router.get("/analytics/properties", operation_id="getPropertyFigures")
def property_returns(session: SessionDep, portfolio: PortfolioDep) -> PropertiesFiguresOut:
    """What the properties are worth and owe together, and each one's own return by year."""
    return cached(
        session, portfolio.id, "properties", {}, PropertiesFiguresOut,
        lambda: _compute_figures(session, portfolio),
    )  # fmt: skip


def _compute_figures(session: Session, portfolio: Portfolio) -> PropertiesFiguresOut:
    end = date.today()
    market = Market(session, portfolio.id)
    accounts = session.scalars(
        select(Account)
        .join(Property, Property.account_id == Account.id)
        .where(Account.portfolio_id == portfolio.id)
        .order_by(Account.id)
    ).all()
    found = [_figures_out(a.id, f) for a in accounts
             if (f := property_figures(a, market, end)) is not None]  # fmt: skip
    return PropertiesFiguresOut(
        end=end, value=sum((f.value_ils for f in found if f.value_ils is not None), Decimal(0)),
        owed=sum((f.owed_ils for f in found if f.owed_ils is not None), Decimal(0)),
        equity=sum((f.equity_ils for f in found if f.equity_ils is not None), Decimal(0)),
        left_out=[f.account_id for f in found if f.value_ils is None], properties=found,
    )  # fmt: skip


@router.post("/properties/{account_id}/trial", operation_id="tryPropertyValue")
def try_property_value(
    account_id: Id, body: PropertyTrialIn, session: SessionDep, portfolio: PortfolioDep
) -> PropertyTrialOut:
    """What another value would make of the property's figures and of net worth, beside what they
    are. Saves nothing, so every member may ask. A POST, to keep the amount out of the address.
    Errors (422): bad_amount, future_date, before_start (its purchase, or first known value),
    bad_percentage, no_purchase (a percentage needs the price), not_started."""
    portfolio_id, end = portfolio.id, date.today()
    details = _details(session, portfolio_id, account_id)
    home = load_home(session, session.get_one(Account, account_id))
    if home is None:  # pragma: no cover - it keeps at least one value
        raise not_found("property", account_id)
    try:
        value = tried_value(details, home, end, body.day, _decimal(body.amount),
                            _decimal(body.below_market))  # fmt: skip
    except PropertyError as e:
        raise _refused(e) from e
    # Net worth as Home shows it. First, as it may end the session's transaction.
    summary = summary_figures(session, portfolio, None, "ILS", View.NET, None)
    counted = any(line.account_id == account_id for line in summary.lines)
    total = summary.total.value if summary.total is not None and counted else None
    found = try_value(session.get_one(Account, account_id), Market(session, portfolio_id), end,
                      value)  # fmt: skip
    now, tried = found.now, found.tried

    def out(s: Standing) -> TrialFiguresOut:
        # The other accounts don't move with it, so only its own part of the total changes.
        moved = _minus(s.counted, now.counted)
        return TrialFiguresOut(
            value=s.value, equity=s.equity, xirr=_return(s.xirr),
            net_worth=None if total is None or moved is None else total + moved,
        )  # fmt: skip

    rate, was = (None if s.xirr is None else s.xirr.rate for s in (tried, now))
    return PropertyTrialOut(
        end=end, day=value.day, amount=value.amount, gain_on_day=found.gain,
        now=out(now), trial=out(tried),
        difference=TrialDifferenceOut(
            value=tried.value - now.value, equity=_minus(tried.equity, now.equity),
            xirr=None if rate is None or was is None else rate - was,
            net_worth=None if total is None else _minus(tried.counted, now.counted),
        ),
        points=[TrialPointOut(day=d, now=a, trial=b) for d, a, b in found.points],
    )  # fmt: skip


def _decimal(text: str | None) -> Decimal | None:
    return None if text is None else Decimal(text)


def _minus(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    return None if a is None or b is None else a - b


@router.get("/properties/places", operation_id="listPropertyPlaces")
def list_places(_portfolio: PortfolioDep) -> PlacesOut:
    """The places with a house-price index: Israel's towns, each with its series, and the American
    metropolitan areas. `national` is the series for an Israeli property whose town isn't here."""
    known = places()
    return PlacesOut(
        towns=[TownOut(he=he, en=en, series=series_of_town(he) or NATIONAL)
               for he, en, _ in known["towns"]],
        areas=[IndexAreaOut(series=f"{FHFA}:{code}", name=name)
               for code, name in sorted(known["areas"].items(), key=lambda a: a[1])],
        national=NATIONAL, israeli=sorted(ISRAELI),
    )  # fmt: skip


@router.post(
    "/properties", dependencies=[NoRebuild], status_code=201, operation_id="createProperty"
)
def create_property(
    body: PropertyIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    preview_again: PreviewAgainDep,
) -> PropertyOut:
    """Add a property, starting at its purchase or at a value known on a day. Errors (422):
    unknown_city (an Israeli town tik doesn't know, when no `index_series` is given),
    unknown_index, bad_amount, bad_area, bad_costs, bad_link, bad_parcel, costs_without_purchase,
    bad_payment, payments_without_purchase, payments_above_price,
    future_date, too_early, before_purchase (the current value)."""
    try:
        details = add_property(
            session, portfolio, name=body.name, country=body.country, occupancy=body.occupancy,
            first=_given(body.first_value), today=local_today(), city=body.city,
            street=body.street, area_sqm=_area(body.area_sqm), has_mortgage=body.has_mortgage,
            index_series=body.index_series if "index_series" in body.model_fields_set
            else index_of(body.country, body.city),
        )  # fmt: skip
        set_costs(session, details, _costs(body.costs), local_today())
        set_payments(session, details, _payments(body.payments), local_today())
        details.nadlan_page = _page(details.country, body.nadlan_link)
        details.land_parcel = _parcel(details.country, body.land_parcel)
        if body.current_value is not None:
            set_value(session, details, _given(body.current_value), local_today())
    except PropertyError as e:
        raise _refused(e) from e
    after_added(session, details)
    _save(session)
    preview_again()
    return _out(session, details)


@router.patch("/properties/{account_id}", dependencies=[NoRebuild], operation_id="updateProperty")
def update_property(
    body: PropertyPatch,
    session: WritableSessionDep,
    details: WritablePropertyDep,
    preview_again: PreviewAgainDep,
) -> PropertyOut:
    """Change a property's details, all or none. A new city moves it to that city's index unless
    `index_series` is given too. A purchase before the known value the property started from
    leaves that value in place; a start that is no purchase drops the purchase costs. Errors:
    unknown_city, unknown_index, bad_area, bad_costs, bad_link (not an address's page on
    nadlan.gov.il, or not in Israel), bad_parcel (likewise), costs_without_purchase, bad_payment,
    payments_without_purchase, payments_above_price (also when the price
    is lowered below them), typed_payments_above_price (the price is lowered below those typed
    while a file's count instead: send them corrected too), occupancy_required, and a value's
    (422); rows_before, value_exists (409)."""
    given = body.model_fields_set
    account = session.get_one(Account, details.account_id)
    account_id, portfolio_id = account.id, account.portfolio_id
    # An approval of proposed details holds this lock from checking what they are now to changing
    # them. What was read before it may be old, also of what the typed rows rest on.
    hold(session, details)
    session.expire_all()
    details = _details(session, portfolio_id, account_id)
    account = session.get_one(Account, account_id)
    try:
        costs = None if body.costs is None else _costs(body.costs)
        payments = None if body.payments is None else _payments(body.payments)
        # The old payments don't hold back a lower price given with new ones.
        if costs is not None:
            replace_costs(session, details.account_id, [])
        if payments is not None:
            replace_payments(session, details.account_id, [])
        if body.first_value is not None:
            set_start(session, details, _given(body.first_value), local_today())
            proposals.end_changed_corrections(session, portfolio_id)
            mark_previews_due(session, account.portfolio_id, accounts=[account.id])
        if costs is not None:
            set_costs(session, details, costs, local_today())
            # A waiting file's preview says which typed costs its own will replace.
            mark_previews_due(session, account.portfolio_id, accounts=[account.id])
        if payments is not None:
            set_payments(session, details, payments, local_today())
            mark_previews_due(session, account.portfolio_id, accounts=[account.id])
        fields: dict[str, Any] = {f: getattr(body, f) for f in given & DETAILS}
        if fields.get("area_sqm") is not None:
            fields["area_sqm"] = Decimal(fields["area_sqm"])
        if "nadlan_link" in given:
            fields["nadlan_page"] = _page(details.country, body.nadlan_link)
        if "land_parcel" in given:
            fields["land_parcel"] = _parcel(details.country, body.land_parcel)
        set_details(session, details, fields)
    except PropertyError as e:
        raise _refused(e) from e
    except IntegrityError as e:  # the same value came in from another request
        session.rollback()
        raise ApiError(409, "property_changed", "it changed at the same time: try again") from e
    _save(session)
    preview_again()
    return _out(session, details)


@router.delete(
    "/properties/{account_id}",
    dependencies=[NoRebuild],
    status_code=204,
    operation_id="deleteProperty",
)
def remove_property(
    account_id: Id,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
    preview_again: PreviewAgainDep,
    rows: Annotated[
        int, Query(ge=0, le=MAX_ID, description="the recorded rows the user agreed to delete")
    ] = 0,
) -> None:
    """Delete a property with its values, the rows recorded on it and the files they came from,
    after a backup. A file that waits for it asks again which property it is for. Error: has_rows
    (409: it has another number of recorded rows than `rows`, so the user hasn't agreed to it)."""
    # Files are saved under the portfolio's lock: what is counted is what goes.
    lock_portfolio(session, portfolio)
    session.expire_all()
    details = _details(session, portfolio.id, account_id)
    try:
        raw_files = delete_property(session, settings, details, rows=rows)
        proposals.forget_property(session, portfolio.id, account_id)
    except PropertyError as e:
        session.rollback()
        raise _refused(e) from e
    except IntegrityError as e:  # a file came in for it meanwhile
        session.rollback()
        raise ApiError(409, "property_changed", "it changed at the same time: try again") from e
    _save(session)
    preview_again()
    release_files(session, settings, raw_files)


def look_up_address(settings: Settings, details: Property) -> bool:
    """Whether it will be: an address already looked up isn't asked for again. Errors: as
    `check_address`."""
    if not settings.address_lookup:
        raise ApiError(409, "address_lookup_off", "looking addresses up is turned off")
    if details.address_check not in (None, AddressCheck.FAILED):
        return False
    if not ask(details):
        raise ApiError(422, "address_incomplete", "the address needs a street and a city")
    return True


def settle_address(session: Session, details: Property, matched: str, correct: bool) -> bool:
    """Whether `matched` was still what is suggested for this address, and is answered now. One
    statement that looks and writes: an edit of the address may come in at any moment."""
    values: dict[str, object] = {"address_check": AddressCheck.CONFIRMED}
    if not correct:
        values = {"address_check": AddressCheck.NOT_FOUND, "matched_address": None,
                  "latitude": None, "longitude": None}  # fmt: skip
    done = session.scalar(
        update(Property)
        .where(
            Property.account_id == details.account_id,
            Property.address_check == AddressCheck.SUGGESTED,
            Property.matched_address == matched,
            Property.street.is_not_distinct_from(details.street),
            Property.city.is_not_distinct_from(details.city),
        )
        .values(**values)
        .returning(Property.account_id)
        .execution_options(synchronize_session=False)
    )
    return done is not None


def address_changed() -> ApiError:
    return ApiError(409, "address_changed", "the address or its check changed: look again")


def _address_answered(session: Session, details: Property) -> None:
    portfolio_id = session.get_one(Account, details.account_id).portfolio_id
    proposals.answered(session, portfolio_id, proposals.address_subject(details.account_id))


@router.post(
    "/properties/{account_id}/address",
    dependencies=[NoRebuild],
    status_code=202,
    operation_id="checkPropertyAddress",
)
def check_address(
    session: WritableSessionDep,
    details: WritablePropertyDep,
    settings: SettingsDep,
    preview_again: PreviewAgainDep,
) -> PropertyOut:
    """Have the address looked up, if it wasn't or the lookup failed; an address already looked up
    isn't asked for again. Errors: address_incomplete (422: it needs a street and a city),
    address_lookup_off (409: TIK_ADDRESS_LOOKUP=0)."""
    if look_up_address(settings, details):
        _address_answered(session, details)
    _save(session)
    preview_again()
    return _out(session, details)


@router.put(
    "/properties/{account_id}/address",
    dependencies=[NoRebuild],
    operation_id="answerPropertyAddress",
)
def answer_address(
    body: AddressAnswerIn, session: WritableSessionDep, details: WritablePropertyDep
) -> PropertyOut:
    """Whether the suggested address is the property's. Error: address_changed (409: this isn't
    what is suggested now)."""
    if not settle_address(session, details, body.matched, body.correct):
        session.rollback()
        raise address_changed()
    _address_answered(session, details)
    _save(session)
    session.refresh(details)
    return _out(session, details)


@router.post(
    "/properties/{account_id}/values",
    dependencies=[NoRebuild],
    status_code=201,
    operation_id="addPropertyValue",
)
def add_value(
    body: PropertyValueIn,
    session: WritableSessionDep,
    details: WritablePropertyDep,
    preview_again: PreviewAgainDep,
) -> PropertyOut:
    """Enter what the property was worth on a day. Errors: bad_amount, future_date, too_early,
    before_purchase (422); purchase_exists, value_exists, rows_before (409: it would start
    after a recorded row)."""
    return _set(session, details, body, preview_again)


@router.put(
    "/properties/{account_id}/values/{value_id}",
    dependencies=[NoRebuild],
    operation_id="updatePropertyValue",
)
def update_value(
    value_id: Id,
    body: PropertyValueIn,
    session: WritableSessionDep,
    details: WritablePropertyDep,
    preview_again: PreviewAgainDep,
) -> PropertyOut:
    """Correct an entered value. Errors: as for a new one."""
    account = session.get_one(Account, details.account_id)
    account_id, portfolio_id = account.id, account.portfolio_id
    # As in `update_property`: an approval may just have corrected this value.
    hold(session, details)
    session.expire_all()
    details = _details(session, portfolio_id, account_id)
    return _set(session, details, body, preview_again, _value(session, details, value_id))


def _set(
    session: Session,
    details: Property,
    body: PropertyValueIn,
    preview_again: Callable[[], None],
    old: PropertyValue | None = None,
) -> PropertyOut:
    try:
        set_value(session, details, _given(body), local_today(), old)
    except PropertyError as e:
        raise _refused(e) from e
    except IntegrityError as e:  # the same value came in from another request
        session.rollback()
        raise ApiError(409, "property_changed", "it changed at the same time: try again") from e
    _values_changed(session, details, preview_again)
    return _out(session, details)


def _values_changed(session: Session, details: Property, preview_again: Callable[[], None]) -> None:
    """A value may move the property's first day, which its waiting files are checked against."""
    account = session.get_one(Account, details.account_id)
    mark_previews_due(session, account.portfolio_id, accounts=[account.id])
    proposals.end_changed_corrections(session, account.portfolio_id)
    _save(session)
    preview_again()


@router.delete(
    "/properties/{account_id}/values/{value_id}",
    dependencies=[NoRebuild],
    operation_id="deletePropertyValue",
)
def remove_value(
    value_id: Id,
    session: WritableSessionDep,
    details: WritablePropertyDep,
    preview_again: PreviewAgainDep,
) -> PropertyOut:
    """Delete an entered value. Errors (409): last_value (a property needs one), rows_before (it
    would start after a recorded row)."""
    try:
        delete_value(session, details, _value(session, details, value_id))
    except PropertyError as e:
        raise _refused(e) from e
    _values_changed(session, details, preview_again)
    return _out(session, details)


def _sales(body: SalesIn) -> list[Sale]:
    return [
        Sale(s.date, Decimal(s.area_sqm), Decimal(s.price), Decimal(s.share),
             None if s.rooms is None else Decimal(s.rooms), s.floor, s.note,
             tuple(Part(Decimal(p.price), Decimal(p.share)) for p in s.parts),
             None if s.sale_value is None else Decimal(s.sale_value), s.land_parcel)
        for s in body.sales
    ]  # fmt: skip


def _corrected(session: Session, details: Property, body: SalesIn) -> PropertyValue | None:
    return None if body.value_id is None else _value(session, details, body.value_id)


@router.post(
    "/properties/{account_id}/sales/file",
    dependencies=[NoRebuild],
    operation_id="readSalesFile",
)
def read_sales_file(
    file: Annotated[UploadFile, File(description="the Tax Authority's deals export")],
    session: WritableSessionDep,
    details: WritablePropertyDep,
) -> SalesFileOut:
    """The sales in the Tax Authority's deals export, checked against this property, for the form.
    Saves nothing. Errors (422): sales_invalid (with the `reason`), not_in_israel."""
    if details.country != COUNTRY:
        raise ApiError(422, "not_in_israel", "the Tax Authority lists sales in Israel only")
    try:
        read = read_sales(file.file.read(MAX_BYTES + 1))
    except SalesFileError as e:
        details_ = {"reason": e.reason, **e.params}
        raise FileApiError(422, FileCode.SALES_INVALID, str(e), details_) from None
    return SalesFileOut.of(read, [match(session, details, read)], details.account_id)


@router.post(
    "/properties/{account_id}/sales/preview",
    dependencies=[NoRebuild],
    operation_id="previewComparableSales",
)
def preview_sales(
    body: SalesIn, session: WritableSessionDep, details: WritablePropertyDep
) -> ComparisonOut:
    """What sales of similar homes say the property is worth, and what to ask about them. Saves
    nothing. Errors (422): no_area (the property's own isn't known), bad_area, bad_amount,
    bad_share, too_early, bad_parts."""
    old = _corrected(session, details, body)
    today = local_today()
    try:
        found = compare_sales(session, details, _sales(body), old.date if old else today, today)
    except PropertyError as e:
        raise _refused(e) from e
    return ComparisonOut.of(found)


@router.post(
    "/properties/{account_id}/sales",
    dependencies=[NoRebuild],
    operation_id="saveComparableSales",
)
def save_comparable_sales(
    body: SalesSaveIn,
    session: WritableSessionDep,
    details: WritablePropertyDep,
    settings: SettingsDep,
    preview_again: PreviewAgainDep,
) -> PropertyOut:
    """Save the estimate from sales as today's value, or correct an earlier estimate. Errors: the
    preview's, too_few_sales, not_from_sales (422); sales_unanswered, estimate_changed (the index
    or the day moved since the preview), value_exists (409)."""
    try:
        save_sales(session, details, _sales(body), local_today(), amount=Decimal(body.amount),
                   agreed=body.agreed, old=_corrected(session, details, body))  # fmt: skip
    except PropertyError as e:
        raise _refused(e) from e
    except IntegrityError as e:  # the same value came in from another request
        session.rollback()
        raise ApiError(409, "property_changed", "it changed at the same time: try again") from e
    _values_changed(session, details, preview_again)
    if body.sent_file is not None:
        portfolio_id = session.get_one(Account, details.account_id).portfolio_id
        waits = sent_files.waits_here(session, portfolio_id)
        done = [s for s in waits if s.id == body.sent_file and s.kind is SentKind.SALES]
        sent_files.settle(
            session, raw_store(settings), done, SentStatus.SAVED, datetime.now(UTC)
        )  # fmt: skip
    return _out(session, details)


@router.post(
    "/properties/{account_id}/notices/dismiss",
    dependencies=[NoRebuild],
    operation_id="dismissMortgageNotices",
)
def dismiss_notices(
    account_id: Id, session: WritableSessionDep, portfolio: WritablePortfolioDep
) -> PropertyOut:
    """Stop suggesting the mortgage notices that are missing now (the bank may not offer old ones
    any more). A later month that is missing is suggested again."""
    lock_portfolio(session, portfolio)  # as an approval of an assistant's suggestion does
    session.expire_all()
    details = _details(session, portfolio.id, account_id)
    missing = missing_notices(session, details, local_today())
    if missing:
        details.notices_dismissed_to = missing[-1]
        _save(session)
    return _out(session, details)
