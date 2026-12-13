"""Properties, step 1 (#236): the schema takes them, this release reads an account the next one
made, and nothing here can make one."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.api.warming import warm
from tik.cli import main
from tik.config import get_settings
from tik.db.enums import (
    NOT_OFFERED,
    OFFERED_GROUPS,
    AccountKind,
    CashModel,
    Institution,
    Occupancy,
    PortfolioGroup,
    PropertyValueKind,
)
from tik.db.migrate import alembic_config
from tik.db.models import Account, Property, PropertyValue
from tik.db.session import make_engine
from tik.importers.base import ParseError, ReportFile
from tik.importers.manual import ManualHistory

from .api.test_analytics import END, build
from .api.test_routes import database, error

BEFORE, AFTER = "e7a2c5d90b34", "c6f1d8b3a290"


def add_property(session: Session, portfolio_id: int) -> Account:
    """What the next release will store: an account with its details and three dated values."""
    account = Account(
        portfolio_id=portfolio_id,
        institution=Institution.MANUAL,
        display_name="Invented home",
        account_kind=AccountKind.PROPERTY,
        cash_model=CashModel.INSIDE,
        base_currency="ILS",
    )
    session.add(account)
    session.flush()
    session.add(
        Property(
            account_id=account.id,
            country="IL",
            city="עיר לדוגמה",
            street="רחוב לדוגמה 1",
            area_sqm=D("82.5"),
            occupancy=Occupancy.RENTED,
        )
    )
    session.flush()
    for kind, day, amount, month_only in (
        (PropertyValueKind.PURCHASE, date(2015, 3, 1), "1000000", True),
        (PropertyValueKind.APPRAISAL, date(2015, 3, 1), "1010000", False),
        (PropertyValueKind.TAX_ASSESSMENT, date(2024, 1, 1), "1500000.25", False),
    ):
        session.add(
            PropertyValue(account_id=account.id, date=day, amount=D(amount), kind=kind,
                          month_only=month_only)
        )  # fmt: skip
    session.flush()
    return account


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


@pytest.mark.real_migrations
def test_the_migration_widens_the_constraints_and_keeps_every_row() -> None:
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, BEFORE)
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO accounts (portfolio_id, institution, display_name, account_kind, cash_model,"
        " base_currency, portfolio_group) VALUES (:p, :i, :n, :k, 'inside', 'ILS', :g)"
    )
    add_import = text(
        "INSERT INTO imports (portfolio_id, account_id, institution, file_name, file_sha256,"
        " raw_path, imported_at, status) SELECT portfolio_id, id, institution, display_name, 's',"
        " 'r', '2026-01-01 00:00:00', 'committed' FROM accounts WHERE display_name = :n"
    )
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO portfolios (name, locale) VALUES ('p', 'he')"))
        portfolio = conn.execute(text("SELECT id FROM portfolios")).scalar_one()

    def account(name: str, institution: str, kind: str, group: str | None) -> dict[str, object]:
        return {"p": portfolio, "n": name, "i": institution, "k": kind, "g": group}

    def refused(**values: str) -> None:
        row = account("refused", "otsar", "brokerage", None) | values
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(insert, row)

    def stored() -> list[tuple[str, str, str, str | None]]:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT display_name, institution, account_kind, portfolio_group "
                     "FROM accounts ORDER BY id")
            )  # fmt: skip
            return [(r[0], r[1], r[2], r[3]) for r in rows]

    def imports() -> list[str]:
        with engine.connect() as conn:
            return list(conn.scalars(text("SELECT file_name FROM imports ORDER BY id")))

    old = [
        ("broker", "otsar", "bank_securities", None),
        ("fund", "clal", "pension", "investments"),
        ("gemel", "spark", "gemel", "retirement"),
    ]
    with engine.begin() as conn:
        for name, institution, kind, group in old:
            conn.execute(insert, account(name, institution, kind, group))
            conn.execute(add_import, {"n": name})
    for new in ({"i": "manual"}, {"k": "property"}, {"g": "real_estate"}):
        refused(**new)

    command.upgrade(cfg, AFTER)
    assert stored() == old and imports() == ["broker", "fund", "gemel"]
    for bad in ({"i": "other"}, {"k": "other"}, {"g": "other"}):
        refused(**bad)
    with engine.begin() as conn:
        conn.execute(insert, account("home", "manual", "property", "real_estate"))
        conn.execute(insert, account("moved", "otsar", "brokerage", "real_estate"))
        conn.execute(add_import, {"n": "home"})
        conn.execute(
            text(
                "INSERT INTO action_mappings (institution, raw_action, description_regex,"
                " condition, normalized_type, priority, is_seed, portfolio_id)"
                " VALUES ('manual', 'x', '', 'any', 'TAX', 0, false, :p)"
            ),
            {"p": portfolio},
        )
        conn.execute(
            text("INSERT INTO properties (account_id, country, occupancy) "
                 "SELECT id, 'IL', 'rented' FROM accounts WHERE display_name = 'home'")
        )  # fmt: skip

    command.downgrade(cfg, BEFORE)  # what the old constraints can't hold goes, and only that
    assert stored() == [*old, ("moved", "otsar", "brokerage", None)]
    assert imports() == ["broker", "fund", "gemel"]
    refused(k="property")
    engine.dispose()
    command.upgrade(cfg, "head")


@pytest.mark.postgres
def test_the_tables_hold_a_property_and_refuse_what_is_none(client: TestClient) -> None:
    portfolio = client.post("/api/portfolios", json={"name": "Dana"}).json()["id"]
    with database(client).sessions() as session:
        account_id = add_property(session, portfolio).id
        session.commit()

        assert session.get_one(Account, account_id).group is PortfolioGroup.REAL_ESTATE
        details = session.get_one(Property, account_id)
        assert details.area_sqm == D("82.5") and details.has_mortgage is None  # not said
        values = session.scalars(select(PropertyValue).order_by(PropertyValue.id)).all()
        assert [(v.kind, v.amount, v.month_only) for v in values] == [
            (PropertyValueKind.PURCHASE, D(1000000), True),
            (PropertyValueKind.APPRAISAL, D(1010000), False),
            (PropertyValueKind.TAX_ASSESSMENT, D("1500000.25"), False),
        ]

        def refused(day: date, kind: PropertyValueKind) -> None:
            row = PropertyValue(account_id=account_id, date=day, amount=D(1), kind=kind)
            with pytest.raises(IntegrityError), session.begin_nested():
                session.add(row)
                session.flush()

        refused(date(2016, 1, 1), PropertyValueKind.PURCHASE)  # a second purchase
        refused(date(2024, 1, 1), PropertyValueKind.TAX_ASSESSMENT)  # the same one twice

        # They go with the account, whatever deletes it.
        session.execute(delete(Account).where(Account.id == account_id))
        session.commit()
        for model in (Property, PropertyValue):
            assert session.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.postgres
def test_a_property_made_by_the_next_release_changes_no_total(client: TestClient) -> None:
    """Going back a release: the pages load with such an account, and every number stays."""
    otsar, exc = build(client, "30/06/2025")
    moved = client.patch(f"/api/accounts/{exc.id}", json={"portfolio_group": "retirement"})
    assert moved.status_code == 200
    scopes: list[dict[str, str]] = [{}, {"group": "investments"}, {"group": "retirement"}]

    def totals() -> list[object]:
        found: list[object] = []
        for scope in scopes:
            summary = client.get("/api/analytics/summary", params=END | scope).json()
            found.append((summary["total"]["value"], summary["total"]["nominal"]))
            groups = [(g["group"], g["value"]) for g in summary["group_totals"]]
            assert [g for g, _ in groups] == ([] if scope else ["investments", "retirement"])
            found.append(groups)
            costs = client.get("/api/analytics/costs", params=END | scope).json()
            found.append((costs["rows"], costs["totals"]))
            day = {"day": END["end"]} | scope
            found.append(client.get("/api/analytics/allocation", params=day).json()["by_class"])
        return found

    before = totals()
    with database(client).sessions() as session:
        home = add_property(session, otsar.portfolio_id).id
        session.commit()
    assert totals() == before

    listed = client.get("/api/accounts").json()
    [shown] = [a for a in listed if a["id"] == home]
    assert (shown["institution"], shown["account_kind"], shown["group"]) == (
        "manual", "property", "real_estate"
    )  # fmt: skip
    for path in ("/api/health", "/api/health/open-counts", "/api/transactions",
                 "/api/analytics/value-series", "/api/analytics/returns?by=year"):  # fmt: skip
        assert client.get(path).status_code == 200, path
    warm(database(client))  # computes the figures of every group there is an account in


def test_the_api_refuses_the_new_values(client: TestClient) -> None:
    client.post("/api/portfolios", json={"name": "Dana"})
    made = client.post("/api/accounts", json={"institution": "otsar", "display_name": "A"}).json()
    for body in (
        {"institution": "manual", "display_name": "Home"},
        {"institution": "manual", "display_name": "Home", "account_kind": "property"},
        {"institution": "spark", "display_name": "Home", "account_kind": "property"},
    ):
        error(client.post("/api/accounts", json=body), 422, "invalid_request")
    url = f"/api/accounts/{made['id']}"
    error(client.patch(url, json={"portfolio_group": "real_estate"}), 422, "invalid_request")
    new = {"new_account": {"account_kind": "property"}}
    error(client.patch("/api/imports/1", json=new), 422, "invalid_request")
    for page in ("summary", "returns", "costs", "allocation", "value-series"):
        resp = client.get(f"/api/analytics/{page}", params={"group": "real_estate"})
        error(resp, 422, "invalid_request")
    [account] = client.get("/api/accounts").json()
    assert account["group"] == "investments" and account["group_is_default"]


def test_the_cli_refuses_the_new_group(capsys: pytest.CaptureFixture[str]) -> None:
    assert OFFERED_GROUPS == (PortfolioGroup.INVESTMENTS, PortfolioGroup.RETIREMENT)
    for argv in (
        ["report", "--portfolio", "P", "--group", "real_estate"],
        ["accounts", "--portfolio", "P", "1", "--group", "real_estate"],
    ):
        with pytest.raises(SystemExit) as stopped:
            main(argv)
        assert stopped.value.code == 2
        assert "invalid choice: 'real_estate'" in capsys.readouterr().err


def test_a_manual_file_cannot_name_no_institution() -> None:
    assert Institution.MANUAL in NOT_OFFERED
    rows = [
        "tik manual history,1",
        "institution,manual",
        "covers,01/02/2025,30/06/2025",
        "date,action,security,quantity,price,currency,amount",
        "03/03/2025,deposit,,,,ILS,10",
    ]
    with pytest.raises(ParseError, match=r"must name one of: otsar, .*clal \(") as stopped:
        ManualHistory().parse(ReportFile("m.csv", "\n".join(rows).encode()))
    assert "manual" not in str(stopped.value)
