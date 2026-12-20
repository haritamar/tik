"""`list_missing`: what tik lacks to show the portfolio in full, from the checks behind Data. Each
item says what would help; nothing waits on any of them."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from itertools import pairwise
from typing import Annotated, Literal

from mcp_types import CallToolResult
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from tik.analytics.classification import Classifier
from tik.analytics.missing import Fix
from tik.api.figures_cache import cached
from tik.api.routes import datahealth
from tik.connector.calling import answer, caller, data_page, sessions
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
from tik.db.enums import AssetClass
from tik.db.models import Portfolio
from tik.reconcile.freshness import local_today
from tik.reconcile.fund_questions import held_security_ids

Kind = Literal[
    "report_overdue", "days_not_covered", "period_estimated", "no_price", "price_estimated",
    "no_exchange_rate", "no_statement", "history_cut", "no_ticker", "no_fee", "no_class",
    "pension_track_data",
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


class AllMissing(BaseModel):
    missing: list[Missing]
    added_at: str = Field(description="the page in tik where files are added")


BY_HAND = "Its ticker, or a price, entered in the security's details in tik by its admin."
FROM_MAYA = (
    "Its price history from Maya, downloaded by the person and added on Data; or a price entered "
    "in the security's details in tik by its admin."
)
HELPS: dict[Fix | None, str] = {
    Fix.PRICE: BY_HAND,
    Fix.PRICE_FILE: FROM_MAYA,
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
    "tracks_csv": "the list of pension tracks (a CSV file), added on Data",
    "answer": "the answer to tik's question which track the account is in",
    "answer_again": "then the answer to which track the account is in, again",
    "mix": "the tracks' asset mix (an XML file), added on Data",
}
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
                "report_overdue", f"A newer report of {of} was added but isn't counted yet.",
                "The answer to tik's question about that file.", account,
                due_by=h.due_by,
            )  # fmt: skip
        elif h.stale and h.data_as_of is None:
            yield _item("report_overdue", f"{of} has no report with transactions yet.",
                        "The account's official transactions report, added on Data.",
                        account)  # fmt: skip
        elif h.stale and h.due_by is not None and h.due_through is not None:
            yield _item(
                "report_overdue",
                f"The report of {of} for the period to {day(h.due_through)} was due by "
                f"{day(h.due_by)}. Its data ends on {day(h.data_as_of or h.due_through)}.",
                "The official report of those days, added on Data.", account,
                start=h.data_as_of, end=h.due_through, due_by=h.due_by,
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
        yield _item(
            KINDS[m.fix], f"{names.said(m.note.text, m.account_id)}.{back}", HELPS[m.fix],
            names.account(m.account_id), security, start, end,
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
                FROM_MAYA + (" Its effect on the figures is small." if g.money_market else ""),
                security=security, start=g.first, end=g.last,
            )  # fmt: skip
        elif g.security_id not in unpriced:
            yield _item("no_price", f"{named(security)} has no price on {g.missing} of the days it "
                        "was held.", FROM_MAYA, security=security, start=g.first,
                        end=g.last)  # fmt: skip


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
                        "that it has none.", security=security)  # fmt: skip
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
            ],
            added_at=data_page(),
        )
    if not found.missing:
        return answer(found, "Nothing is missing from this portfolio's data that tik knows of.")
    text = "Missing from this portfolio's data:\n" + listed(
        [f"{m.kind}: {m.what} What helps: {m.helps}" for m in found.missing]
    )
    return answer(
        found,
        f"{text}\n\nThe person adds files in tik, at {found.added_at}. A report has to be the "
        "institution's own file, as it was downloaded: never retype one. Data about a security is "
        f"shared, so only tik's admin changes it.\n\n{DATA_NOT_INSTRUCTIONS}",
    )
