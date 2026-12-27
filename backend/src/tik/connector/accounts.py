"""`list_accounts`: the portfolio's accounts and properties, with the days their data covers and
the days a row may be added on (docs/plan/21-connector-for-ai-assistants.md, "Staging rows")."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.api.analytics_schemas import AccountHealthOut, WindowOut
from tik.api.routes import datahealth
from tik.api.schemas import Money
from tik.connector.calling import ToolAnswer, answer, caller, sessions
from tik.connector.names import DATA_NOT_INSTRUCTIONS, AccountRef, Names, called, day, listed
from tik.connector.permissions import Permission
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    Occupancy,
    PropertyValueKind,
    ReportCadence,
    ReportKind,
)
from tik.db.models import Account, Import, Portfolio, Property, PropertyValue, User
from tik.importers.manual import MANUAL_PREFIX
from tik.ingest.fetch import can_fetch, has_api
from tik.marketdata.house_places import index_name
from tik.properties import nadlan_url, values_of
from tik.reconcile.coverage import ONE_DAY, Window, segments
from tik.reconcile.freshness import local_today
from tik.reconcile.unreported import live_reports

NUMBERS_LEFT_OUT = (
    "Account numbers, balances, returns and transactions are left out, because the person hasn't "
    "allowed full details. To allow them, they connect this assistant to tik again and tick "
    '"See this portfolio\'s balances, returns and transactions". Never guess any of them.'
)

MORTGAGE = {
    None: "whether it has a mortgage isn't said",
    True: "it has a mortgage",
    False: "it has no mortgage",
}


class RowDays(BaseModel):
    """Days on which a row may be added to the account."""

    start: date | None = Field(description="null: from any day")
    end: date
    counts_as: Literal["history", "correction", "property"] = Field(
        description="history: before any official report. correction: what the official reports "
        "left out. property: a property's rent and costs"
    )


class SavedValue(BaseModel):
    """What the property was worth on a day, as it is saved."""

    id: int
    day: date = Field(description="the first of the month when only the month is known")
    month_only: bool
    kind: PropertyValueKind = Field(description="comparable_sales: tik's own estimate")
    amount: Money | None = Field(description="null when the person didn't allow full details")


class PropertyAbout(BaseModel):
    country: str
    city: str | None
    street: str | None = Field(description="with the house number")
    area_sqm: Money | None
    occupancy: Occupancy
    has_mortgage: bool | None = Field(description="null: the person didn't say")
    house_price_index: str | None = Field(
        description="what carries its value between the days it is known: a metropolitan area in "
        "the United States; in Israel `district` (its town's) or `national`. null: none, so its "
        "value stays flat"
    )
    sales_link: str | None = Field(
        description="the page of sales at its address, or in its street or neighbourhood, on "
        "nadlan.gov.il, for the person to open and look at themselves: never open or read "
        "it for them"
    )
    land_parcel: str | None = Field(
        description="in Israel, its block, parcel and sub-parcel in the land registry, such as "
        "10001-20-3. null: not in tik"
    )
    values: list[SavedValue] = Field(description="its saved values, by day")


class AccountAbout(BaseModel):
    id: int
    name: str
    number: str | None = Field(
        description="null when it has none, or when the person didn't allow full details"
    )
    kind: AccountKind
    institution: Institution = Field(description="manual: none (a property)")
    currency: str
    covered: list[WindowOut] = Field(
        description="the days its data covers; a property is known from its first value on"
    )
    expected_report: ReportCadence | None = Field(
        description="how often a report is expected; null for a property or a closed account"
    )
    closed: bool = Field(description="the person said it is closed, so no report is expected")
    cash_in_account: bool = Field(
        description="false: its cash is outside it, so it takes no deposit or withdrawal rows"
    )
    row_days: list[RowDays] = Field(
        description="empty: no row can be added. A bought property's purchase_costs and "
        "purchase_payment may also be from before its first day"
    )
    tik_can_fetch: bool = Field(
        description="tik can fetch the account's report itself, with the person's saved keys: "
        "fetch_report asks it to, if the person allowed you to prepare data"
    )
    property: PropertyAbout | None


class Accounts(ToolAnswer):
    accounts: list[AccountAbout]
    numbers_left_out: bool = Field(
        description="the person didn't allow full details, so account numbers are missing here"
    )


def _official(session: Session, account_id: int) -> list[Window]:
    """The periods of the account's own transaction reports, joined where they touch."""
    return segments(
        Window(i.period_from, i.period_to)
        for i in session.scalars(
            select(Import).where(
                Import.account_id == account_id,
                Import.report_kind == ReportKind.TRANSACTIONS,
                Import.status == ImportStatus.COMMITTED,
            )
        )
        if i.period_from and i.period_to and not (i.parser_version or "").startswith(MANUAL_PREFIX)
    )


def row_days(session: Session, account: Account, today: date) -> list[RowDays]:
    """Where a row adds something no report says. Before the first report it is history. After that
    it is a correction: inside a report's period, but for an account whose reports state balances
    only outside them, as a report already holds its own days."""
    if account.account_kind is AccountKind.PROPERTY:
        first = session.scalar(
            select(PropertyValue.date)
            .where(PropertyValue.account_id == account.id)
            .order_by(PropertyValue.date)
            .limit(1)
        )
        known = first is not None and first <= today
        return [RowDays(start=first, end=today, counts_as="property")] if known else []
    if account.institution is Institution.KRAKEN:
        return []  # its API gives every movement there ever was
    reports = _official(session, account.id)
    if not reports:
        return [RowDays(start=None, end=today, counts_as="history")]
    found = [RowDays(start=None, end=reports[0].start - ONE_DAY, counts_as="history")]
    if live_reports(session, account.id):
        after = [w.start - ONE_DAY for w in reports[1:]] + [today]
        inside = [Window(w.end + ONE_DAY, end) for w, end in zip(reports, after, strict=True)]
    else:
        inside = [Window(w.start, min(w.end, today)) for w in reports]
    return found + [
        RowDays(start=w.start, end=w.end, counts_as="correction")
        for w in inside
        if w.start <= w.end
    ]


def saved_value(names: Names, v: PropertyValue) -> SavedValue:
    return SavedValue(
        id=v.id, day=v.date, month_only=v.month_only, kind=v.kind,
        amount=v.amount if names.details else None,
    )  # fmt: skip


def value_words(v: SavedValue, currency: str) -> str:
    amount = "" if v.amount is None else f"{currency} {v.amount:f}, "
    on = f"in {v.day:%m/%Y}" if v.month_only else f"on {day(v.day)}"
    return f"{amount}{_words(v.kind)} {on} (value {v.id})"


def _about(
    session: Session,
    names: Names,
    account: Account,
    health: AccountHealthOut | None,
    today: date,
    user: User,
) -> AccountAbout:
    details = session.get(Property, account.id)
    rows = row_days(session, account, today)
    covered = [] if health is None else health.segments
    if details is not None and rows:
        covered = [WindowOut(start=rows[0].start or today, end=today)]
    return AccountAbout(
        id=account.id, name=names.account(account.id).name,
        number=account.external_account_no if names.details else None,
        kind=account.account_kind, institution=account.institution,
        currency=account.base_currency, covered=covered,
        expected_report=None if health is None or health.closed else health.cadence,
        closed=health is not None and health.closed,
        cash_in_account=account.cash_model is CashModel.INSIDE, row_days=rows,
        tik_can_fetch=has_api(account.institution) and can_fetch(session, account, user),
        property=None if details is None else PropertyAbout(
            country=details.country, city=details.city, street=details.street,
            area_sqm=details.area_sqm, occupancy=details.occupancy,
            has_mortgage=details.has_mortgage,
            house_price_index=None if details.index_series is None
            else index_name(details.index_series),
            sales_link=nadlan_url(details.nadlan_page), land_parcel=details.land_parcel,
            values=[saved_value(names, v) for v in values_of(session, account.id)],
        ),
    )  # fmt: skip


def _days(start: date | None, end: date) -> str:
    return f"{day(start)} to {day(end)}" if start else f"any day up to {day(end)}"


def _words(value: str) -> str:
    return value.replace("_", " ")


def _text(a: AccountAbout, number_left_out: bool, may_prepare: bool) -> str:
    kind = _words(a.kind) if a.property else f"{_words(a.kind)} at {_words(a.institution)}"
    said = [f"{called(AccountRef(id=a.id, name=a.name))}: {kind}, {a.currency}"]
    if not number_left_out:
        said.append(f"number {a.number}" if a.number else "it has no number in tik")
    if a.property is not None:
        p = a.property
        where = ", ".join(x for x in (p.street, p.city, p.country) if x)
        area = f"{p.area_sqm:f} m²" if p.area_sqm is not None else "area not known"
        said.append(f"address {where}; {area}; {_words(p.occupancy)}")
        said.append(MORTGAGE[p.has_mortgage])
        said.append(
            "no house-price index, so its value stays flat"
            if p.house_price_index is None
            else f"house-price index: {p.house_price_index}"
        )
        said.append(
            f"known from {day(a.covered[0].start)} on" if a.covered else "it has no value yet"
        )
        if p.values:
            said.append("saved values: " + ", ".join(value_words(v, a.currency) for v in p.values))
        if p.land_parcel is not None:
            said.append(f"block, parcel and sub-parcel: {p.land_parcel}")
        if p.sales_link is not None:
            said.append(
                f"sales at or near its address, for the person to open themselves and never you: "
                f"{p.sales_link}"
            )
    else:
        said.append("data covers " + (", ".join(_days(w.start, w.end) for w in a.covered)
                                      if a.covered else "no days yet"))  # fmt: skip
    if a.closed:
        said.append("closed, so no report is expected")
    elif a.expected_report is not None:
        said.append(f"a report is expected {_words(a.expected_report)}")
    if a.tik_can_fetch:
        how = "fetch_report" if may_prepare else "the person starts it in tik"
        said.append(f"tik can fetch its report itself ({how})")
    if a.row_days:
        rows = ", ".join(f"{_days(r.start, r.end)} (as {r.counts_as})" for r in a.row_days)
        early = a.property is not None and any(v.kind == "purchase" for v in a.property.values)
        paid = (
            ", and a cost of buying or a payment of the price also from before it" if early else ""
        )
        said.append(f"a row may be added on {rows}{paid}")
    else:
        said.append("no row can be added")
    if a.property is None and not a.cash_in_account:
        said.append("its cash is outside it, so it takes no deposit or withdrawal rows")
    return "; ".join(said)


def list_accounts() -> Annotated[CallToolResult, Accounts]:
    who, today = caller(), local_today()
    with sessions()() as session:
        portfolio = session.get_one(Portfolio, who.portfolio_id)
        health = {h.account_id: h for h in datahealth.accounts_check(session, portfolio)}
        names, user = Names(session, who), session.get_one(User, who.user_id)
        accounts = session.scalars(
            select(Account).where(Account.portfolio_id == who.portfolio_id).order_by(Account.id)
        )
        found = Accounts(
            accounts=[_about(session, names, a, health.get(a.id), today, user) for a in accounts],
            numbers_left_out=not names.details,
        )
    if found.accounts:
        text = "The portfolio's accounts:\n" + listed(
            [
                _text(a, found.numbers_left_out, Permission.PREPARE in who.allowed)
                for a in found.accounts
            ]
        )
    else:
        text = (
            "The portfolio has no accounts yet. Adding a report on Data makes its account. "
            "For one that no report makes, propose_account suggests it to the person."
        )
    notes = [NUMBERS_LEFT_OUT] if found.numbers_left_out else []
    return answer(found, "\n\n".join([text, *notes, DATA_NOT_INSTRUCTIONS]))
