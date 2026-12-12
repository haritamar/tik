"""The app's database role (`tik migrate --grant-app-role`): data access, no schema changes."""

import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from tik.cli import main
from tik.config import get_settings
from tik.db.app_role import AppRoleError, grant_app_role
from tik.db.migrate import migrate

pytestmark = pytest.mark.real_migrations


def _is_pg() -> bool:
    return make_url(get_settings().db_url).get_backend_name() == "postgresql"


def _app_url(role: str, password: str) -> str:
    return (
        make_url(get_settings().db_url)
        .set(username=role, password=password)
        .render_as_string(hide_password=False)
    )


@pytest.fixture
def role() -> Iterator[str]:
    name = f"tik_app_{uuid.uuid4().hex[:10]}"
    yield name
    if _is_pg():
        admin = _admin()
        with admin.connect() as conn:
            gone = not conn.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": name})
        admin.dispose()
        if gone:
            return
        engine = create_engine(get_settings().db_url, isolation_level="AUTOCOMMIT")
        with engine.connect() as conn:
            conn.execute(text(f'DROP OWNED BY "{name}"'))
            conn.execute(text(f'DROP ROLE "{name}"'))
        engine.dispose()


@pytest.mark.sqlite_only
def test_sqlite_is_a_no_op(capsys: pytest.CaptureFixture[str]) -> None:
    settings = get_settings()
    assert grant_app_role(settings.db_url, "postgresql+psycopg://a:b@h/d") is None
    assert main(["migrate", "--grant-app-role"]) == 0
    assert "skipped" in capsys.readouterr().out


@pytest.mark.postgres_only
def test_role_reads_and_writes_but_cannot_change_the_schema(role: str) -> None:
    migrate(get_settings())
    assert grant_app_role(get_settings().db_url, _app_url(role, "pw one")) == role
    app = create_engine(_app_url(role, "pw one"), isolation_level="AUTOCOMMIT")
    with app.connect() as conn:
        conn.execute(text("SELECT count(*) FROM portfolios")).scalar_one()
        conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        conn.execute(text("DELETE FROM portfolios"))
        for ddl in (
            "CREATE TABLE intruder (id integer)",
            "DROP TABLE portfolios",
            "ALTER TABLE portfolios ADD COLUMN extra integer",
            "TRUNCATE portfolios",
            "UPDATE alembic_version SET version_num = 'x'",
            "CREATE ROLE intruder",
        ):
            with pytest.raises(DBAPIError):
                conn.execute(text(ddl))
    app.dispose()
    owner = create_engine(get_settings().db_url)
    with owner.connect() as conn:
        members = conn.scalar(
            text(
                "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
                "WHERE r.rolname = :r"
            ),
            {"r": role},
        )
        flags = conn.execute(
            text("SELECT rolsuper, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname = :r"),
            {"r": role},
        ).one()
    owner.dispose()
    assert members == 0
    assert tuple(flags) == (False, False, False)


@pytest.mark.postgres_only
def test_tables_the_owner_adds_later_are_reachable(role: str) -> None:
    migrate(get_settings())
    grant_app_role(get_settings().db_url, _app_url(role, "pw"))
    owner = create_engine(get_settings().db_url, isolation_level="AUTOCOMMIT")
    with owner.connect() as conn:
        conn.execute(text("CREATE TABLE later (id serial PRIMARY KEY, v integer)"))
    owner.dispose()
    app = create_engine(_app_url(role, "pw"), isolation_level="AUTOCOMMIT")
    with app.connect() as conn:  # the sequence is usable too
        conn.execute(text("INSERT INTO later (v) VALUES (1)"))
        assert conn.execute(text("SELECT count(*) FROM later")).scalar_one() == 1
    app.dispose()


@pytest.mark.postgres_only
def test_second_run_is_idempotent_and_changes_the_password(role: str) -> None:
    migrate(get_settings())
    url = get_settings().db_url
    tricky = 'it\'s "second" \\ %s'
    grant_app_role(url, _app_url(role, "first"))
    grant_app_role(url, _app_url(role, "first"))
    grant_app_role(url, _app_url(role, tricky))
    old = create_engine(_app_url(role, "first"))
    with pytest.raises(DBAPIError), old.connect():
        pass
    old.dispose()
    new = create_engine(_app_url(role, tricky))
    with new.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM portfolios")).scalar_one() == 0
    new.dispose()


@pytest.mark.postgres_only
def test_refuses_a_role_in_another_role_and_bad_urls(role: str) -> None:
    migrate(get_settings())
    url = get_settings().db_url
    grant_app_role(url, _app_url(role, "pw"))
    owner = create_engine(url, isolation_level="AUTOCOMMIT")
    with owner.connect() as conn:
        conn.execute(text(f'GRANT pg_read_all_data TO "{role}"'))
    owner.dispose()
    with pytest.raises(AppRoleError, match="member of another role"):
        grant_app_role(url, _app_url(role, "pw"))
    with pytest.raises(AppRoleError, match="user and a password"):
        grant_app_role(url, "postgresql+psycopg://onlyuser@h/d")
    own = make_url(url).username or ""
    with pytest.raises(AppRoleError, match="owner's role"):
        grant_app_role(url, _app_url(own, "x"))


@pytest.mark.postgres_only
def test_cli_grants_from_the_environment(
    role: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TIK_APP_DB_URL", _app_url(role, "secret-pw"))
    assert main(["migrate", "--grant-app-role"]) == 0
    out = capsys.readouterr().out
    assert role in out and "secret-pw" not in out
    monkeypatch.delenv("TIK_APP_DB_URL")
    assert main(["migrate", "--grant-app-role"]) == 1


def _admin() -> Engine:
    from tests.conftest import PG_URL

    assert PG_URL
    return create_engine(PG_URL, isolation_level="AUTOCOMMIT")


@pytest.fixture
def neon_like(monkeypatch: pytest.MonkeyPatch, role: str) -> Iterator[tuple[str, str]]:
    """Like Neon: the owner is no superuser, can create roles and is a member of a role with the
    powers it lacks. Yields (owner role, database)."""
    from tests.conftest import PG_URL

    tag = uuid.uuid4().hex[:10]
    su, owner, database = f"neon_su_{tag}", f"tik_owner_{tag}", f"tik_neon_{tag}"
    admin = _admin()
    with admin.connect() as conn:
        conn.execute(text(f'CREATE ROLE "{su}" NOLOGIN CREATEDB CREATEROLE REPLICATION BYPASSRLS'))
        conn.execute(text(f"CREATE ROLE \"{owner}\" LOGIN PASSWORD 'o' CREATEDB CREATEROLE"))
        conn.execute(text(f'GRANT "{su}" TO "{owner}"'))
        conn.execute(text(f'CREATE DATABASE "{database}" OWNER "{owner}"'))
    url = (
        make_url(PG_URL)
        .set(username=owner, password="o", database=database)
        .render_as_string(hide_password=False)
    )
    monkeypatch.setenv("TIK_DB_URL", url)
    yield owner, database
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
        conn.execute(text(f'DROP ROLE IF EXISTS "{role}"'))  # its privileges went with the database
        conn.execute(text(f'DROP OWNED BY "{owner}"'))
        conn.execute(text(f'DROP ROLE IF EXISTS "{owner}"'))
        conn.execute(text(f'DROP ROLE IF EXISTS "{su}"'))
    admin.dispose()


@pytest.mark.postgres_only
def test_a_non_superuser_owner_can_create_then_update_the_role(
    neon_like: tuple[str, str], role: str
) -> None:
    migrate(get_settings())
    url = get_settings().db_url
    assert grant_app_role(url, _app_url(role, "one")) == role
    assert grant_app_role(url, _app_url(role, "two")) == role
    app = create_engine(_app_url(role, "two"))
    with app.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM portfolios")).scalar_one() == 0
    app.dispose()


@pytest.mark.postgres_only
def test_a_role_that_existed_with_more_rights_is_cut_back(role: str) -> None:
    migrate(get_settings())
    url = get_settings().db_url
    grant_app_role(url, _app_url(role, "pw"))
    owner = create_engine(url, isolation_level="AUTOCOMMIT")
    with owner.connect() as conn:
        conn.execute(text(f'ALTER ROLE "{role}" CREATEDB'))
        conn.execute(text(f'GRANT ALL ON ALL TABLES IN SCHEMA public TO "{role}"'))
        conn.execute(text(f'GRANT CREATE ON SCHEMA public TO "{role}"'))
    owner.dispose()
    grant_app_role(url, _app_url(role, "pw"))
    app = create_engine(_app_url(role, "pw"), isolation_level="AUTOCOMMIT")
    with app.connect() as conn:
        for ddl in ("TRUNCATE portfolios", "CREATE TABLE intruder (id integer)"):
            with pytest.raises(DBAPIError):
                conn.execute(text(ddl))
    app.dispose()


@pytest.mark.postgres_only
def test_a_role_with_replication_is_refused_before_any_password(role: str) -> None:
    migrate(get_settings())
    url = get_settings().db_url
    owner = create_engine(url, isolation_level="AUTOCOMMIT")
    with owner.connect() as conn:
        conn.execute(text(f"CREATE ROLE \"{role}\" LOGIN REPLICATION PASSWORD 'old'"))
    owner.dispose()
    with pytest.raises(AppRoleError, match="replication"):
        grant_app_role(url, _app_url(role, "new"))
    old = create_engine(_app_url(role, "old"))
    with old.connect():  # the password was not changed
        pass
    old.dispose()
