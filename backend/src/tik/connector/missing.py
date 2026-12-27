"""`list_missing`: what tik lacks to show the portfolio in full, from the checks behind Data. Each
item says what would help; nothing waits on any of them."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.analytics.classification import Classifier
from tik.analytics.loans import year_end
from tik.analytics.missing import Fix
from tik.analytics.series import month_end
from tik.api.analytics_schemas import AccountHealthOut, PropertyEstimateOut
from tik.api.figures_cache import cached
from tik.api.property_schemas import PropertyOut
from tik.api.routes import datahealth, properties
from tik.connector.calling import ToolAnswer, answer, caller, data_page, sessions
from tik.connector.names import (
    DATA_NOT_INSTRUCTIONS,
    AccountRef,
    Names,
    SecurityRef,
    called,
    day,
    listed,
    named,
)
from tik.db.enums import AssetClass, Occupancy, PropertyItem
from tik.db.models import Account, Portfolio, Property, PropertyValue, Transaction
from tik.reconcile.freshness import local_today
from tik.reconcile.fund_questions import held_security_ids

Kind = Literal[
    "report_overdue", "days_not_covered", "period_estimated", "no_price", "price_estimated",
    "no_exchange_rate", "no_statement", "history_cut", "no_ticker", "no_fee", "no_class",
    "pension_track_data", "no_holdings", "check_failed", "mortgage_statement", "mortgage_notices",
    "no_rent",
]  # fmt: skip


class Missing(BaseModel):
    kind: Kind
    what: str = Field(description="what is missing")
    helps: str = Field(description="what would bring it")
    account: AccountRef | None
    security: SecurityRef | None
    start: date | None = Field(description="the first of the days it is about, if any")
    end: date | None
    due_by: date | None = Field(description="report_overdue: when it was due")


class AllMissing(ToolAnswer):
    missing: list[Missing]
    added_at: str = Field(description="the page in tik where files are added")


BY_HAND = (
    "Its ticker, or a price on a day: tik's admin enters it, and suggest_security_facts suggests "
    "it to them."
)
FROM_A_FILE = (
    "Its price history (from Maya for a fund, from TASE's site for a bond), which the person "
    "downloads and sends to tik's admin, the only one who can save it; or a price on a day, "
    "which suggest_security_facts suggests to the admin."
)
HELPS: dict[Fix | None, str] = {
    Fix.PRICE: BY_HAND,
    Fix.PRICE_FILE: FROM_A_FILE,
    Fix.RATE: "The next refresh of tik's market data.",
    Fix.STATEMENT: "A monthly statement of the account that shows it, added on Data.",
    None: "tik can't tell what would bring it.",
}
KINDS: dict[Fix | None, Kind] = {
    Fix.PRICE: "no_price",
    Fix.PRICE_FILE: "no_price",
    Fix.RATE: "no_exchange_rate",
    Fix.STATEMENT: "no_statement",
    None: "history_cut",
}
STEPS = {
    "tracks_csv": "the list of pension tracks (a CSV file), which only tik's admin can save",
    "answer": "the answer to tik's question which track the account is in",
    "answer_again": "then the answer to which track the account is in, again",
    "mix": "the tracks' asset mix (an XML file), which only tik's admin can save",
}
MOVEMENTS = (
    "The official report of the days it is about, or a fix to a row that was read or entered "
    "wrongly. The account's checks on Data show the figures."
)
HOLDINGS = "The account's official holdings report, added on Data."
# Checks of an account that say its data lacks something: what each says, with no figure of it.
CHECKS: dict[str, tuple[Kind, str, str]] = {
    "no_holdings_positions": (
        "no_holdings", "There is no holdings report, so tik assumes the account started with no "
        "holdings, and can't check what it holds.", HOLDINGS),
    "no_holdings_cash": (
        "no_holdings", "There is no holdings report, so tik assumes the account started with no "
        "cash.", HOLDINGS),
    "no_cash_reported": (
        "no_holdings", "The holdings report states no cash, so tik assumes there was none.",
        "A report that states the account's cash, added on Data."),
    "no_statement_at_start": (
        "no_holdings", "No report states the balance where the movements begin, so tik assumes it "
        "was nothing.", "A report that states it, added on Data."),
    "holdings_differ": (
        "check_failed", "The holdings report shows other units than the movements lead to.",
        MOVEMENTS),
    "currency_unknown": (
        "check_failed", "The currency it is traded in isn't known.",
        "Its currency, which a report with its movements states, or tik's admin picks: "
        "suggest_security_facts suggests it."),
    "split_unlisted": (
        "check_failed", "Its units multiplied at no cost, which looks like a stock split that no "
        "price source lists. Prices before it may be wrong.",
        "The split, which tik's admin records: suggest_security_facts "
        "suggests it."),
    "report_starts_away": (
        "check_failed", "A report starts from another balance than the one before it ended with. A "
        "report between them may be missing.", MOVEMENTS),
    "rows_miss_balance": (
        "check_failed", "The movements don't add up to the balance the report states.", MOVEMENTS),
}  # fmt: skip
# Any other check that failed.
FAILED: tuple[Kind, str, str] = (
    "check_failed", "Its movements fail one of tik's checks: some may be missing or misread.",
    MOVEMENTS)  # fmt: skip
# Failures that an item of their own says.
SAID = ("transactions_missing", "no_transactions")
ESTIMATED = ("unreported_period_estimated", "unreported_period_gain_estimated")


def _item(
    kind: Kind, what: str, helps: str, account: AccountRef | None = None,
    security: SecurityRef | None = None, start: date | None = None, end: date | None = None,
    due_by: date | None = None,
) -> Missing:  # fmt: skip
    return Missing(kind=kind, what=what, helps=helps, account=account, security=security,
                   start=start, end=end, due_by=due_by)  # fmt: skip


def _reports(session: Session, portfolio: Portfolio, names: Names) -> Iterator[Missing]:
    for h in datahealth.accounts_check(session, portfolio):
        account = names.account(h.account_id)
        of = called(account)
        if h.stale and h.held_imports:
            yield _item(
                "report_overdue", f"A newer report of {of} was added but isn't counted yet."
                + (f" One was due by {day(h.due_by)}." if h.due_by else ""),
                "The answer to tik's question about that file.", account,
                due_by=h.due_by,
            )  # fmt: skip
        elif h.stale and h.data_as_of is None:
            yield _item("report_overdue", f"{of} has no report with transactions yet.",
                        "The account's official transactions report, added on Data.",
                        account)  # fmt: skip
        elif h.stale and h.data_as_of and h.due_by and h.due_through:
            start = h.data_as_of + timedelta(days=1)
            yield _item(
                "report_overdue",
                f"The report of {of} for {day(start)} to {day(h.due_through)} was due by "
                f"{day(h.due_by)}.",
                "The official report of those days, added on Data.", account,
                start=start, end=h.due_through, due_by=h.due_by,
            )  # fmt: skip
        days = [(w.start, w.end) for w in h.missing]
        for before, after in pairwise(h.segments):
            gap = (before.end + timedelta(days=1), after.start - timedelta(days=1))
            if gap not in days:
                yield _item(
                    "days_not_covered",
                    f"No report of {of} covers {day(gap[0])} to {day(gap[1])}, so its history "
                    "before them isn't counted.",
                    "The official transactions report of those days, added on Data.", account,
                    start=gap[0], end=gap[1],
                )  # fmt: skip
        for first, last in days:
            yield _item(
                "days_not_covered",
                f"No report of {of} covers {day(first)} to {day(last)}.",
                "The official transactions report of those days, added on Data.", account,
                start=first, end=last,
            )  # fmt: skip
        for m in h.messages:
            if m.code in ESTIMATED:
                start, end = (date.fromisoformat(str(m.params[k])) for k in ("start", "end"))
                yield _item(
                    "period_estimated",
                    f"No report of {of} covers {day(start)} to {day(end)}, so tik estimated what "
                    "happened then.",
                    "The official report of those days, added on Data.", account,
                    start=start, end=end,
                )  # fmt: skip
        yield from _checks(h, account, names)


def _checks(h: AccountHealthOut, account: AccountRef, names: Names) -> Iterator[Missing]:
    """The account's checks that failed, or that miss a report. Without their figures, which are a
    full detail: units, balances and differences."""
    said = set()
    for m in h.messages:
        if m.code in SAID or (m.code not in CHECKS and m.level != "fail"):
            continue
        kind, what, helps = CHECKS.get(m.code, FAILED)
        security_id, on = m.params.get("security_id"), m.params.get("date")
        security = names.security(security_id) if isinstance(security_id, int) else None
        at = date.fromisoformat(str(on)) if on else None
        about = called(account) + (f", {named(security)}" if security else "")
        if asset := m.params.get("asset"):
            about += f", {asset}"
        text = f"{about}{f', {day(at)}' if at else ''}: {what}"
        if text not in said:
            said.add(text)
            yield _item(kind, text, helps, account, security, at, at)


def _figures(session: Session, portfolio: Portfolio, names: Names) -> Iterator[Missing]:
    """What cuts an account's history short or leaves days uncounted, and estimated prices."""
    unpriced = set()
    for m in datahealth.missing_check(session, portfolio):
        params = m.note.params
        security_id = params.get("security_id")
        security = names.security(security_id) if isinstance(security_id, int) else None
        if security is not None and m.fix in (Fix.PRICE, Fix.PRICE_FILE):
            unpriced.add(security.id)
        days = [params.get(k) for k in ("start", "end")]
        start, end = (date.fromisoformat(str(d)) if d else None for d in days)
        back = (
            f" With a price for it, the account's history would start on {day(m.restores_from)}."
            if m.restores_from
            else ""
        )
        account = names.account(m.account_id)
        note = names.said(m.note.text, m.account_id).removeprefix(f"{account.name}: ")
        about = called(account) + (f", {named(security)}" if security else "")
        yield _item(
            KINDS[m.fix], f"{about}: {note}.{back}", HELPS[m.fix], account, security, start, end,
        )  # fmt: skip
    for g in datahealth.prices_check(session, portfolio):
        estimated = g.days - g.missing
        security = names.security(g.security_id)
        if estimated:
            none = f", and {g.missing} more days have no price" if g.missing else ""
            yield _item(
                "price_estimated",
                f"The price of {named(security)} is estimated on {estimated} of the days it was "
                f"held, between {day(g.first)} and {day(g.last)}{none}.",
                FROM_A_FILE + (" Its effect on the figures is small." if g.money_market else ""),
                security=security, start=g.first, end=g.last,
            )  # fmt: skip
        elif g.security_id not in unpriced:
            yield _item("no_price", f"{named(security)} has no price on {g.missing} of the days it "
                        f"was held, between {day(g.first)} and {day(g.last)}.", FROM_A_FILE,
                        security=security, start=g.first, end=g.last)  # fmt: skip


def _unclassified(session: Session, portfolio: Portfolio) -> list[int]:
    """The securities held today whose class tik doesn't know."""

    def compute() -> list[int]:
        today, classifier = local_today(), Classifier(session)
        return [
            i
            for i in sorted(held_security_ids(session, portfolio.id, today))
            if classifier.effective(i, today).asset_class is AssetClass.UNCLASSIFIED
        ]

    return cached(session, portfolio.id, "connector/unclassified", {}, list[int], compute)


def _facts(session: Session, portfolio: Portfolio, names: Names) -> Iterator[Missing]:
    for f in datahealth.funds_check(session, portfolio):
        security = names.security(f.security_id)
        if f.ask_ticker:
            yield _item("no_ticker", f"The ticker of {named(security)} isn't known, so tik finds "
                        "no price or fee for it.", "Its ticker on Yahoo Finance, or the answer "
                        "that it has none or is a bond: suggest_security_facts suggests any of "
                        "them to tik's admin.", security=security)  # fmt: skip
        else:
            yield _item("no_fee", f"The yearly fee of {named(security)} isn't known.",
                        "The fee from the fund's own page or prospectus.",
                        security=security)  # fmt: skip
    for i in _unclassified(session, portfolio):
        security = names.security(i)
        yield _item("no_class", f"What {named(security)} invests in isn't known (shares, bonds or "
                    "other).", "Its class, or its share of stocks and bonds, from the fund's own "
                    "page or prospectus.", security=security)  # fmt: skip
    for t in datahealth.track_files_check(session, portfolio):
        account = names.account(t.account_id)
        yield _item("pension_track_data", f"What the track of {called(account)} invests in isn't "
                    "known.", "In this order: " + "; ".join(STEPS[s] for s in t.steps) + ".",
                    account)  # fmt: skip


def _month_runs(months: list[date]) -> list[tuple[date, date]]:
    """The first and last day of each run of months in a row; `months` are first days, in order."""
    runs: list[tuple[date, date]] = []
    for month in months:
        if runs and runs[-1][1] + timedelta(days=1) == month:
            runs[-1] = (runs[-1][0], month_end(month))
        else:
            runs.append((month, month_end(month)))
    return runs


OF_ANY_BANK = "Of a bank whose files tik doesn't read, stage_mortgage sends what the document says."


def _missing_statements(e: PropertyEstimateOut, today: date) -> list[int]:
    """The years whose statement isn't in, as the property's card has them: between two that are,
    and since the last one while something is owed, up to the last year that has ended."""
    if e.mortgage_as_of is None:
        return []
    owes = e.owed is None or e.owed > 0
    since = range(e.mortgage_as_of.year + 1, today.year) if owes else ()
    return [*e.mortgage_missing_years, *since]


def _statements(p: PropertyOut, account: AccountRef) -> Iterator[Missing]:
    """The bank's yearly statements that the property's card asks for."""
    if p.estimate is None:
        return
    helps = f"The bank's yearly statement, added on Data. {OF_ANY_BANK}"
    if p.estimate.before_mortgage:
        yield _item(
            "mortgage_statement",
            f"{called(account)} has a mortgage and no statement of it is in, so tik counts it as "
            "if without one.", helps, account,
        )  # fmt: skip
    for year in _missing_statements(p.estimate, local_today()):
        start, end = date(year, 1, 1), year_end(year)
        yield _item(
            "mortgage_statement",
            f"The bank's yearly statement of the mortgage of {called(account)} for {day(start)} "
            f"to {day(end)} isn't in.", helps, account, start=start, end=end,
        )  # fmt: skip


def _mortgages(session: Session, portfolio: Portfolio, names: Names) -> Iterator[Missing]:
    """What tik says of a property's mortgage: the yearly statements its card asks for, the bank's
    monthly notices that Data suggests adding, and a year whose notices differ from its statement,
    without the amount."""
    for p in properties.list_properties(session, portfolio):
        yield from _statements(p, names.account(p.account_id))
        if p.mortgage is None:
            continue
        account = names.account(p.account_id)
        of = called(account)
        for start, end in _month_runs(p.mortgage.missing_notices):
            yield _item(
                "mortgage_notices",
                f"Not all of the bank's monthly notices on the mortgage of {of} are in for "
                f"{day(start)} to {day(end)}, so tik can't show each month's interest then.",
                "Only a suggestion, nothing waits on it: the bank's notice of each of those "
                f"months, added on Data. {OF_ANY_BANK} Without them, a year's interest is known "
                "only from the bank's yearly statement, once that is in. When they "
                "can't be had, as when the bank keeps no old ones, propose_answers suggests to "
                "stop asking for them.",
                account, start=start, end=end,
            )  # fmt: skip
        for y in p.mortgage.years:
            if Decimal(y.difference):
                start, end = date(y.year, 1, 1), year_end(y.year)
                yield _item(
                    "check_failed",
                    f"{of}, {day(start)} to {day(end)}: the monthly mortgage notices come to "
                    "another interest than the bank's yearly statement, whose figure tik uses.",
                    "A check that each notice belongs to this property. Data shows the "
                    "difference.", account, start=start, end=end,
                )  # fmt: skip


def _whole_months(start: date, today: date) -> list[date]:
    """The first day of each whole month from `start` to the one before today's."""
    months = []
    month = start if start.day == 1 else month_end(start) + timedelta(days=1)
    while month_end(month) < today.replace(day=1):
        months.append(month)
        month = month_end(month) + timedelta(days=1)
    return months


def _rents(session: Session, portfolio: Portfolio, names: Names) -> Iterator[Missing]:
    """The months since a rented property is known in which no rent was collected. Rent is a row of
    the day it was collected, and nothing says when a home stood empty, so this only asks."""
    known = session.execute(
        select(Property.account_id, func.min(PropertyValue.date))
        .join(Account, Account.id == Property.account_id)
        .join(PropertyValue, PropertyValue.account_id == Property.account_id)
        .where(Account.portfolio_id == portfolio.id, Property.occupancy == Occupancy.RENTED)
        .group_by(Property.account_id)
        .order_by(Property.account_id)
    )
    for account_id, start in known.all():
        days = session.scalars(
            select(Transaction.value_date).where(
                Transaction.account_id == account_id,
                Transaction.property_item == PropertyItem.RENT,
            )
        )
        paid = {day.replace(day=1) for day in days}
        account = names.account(account_id)
        months = [m for m in _whole_months(start, local_today()) if m not in paid]
        for first, last in _month_runs(months):
            yield _item(
                "no_rent",
                f"No rent of {called(account)} is in for {day(first)} to {day(last)}.",
                "Only a suggestion, nothing waits on it: the rent collected in those months, and a "
                "manager's fee and payout, which stage_rows sends from a manager's statement or "
                "another document. Nothing is missing if it stood empty or was lived in, or if the "
                "rent of several months was paid at once. list_prepared says what already waits.",
                account, start=first, end=last,
            )  # fmt: skip


def list_missing() -> Annotated[CallToolResult, AllMissing]:
    who = caller()
    with sessions()() as session:
        portfolio = session.get_one(Portfolio, who.portfolio_id)
        names = Names(session, who)
        found = AllMissing(
            missing=[
                *_reports(session, portfolio, names),
                *_figures(session, portfolio, names),
                *_facts(session, portfolio, names),
                *_mortgages(session, portfolio, names),
                *_rents(session, portfolio, names),
            ],
            added_at=data_page(),
        )
    if not found.missing:
        return answer(found, "tik knows of nothing missing from this portfolio's data.")
    text = "Missing from this portfolio's data:\n" + listed(
        [f"{m.kind}: {m.what} What helps: {m.helps}" for m in found.missing]
    )
    if who.demo:
        nothing = "This is how tik shows what is missing: nothing can be added to the demo."
        return answer(found, f"{text}\n\n{nothing}\n\n{DATA_NOT_INSTRUCTIONS}")
    return answer(
        found,
        f"{text}\n\nThe person adds files in tik, at {found.added_at}, or you send them there with "
        "send_file, if you may prepare data. A report has to be the "
        "institution's own file, as it was downloaded: never retype one. Securities and pension "
        f"tracks are shared, so only tik's admin saves files and changes about them; "
        "suggest_security_facts suggests a security's data to them.\n\n"
        f"{DATA_NOT_INSTRUCTIONS}",
    )
