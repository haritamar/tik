"""The hosted app's database role: data access only, no schema changes.

The deploy's migrate job connects as the schema's owner (`TIK_DB_URL`) and, after `tik migrate`,
makes the role named in `TIK_APP_DB_URL` match that URL's password and the grants below. The
app then connects as that role, which can read and write tik's tables but not create, alter or
drop anything, and is a member of no role (so not of Neon's `neon_superuser`). Idempotent: a
second run, with the same or a new password, ends in the same state. Neither URL nor password is
ever printed or put in an error.
"""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

TABLE_PRIVILEGES = "SELECT, INSERT, UPDATE, DELETE"
SEQUENCE_PRIVILEGES = "USAGE, SELECT"
# The migration history is the owner's: the app reads it (to check the schema is at head).
READ_ONLY_TABLES = ("alembic_version",)


class AppRoleError(RuntimeError):
    pass


def is_postgres(url: str) -> bool:
    return make_url(url).get_backend_name() == "postgresql"


def grant_app_role(owner_url: str, app_url: str) -> str | None:
    """Create or update the role of `app_url` on the database of `owner_url`, connected as the
    owner. Returns the role's name, or None when `owner_url` isn't Postgres (nothing to do)."""
    if not is_postgres(owner_url):
        return None
    from psycopg import sql

    app = make_url(app_url)
    role, password = app.username, app.password
    if not role or not password:
        raise AppRoleError("TIK_APP_DB_URL needs a user and a password")
    if role == make_url(owner_url).username:
        raise AppRoleError("TIK_APP_DB_URL names the owner's role; the app needs its own")

    engine = create_engine(owner_url)
    raw = engine.raw_connection()
    try:
        cur: Any = raw.cursor()

        def run(query: Any, params: Any = None) -> None:
            cur.execute(query, params)

        who = sql.Identifier(role)
        run("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
        verb = "ALTER" if cur.fetchone() is not None else "CREATE"
        # Only what a role manager may set: on Neon the owner is not a superuser, and Postgres 16+
        # refuses it NOSUPERUSER, NOREPLICATION or NOBYPASSRLS. The rest is checked, not set.
        # The password comes last, after every check, because Postgres logs a failing statement.
        run(sql.SQL("{} ROLE {} LOGIN NOCREATEDB NOCREATEROLE").format(sql.SQL(verb), who))

        run(
            "SELECT rolsuper, rolreplication, rolbypassrls, rolcreaterole, rolcreatedb "
            "FROM pg_roles WHERE rolname = %s",
            (role,),
        )
        names = ("superuser", "replication", "bypassrls", "createrole", "createdb")
        too_much = [n for n, on in zip(names, cur.fetchone(), strict=True) if on]
        if too_much:
            raise AppRoleError(f"the role {role} has attributes it must not: {', '.join(too_much)}")
        run(
            "SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
            "WHERE r.rolname = %s",
            (role,),
        )
        if cur.fetchone() is not None:
            raise AppRoleError(f"the role {role} is a member of another role; remove that first")
        run(sql.SQL("ALTER ROLE {} PASSWORD {}").format(who, sql.Literal(password)))

        run("SELECT current_database(), current_user")
        database, owner = cur.fetchone()
        db, owner_id = sql.Identifier(database), sql.Identifier(owner)
        # Start from nothing, so a role that existed with more rights ends up the same.
        for query in (
            "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {who}",
            "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {who}",
            "REVOKE ALL ON SCHEMA public FROM {who}",
            "REVOKE ALL ON DATABASE {db} FROM {who}",
            "GRANT CONNECT ON DATABASE {db} TO {who}",
            "GRANT USAGE ON SCHEMA public TO {who}",
            f"GRANT {TABLE_PRIVILEGES} ON ALL TABLES IN SCHEMA public TO {{who}}",
            f"GRANT {SEQUENCE_PRIVILEGES} ON ALL SEQUENCES IN SCHEMA public TO {{who}}",
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {{owner}} IN SCHEMA public "
            f"GRANT {TABLE_PRIVILEGES} ON TABLES TO {{who}}",
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {{owner}} IN SCHEMA public "
            f"GRANT {SEQUENCE_PRIVILEGES} ON SEQUENCES TO {{who}}",
        ):
            run(sql.SQL(cast(Any, query)).format(db=db, who=who, owner=owner_id))
        # PUBLIC holds TEMPORARY by default; the database's owner may take it away (a warning, not
        # an error, when not). Best effort: the app never needs temporary tables.
        run("SAVEPOINT public_temp")
        try:
            run(sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM PUBLIC").format(db))
        except Exception:
            run("ROLLBACK TO SAVEPOINT public_temp")
        for table in READ_ONLY_TABLES:
            run("SELECT to_regclass('public.' || %s) IS NOT NULL", (table,))
            if cur.fetchone()[0]:
                run(
                    sql.SQL("REVOKE INSERT, UPDATE, DELETE ON TABLE {} FROM {}").format(
                        sql.Identifier("public", table), who
                    )
                )
        run(
            "SELECT has_schema_privilege(%(r)s, 'public', 'CREATE'), "
            "has_database_privilege(%(r)s, current_database(), 'CREATE')",
            {"r": role},
        )
        if any(cur.fetchone()):
            raise AppRoleError(f"the role {role} can still create objects")
        raw.commit()
    except BaseException:
        raw.rollback()
        raise
    finally:
        raw.close()
        engine.dispose()
    return role
