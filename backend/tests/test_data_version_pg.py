"""The data version on Postgres (old#528): a counter that triggers move once per committed
transaction that wrote a table the figures read, from any connection or process."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.api.routes.dataversion import version_of
from tik.db.enums import FxSource, JobKind, JobStatus
from tik.db.migration_util import (
    DATA_VERSION_EXCLUDED,
    DATA_VERSION_TRIGGER,
    DATA_VERSION_TRUNCATE_TRIGGER,
    data_version_triggers,
)
from tik.db.models import AnalyticsCache, Base, FxRate, Job, Portfolio
from tik.db.session import make_engine

pytestmark = pytest.mark.postgres_only


@pytest.fixture
def engine() -> Iterator[Engine]:
    url = os.environ["TIK_DB_URL"]
    engine = make_engine(url)
    yield engine
    engine.dispose()


def counter(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT value FROM data_version WHERE id = 1")).scalar_one())


def test_the_migration_starts_the_counter_at_zero(engine: Engine) -> None:
    assert counter(engine) == 0
    with Session(engine) as session:
        assert version_of(str(engine.url), session) == "pg:0"


def test_a_missing_counter_or_session_is_static(engine: Engine) -> None:
    assert version_of(str(engine.url)) == "static"
    with Session(engine) as session:
        session.execute(text("DROP TABLE analytics_cache"))
        session.execute(text("DROP TABLE data_version"))
        session.commit()
        assert version_of(str(engine.url), session) == "static"


def test_every_table_the_figures_may_read_has_the_triggers(engine: Engine) -> None:
    """A model's table that is neither counted nor listed as excluded fails here: a migration that
    adds a table calls `add_data_version_triggers` (or lists it in `DATA_VERSION_EXCLUDED`)."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "WHERE NOT t.tgisinternal AND t.tgname LIKE 'tik_data_version%'"
            )
        ).all()
    found: dict[str, set[str]] = {}
    for table, trigger in rows:
        found.setdefault(table, set()).add(trigger)
    counted = set(Base.metadata.tables) - DATA_VERSION_EXCLUDED
    assert counted, "no table is counted"
    for table in counted:
        assert found.get(table) == {DATA_VERSION_TRIGGER, DATA_VERSION_TRUNCATE_TRIGGER}, table
    assert set(found) == counted  # the excluded ones have none
    assert {"users", "jobs", "feedback", "error_log", "notifications"} <= DATA_VERSION_EXCLUDED


def test_the_helper_gives_both_triggers() -> None:
    first, second = data_version_triggers("things")
    assert "CREATE CONSTRAINT TRIGGER tik_data_version AFTER INSERT OR UPDATE OR DELETE" in first
    assert 'ON "things" DEFERRABLE INITIALLY DEFERRED FOR EACH ROW' in first
    assert "AFTER TRUNCATE" in second and "FOR EACH STATEMENT" in second


def test_each_kind_of_write_moves_the_counter(engine: Engine) -> None:
    seen = counter(engine)

    def moved() -> bool:
        nonlocal seen
        now = counter(engine)
        before, seen = seen, now
        return now == before + 1  # once per transaction, however many rows

    with Session(engine) as session:  # ORM add
        session.add(Portfolio(name="One"))
        session.commit()
    assert moved()
    with Session(engine) as session:  # ORM update
        session.scalars(select(Portfolio)).one().name = "Two"
        session.commit()
    assert moved()
    with Session(engine) as session:  # bulk update()
        session.execute(update(Portfolio).values(name="Three"))
        session.commit()
    assert moved()
    with Session(engine) as session:  # raw SQL
        session.execute(text("UPDATE portfolios SET name = 'Four'"))
        session.commit()
    assert moved()
    with Session(engine) as session:  # ORM delete
        session.delete(session.scalars(select(Portfolio)).one())
        session.commit()
    assert moved()
    with Session(engine) as session:  # bulk delete()
        session.add(Portfolio(name="Five"))
        session.commit()
        assert moved()
        session.execute(delete(Portfolio))
        session.commit()
    assert moved()
    with Session(engine) as session:  # raw SQL insert and delete
        session.execute(text("INSERT INTO portfolios (name, locale) VALUES ('Six', 'he')"))
        session.commit()
        assert moved()
        session.execute(text("DELETE FROM portfolios"))
        session.commit()
    assert moved()
    with Session(engine) as session:  # truncate (no row trigger fires for it)
        session.execute(text("TRUNCATE security_splits"))
        session.commit()
    assert moved()


def test_a_transaction_of_many_rows_and_tables_moves_it_once(engine: Engine) -> None:
    before = counter(engine)
    with Session(engine) as session:
        session.add_all([Portfolio(name=f"P{i}") for i in range(5)])
        session.flush()
        session.add_all(
            FxRate(currency="USD", date=date(2025, 1, 1 + i), source=FxSource.BOI, rate_to_ils=D(4))
            for i in range(5)
        )
        session.flush()
        session.execute(update(Portfolio).values(name="again"))
        assert counter(engine) == before  # nothing is visible, nothing moved, until the commit
        session.commit()
    assert counter(engine) == before + 1


def test_a_write_from_another_connection_moves_it(engine: Engine) -> None:
    other = make_engine(str(engine.url.render_as_string(hide_password=False)))
    before = counter(engine)
    with Session(other) as session:
        session.add(Portfolio(name="Elsewhere"))
        session.commit()
    other.dispose()
    assert counter(engine) == before + 1


def test_a_rolled_back_write_and_writes_to_excluded_tables_leave_it(engine: Engine) -> None:
    before = counter(engine)
    with Session(engine) as session:
        session.add(Portfolio(name="Never"))
        session.flush()
        session.rollback()
    assert counter(engine) == before
    with Session(engine) as session:
        session.add(
            Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED,
                created_at=datetime.now(UTC))
        )  # fmt: skip
        session.commit()
        session.add(Portfolio(name="Cache"))
        session.commit()
    assert counter(engine) == before + 1  # only the portfolio
    middle = counter(engine)
    with Session(engine) as session:
        portfolio_id = session.scalars(select(Portfolio.id)).one()
        session.add(
            AnalyticsCache(portfolio_id=portfolio_id, endpoint="e", params="{}", data_version="v",
                           today="t", code_version="c", body="{}", computed_at=datetime.now(UTC))
        )  # fmt: skip
        session.commit()
        session.execute(update(Job).values(status=JobStatus.FAILED))
        session.commit()
        session.execute(text("UPDATE data_version SET value = value WHERE id = 1"))
        session.commit()
    assert counter(engine) == middle


def test_the_new_value_is_visible_exactly_when_the_data_is(engine: Engine) -> None:
    """The bump is deferred to the commit: a reader never sees the new version before the data."""
    before = counter(engine)
    writer = Session(engine)
    writer.add(Portfolio(name="Pending"))
    writer.flush()
    with Session(engine) as reader:
        assert reader.scalars(select(Portfolio)).all() == []
        assert counter(engine) == before
    writer.commit()
    with Session(engine) as reader:
        assert len(reader.scalars(select(Portfolio)).all()) == 1
    assert counter(engine) == before + 1
    writer.close()


def test_the_data_version_route_follows_the_counter() -> None:
    with TestClient(create_app()) as client:
        first = client.get("/api/data-version").json()["version"]
        assert first.startswith("pg:")
        assert client.get("/api/data-version").json()["version"] == first
        assert client.post("/api/portfolios", json={"name": "Dana"}).status_code == 201
        second = client.get("/api/data-version").json()["version"]
        assert second != first
        assert client.get("/api/data-version").json()["version"] == second


def test_a_write_from_another_process_moves_the_route() -> None:
    """Another process (a job, a second server instance) writes: the route sees it (old#541)."""
    write = (
        "import os\n"
        "from sqlalchemy import text\n"
        "from tik.db.session import make_engine\n"
        "engine = make_engine(os.environ['TIK_DB_URL'])\n"
        "with engine.begin() as conn:\n"
        "    conn.execute(text(\"INSERT INTO portfolios (name, locale) VALUES ('Away', 'he')\"))\n"
        "engine.dispose()\n"
    )
    with TestClient(create_app()) as client:
        first = client.get("/api/data-version").json()["version"]
        subprocess.run([sys.executable, "-c", write], check=True, timeout=60, env=os.environ)
        second = client.get("/api/data-version").json()["version"]
        assert second == f"pg:{int(first.removeprefix('pg:')) + 1}"
