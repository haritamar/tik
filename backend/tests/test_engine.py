"""The Postgres engine survives connections the server closed (Neon closes idle ones)."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from tik.db.session import make_engine


def test_a_postgres_engine_checks_pooled_connections() -> None:
    engine = make_engine("postgresql+psycopg://u:p@127.0.0.1:1/db")
    assert engine.pool._pre_ping
    assert engine.pool._recycle == 240


@pytest.mark.postgres_only
def test_a_connection_the_server_closed_is_replaced() -> None:
    engine = make_engine(os.environ["TIK_DB_URL"])
    with engine.connect() as conn:
        pid = conn.execute(text("SELECT pg_backend_pid()")).scalar_one()
    # The pooled connection dies server-side, as when Neon suspends an idle database.
    killer = make_engine(os.environ["TIK_DB_URL"])
    with killer.connect() as conn:
        assert conn.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid}).scalar_one()
    killer.dispose()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar_one() == 1
    engine.dispose()


@pytest.mark.postgres_only
def test_a_tests_database_is_made_when_something_first_connects(
    request: pytest.FixtureRequest,
) -> None:
    """The harness itself (`postgres_db` in conftest.py): many tests never connect, so their
    database is never made, and two threads that connect first both get the migrated one."""
    from tests.conftest import PG_URL

    assert PG_URL
    assert request.node.get_closest_marker("postgres")  # so CI's Postgres job runs this test
    url = os.environ["TIK_DB_URL"]
    server = create_engine(PG_URL)
    named = text("SELECT count(*) FROM pg_database WHERE datname = :name")
    name = {"name": make_url(url).database}
    with server.connect() as conn:
        assert conn.execute(named, name).scalar_one() == 0
    start = Barrier(2)

    def revisions(_: int) -> int:
        engine = make_engine(url)
        start.wait(timeout=10)
        with engine.connect() as conn:
            count = conn.execute(text("SELECT count(*) FROM alembic_version")).scalar_one()
        engine.dispose()
        return int(count)

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(revisions, range(2))) == [1, 1]
    with server.connect() as conn:
        assert conn.execute(named, name).scalar_one() == 1
    server.dispose()
