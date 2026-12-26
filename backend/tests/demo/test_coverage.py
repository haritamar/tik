"""The demo has data for everything (#48): a table, or a value pages branch on, that is added
without demo data fails here. Give the demo what it lacks (`tik/demo/`), or name it below with the
reason it has none; an entry that isn't true any more fails too."""

from __future__ import annotations

import enum
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Column, Table, TypeDecorator, insert, select
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.config import Settings, get_settings
from tik.db import enums
from tik.db.base import Base
from tik.db.enums import (
    AccountKind,
    AssetClass,
    CashModel,
    Institution,
    PortfolioGroup,
    PriceUnit,
    PropertyItem,
    ReportCadence,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.migrate import migrate
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    Portfolio,
    Security,
    Transaction,
)
from tik.db.session import Database, open_database
from tik.demo import build
from tik.demo.build import build_demo
from tik.demo.delete import KEPT, delete_portfolio
from tik.reconcile.cadence import expected_cadence

from .test_build import bank_only

TODAY = date(2026, 11, 18)
ROOT = Portfolio.__tablename__
TABLES = {t.name: t for t in Base.metadata.sorted_tables}  # parents before children

# The tables with a portfolio's rows that the demo has none in, each with the reason.
NO_DEMO_ROWS = {
    "action_mappings": "a choice for an action tik doesn't know: the demo's files have none",
    "analytics_cache": "stored figures, made when a page is first opened",
    "connections": "one to the demo follows whichever is shown, so it names no portfolio",
    "connector_codes": "as connections",
    "connector_changes": "an assistant's change of an account, and the demo can't be changed",
    "connector_files": "a file an assistant sent, and nothing can be prepared in the demo",
    "connector_tokens": "as connections",
    "error_log": "what went wrong for a user",
    "feedback": "a user's note",
    "import_runs": "files a user approved together in the app: a build imports them one by one",
    "invitations": "nobody is invited to the demo",
    "memberships": "nobody is a member of the demo",
    "notifications": "what a member was told",
    "security_claim_sources": "the demo's reports record no claims about shared securities",
    "security_pair_answers": "no two of the demo's securities look like one",
    "security_suggestion_senders": "suggestions are about shared securities, and the demo can't "
    "send one",
    "staged_transactions": "rows waiting for a user's approval: every file of the demo is imported",
    "statement_changes": "an answer about old monthly statements, which the demo has none of",
}

# The enums pages branch on. The demo has every value, but for those in NO_DEMO_VALUE.
COVERED: tuple[type[enum.StrEnum], ...] = (
    AccountKind,
    AssetClass,
    CashModel,
    Institution,
    PortfolioGroup,
    PriceUnit,
    PropertyItem,
    ReportCadence,
    ReportKind,
    SecurityKind,
    TransactionType,
)


def label(value: enum.StrEnum) -> str:
    """A value's name with its enum's: members of two enums with one string are equal."""
    return f"{type(value).__name__}.{value.name}"


NO_DEMO_VALUE = {
    label(TransactionType.UNKNOWN): "an action tik doesn't know: it stops an import",
    label(SecurityKind.CASH): "cash is a balance: no importer makes such a security",
    label(PropertyItem.INCOME_TAX): "nothing writes it in the release that adds it (#465)",
    label(PropertyItem.INCOME_TAX_REFUND): "as INCOME_TAX",
}

NOT_COVERED: dict[type[enum.StrEnum], str] = {
    enums.AccountSetting: "what an assistant may change, and the demo can't be changed",
    enums.AddressCheck: "the demo is never looked up: its homes have a confirmed address",
    enums.CashSource: "where a balance came from: no page shows it",
    enums.ClaimField: "an admin's question about a shared security, which the demo never raises",
    enums.ClaimStatus: "as ClaimField",
    enums.CostKind: "a label each, worded alike: the demo's flat has three of its costs of buying",
    enums.CurrencySource: "manual is a person's edit of a shared security: the demo edits none",
    enums.ErrorKind: "errors are the users' own",
    enums.FeeSource: "a foreign fund's fee comes from the refresh job",
    enums.FeedbackStatus: "feedback is the users' own",
    enums.FetchStatus: "how the refresh job went: shared, not a portfolio's",
    enums.FxSource: "rates are shared, and come from the refresh job",
    enums.ImportStatus: "a file on its way in: every file of the demo is imported",
    enums.JobKind: "jobs are the site's, not a portfolio's",
    enums.JobStatus: "as JobKind",
    enums.KindSource: "manual is a person's answer about a shared security: the demo has none, and "
    "its invented securities get their kind from its files",
    enums.Locale: "a user's language",
    enums.MappingCondition: "how tik reads an action: no page shows it",
    enums.NotificationKind: "a user's switches",
    enums.PaidBy: "a label each, worded alike: the demo's home has a payment of each",
    enums.Occupancy: "the demo has a home of each, and the page words a lived-in one",
    enums.ProposalStatus: "Data shows those that wait alone: the demo has one",
    enums.PropertyValueKind: "a wording each, in one sentence of the notes",
    enums.PriceSource: "prices are shared, and come from the refresh job",
    enums.Region: "Allocation draws each value as one more slice, from the public fund lists",
    enums.Role: "the demo has no members",
    enums.SentKind: "what an assistant sent, and nothing can be prepared in the demo",
    enums.SentStatus: "as SentKind",
    enums.SplitSource: "splits are shared, and come from the refresh job",
    enums.Style: "as Region",
    enums.SuggestionField: "suggestions are about shared securities, and the demo can't send one",
    enums.SuggestionStatus: "as SuggestionField",
    enums.TrackDataset: "tracks are shared, and come from files an admin loads",
    enums.TransferOutcome: "the demo leaves its one question about units that left open",
}


def demo_rows(session: Session, portfolio_id: int) -> dict[str, set[tuple[Any, ...]]]:
    """The primary keys of the portfolio's rows in every table that points at a portfolio,
    directly or through a row of its (an account, an import, a tag). Found here rather than with
    the delete's own query, which is one of the things under test."""
    found: dict[str, set[tuple[Any, ...]]] = {ROOT: {(portfolio_id,)}}
    for name, table in TABLES.items():
        ties = [k for k in table.foreign_keys if k.column.table.name in found.keys() - KEPT]
        if not ties or name == ROOT:
            continue
        rows = session.execute(select(table)).mappings()
        keys = table.primary_key.columns
        found[name] = {
            tuple(row[c] for c in keys)
            for row in rows
            if any((row[k.parent],) in found[k.column.table.name] for k in ties)
        }
    del found[ROOT]
    return found


def used_values(session: Session, portfolio_id: int) -> set[str]:
    """The values of the covered enums that the demo's pages get, a kind's default included."""
    accounts = session.scalars(select(Account).where(Account.portfolio_id == portfolio_id)).all()
    ids = [a.id for a in accounts]
    used: list[enum.StrEnum | None] = []  # no set: equal strings would merge two enums' values
    for a in accounts:
        used += [a.account_kind, a.cash_model, a.institution, a.group, expected_cadence(session, a)]
    trades = select(Transaction.type, Transaction.price_unit, Transaction.security_id)
    items = select(Transaction.property_item).where(Transaction.account_id.in_(ids))
    used += session.scalars(items.distinct())
    held = select(HoldingsSnapshot.security_id).where(HoldingsSnapshot.account_id.in_(ids))
    securities: set[int | None] = set(session.scalars(held))
    for kind, unit, security_id in session.execute(trades.where(Transaction.account_id.in_(ids))):
        used += [kind, unit]
        securities.add(security_id)
    used += session.scalars(select(Security.kind).where(Security.id.in_(securities - {None})))
    used += session.scalars(select(Import.report_kind).where(Import.account_id.in_(ids)))
    return {label(value) for value in used if value is not None}


def asset_classes(portfolio_id: int) -> set[str]:
    with TestClient(create_app()) as client:
        answer = client.get(
            "/api/analytics/allocation",
            params={"day": TODAY.isoformat()},
            headers={"X-Tik-Portfolio": str(portfolio_id)},
        )
    return {label(AssetClass(line["key"])) for line in answer.json()["by_class"]}


@pytest.fixture
def settings() -> Settings:
    found = get_settings()
    migrate(found)
    return found


@pytest.fixture
def db(settings: Settings) -> Iterator[Database]:
    with closing(open_database(settings)) as found:
        yield found


def test_every_table_and_every_value_pages_branch_on_has_demo_data(
    db: Database, settings: Settings
) -> None:
    portfolio_id = build_demo(db.sessions, settings, TODAY).portfolio_id
    with db.sessions() as session:
        rows = demo_rows(session, portfolio_id)
        used = used_values(session, portfolio_id)
    used |= asset_classes(portfolio_id)

    empty = {name for name, keys in rows.items() if not keys}
    assert empty - NO_DEMO_ROWS.keys() == set(), "tables the demo has no rows in"
    assert NO_DEMO_ROWS.keys() - empty == set(), "exempted, but has demo rows or isn't there"

    unused = {label(value) for kind in COVERED for value in kind} - used
    assert unused - NO_DEMO_VALUE.keys() == set(), "values the demo doesn't use"
    assert NO_DEMO_VALUE.keys() - unused == set(), "exempted, but the demo uses it"


def test_every_enum_is_covered_or_says_why_not() -> None:
    found = {
        kind
        for kind in vars(enums).values()
        if isinstance(kind, type) and issubclass(kind, enum.StrEnum) and kind is not enum.StrEnum
    }
    assert found - set(COVERED) == NOT_COVERED.keys()
    stored = {
        getattr(column.type, "enum_class", None)
        for table in TABLES.values()
        for column in table.columns
    }
    assert stored - {None} <= found, "a column's enum that isn't in tik.db.enums"
    assert AccountKind in stored


# --- the delete ----------------------------------------------------------------------------------


def _value(column: Column[Any]) -> Any:
    """Any value the column takes."""
    of = column.type
    kind = (of.impl_instance if isinstance(of, TypeDecorator) else of).python_type
    if issubclass(kind, enum.Enum):
        return next(iter(kind))
    values: dict[type, Any] = {
        str: "x",
        int: 1,
        bool: False,
        Decimal: Decimal(1),
        date: TODAY,
        datetime: datetime(2026, 11, 18, tzinfo=UTC),
        object: {},  # JSON
        bytes: b"x",
    }
    assert kind in values, f"{column}: say here what it takes"
    return values[kind]


def _fill(session: Session, table: Table) -> None:
    """Add a row to the table, and to those it points at where they are empty. The demo is the only
    portfolio here, so any row it finds to point at is the demo's, or shared."""
    values: dict[str, Any] = {}
    for column in table.columns:
        if column.foreign_keys:
            [key] = column.foreign_keys
            parent = key.column.table
            rows = select(key.column).order_by(key.column).limit(1)
            if session.scalar(rows) is None:
                _fill(session, parent)
            # Two columns that point at one table (two entries of one fund) name two rows of it.
            earlier = [
                c
                for c in table.columns
                if c.name in values and any(k.column is key.column for k in c.foreign_keys)
            ]
            values[column.name] = session.scalar(rows.offset(len(earlier)))
        elif not (column.nullable or column.default or column.server_default is not None) and not (
            column.primary_key and column is table.autoincrement_column
        ):
            values[column.name] = _value(column)
    session.execute(insert(table).values(**values))


def test_no_table_keeps_a_row_of_a_deleted_demo(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every table, those the demo has no rows in too: each gets one first."""
    monkeypatch.setattr(build, "generate", bank_only)
    portfolio_id = build_demo(db.sessions, settings, TODAY).portfolio_id
    with db.sessions() as session:
        before = demo_rows(session, portfolio_id)
        for name, keys in before.items():
            if not keys:
                _fill(session, TABLES[name])
        session.commit()
        before = demo_rows(session, portfolio_id)
        assert [name for name, keys in before.items() if not keys] == []

        delete_portfolio(session, settings, portfolio_id)

        left = {}
        for name, keys in before.items():
            table = TABLES[name]
            now = {tuple(k) for k in session.execute(select(*table.primary_key.columns))}
            left[name] = keys & now
        assert {name for name, keys in left.items() if keys} == KEPT
        for name in KEPT:
            assert set(session.scalars(select(TABLES[name].c.portfolio_id))) == {None}
