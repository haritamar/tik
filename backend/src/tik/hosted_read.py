"""Read a server's database, never write it (old#581).

`python -m tik.hosted_read tik ARGS...` runs a tik command and `python -m tik.hosted_read sql SQL`
one SQL statement, with the app role's address in TIK_DB_URL for that one command. Both:

- open the database read-only (TIK_DB_READ_ONLY, set here whatever the caller did): on Postgres
  every transaction is read-only in the server itself (`tik.db.session`), so a write fails there,
  whatever runs;
- first refuse when the database has a user outside the allowlist, TIK_HOSTED_READ_USERS (sign-in
  emails, comma-separated, any case), read from the environment or else from the repo's `.env`
  (that one line only). The refusal says only how many users are outside it. The built-in local
  user is no person and never counts.

The allowlist names the users whose data these commands may read, amounts included.
Nothing here prints the database's address.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from sqlalchemy import Connection, Engine, select
from sqlalchemy.exc import DBAPIError, OperationalError

from tik.config import REPO_ROOT, get_settings
from tik.db.models import User
from tik.db.session import make_engine

ALLOWLIST_ENV = "TIK_HOSTED_READ_USERS"
READ_ONLY_ENV = "TIK_DB_READ_ONLY"
DOTENV = REPO_ROOT / ".env"

USAGE = "usage: python -m tik.hosted_read tik ARGS... | sql STATEMENT"
CONNECT_FAILED = (
    "Couldn't reach the database: check the address, the network, the certificates and the "
    "password."
)


def _dotenv_value(path: Path, key: str) -> str | None:
    """`key`'s value in a dotenv file (the last one wins, quotes stripped), reading no other
    line's value into anything kept; None when the file or the key is missing."""
    if not path.is_file():
        return None
    found: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        line = line.removeprefix("export ").lstrip()
        name, sep, value = line.partition("=")
        if sep and name.strip() == key:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            found = value
    return found


def allowlist(env: Mapping[str, str], dotenv: Path = DOTENV) -> frozenset[str]:
    """The allowlisted sign-in emails, lower case: the environment's TIK_HOSTED_READ_USERS, or
    else `.env`'s."""
    raw = env.get(ALLOWLIST_ENV)
    if raw is None:
        raw = _dotenv_value(dotenv, ALLOWLIST_ENV)
    return frozenset(e.strip().lower() for e in (raw or "").split(",") if e.strip())


def users_outside(engine: Engine, allowed: frozenset[str]) -> int:
    """How many users (the built-in local one aside) have an email outside `allowed`."""
    with engine.connect() as connection:
        emails = connection.scalars(select(User.email).where(User.is_local.is_(False))).all()
    return sum(1 for e in emails if e.strip().lower() not in allowed)


def refusal(engine: Engine, allowed: frozenset[str]) -> str | None:
    """Why reading is refused, or None when every user is allowlisted."""
    if not allowed:
        return (
            f"{ALLOWLIST_ENV} is empty or not set (in the environment or .env): name the users "
            "whose data may be read, by their sign-in emails, comma-separated."
        )
    outside = users_outside(engine, allowed)
    if outside:
        return (
            f"Refused: {outside} user(s) of this database are not in {ALLOWLIST_ENV}. Reads stop "
            "until whoever runs tik decides how to scope them (per portfolio, or masked)."
        )
    return None


# Statements whose effect outlives the transaction's rollback, on a server connection that
# Neon's pooler (PgBouncer in transaction mode, which resets nothing) then gives to the app.
# A DO block can run any of the others from a string.
SESSION_STATEMENTS = frozenset({"prepare", "deallocate", "discard", "load", "do"})
# psycopg refuses COPY in `execute` and leaves the connection busy, so nothing can follow it.
REFUSED_STATEMENTS = SESSION_STATEMENTS | {"copy"}


# Whitespace, parentheses and `--` comments (Postgres ends one at a carriage return too) before
# the first keyword; block comments nest, so `_without_leading_noise` counts their marks.
_LEADING_NOISE = re.compile(r"(?:[\s(]|--[^\n\r]*)*")
_COMMENT_MARK = re.compile(r"/\*|\*/")
_KEYWORD = re.compile(r"\w+")


def _without_leading_noise(sql: str) -> str:
    """The text from its first keyword on, as Postgres reads it: empty when there is none, or
    when a block comment before it isn't closed."""
    at = 0
    while True:
        noise = _LEADING_NOISE.match(sql, at)
        at = noise.end() if noise else at
        if not sql.startswith("/*", at):
            return sql[at:]
        depth = 0
        for mark in _COMMENT_MARK.finditer(sql, at):
            depth += 1 if mark.group() == "/*" else -1
            if depth == 0:
                at = mark.end()
                break
        else:
            return ""


def one_statement(sql: str) -> str | None:
    """The statement without trailing semicolons, or None when the text holds more than one
    (any `;` left, even inside a quoted string: rewrite it without one), none, or one of
    `REFUSED_STATEMENTS`."""
    statement = sql.strip().rstrip(";").rstrip()
    if not statement or ";" in statement:
        return None
    command = _without_leading_noise(statement)
    keyword = _KEYWORD.match(command)  # ends at a comment or a quote too: `PREPARE/**/p`
    if not command or (keyword and keyword.group().lower() in REFUSED_STATEMENTS):
        return None
    return statement


def _cell(value: object) -> str:
    return "" if value is None else str(value).replace("\t", " ").replace("\n", " ")


def run_sql(engine: Engine, sql: str, out: Callable[[str], None]) -> int:
    """Run one statement in a read-only transaction and print its rows, tab-separated under a
    header line, then their count. The transaction is always rolled back, so a `SET` or
    `set_config` the statement made doesn't stay on a pooled server connection, and on Postgres
    the session's advisory locks are released after it (they outlive a rollback)."""
    statement = one_statement(sql)
    if statement is None:
        out(
            "Give exactly one SQL statement (no ';' inside it, not even in a quoted string), "
            "one that doesn't change the session (PREPARE, DEALLOCATE, DISCARD, LOAD, DO) and "
            "isn't COPY."
        )
        return 2
    try:
        with engine.connect() as connection:
            try:
                return _execute(connection, statement, out)
            finally:
                connection.rollback()
    except engine.dialect.loaded_dbapi.OperationalError:
        # The driver's own: `_execute`'s cursor isn't SQLAlchemy's.
        out(CONNECT_FAILED)
        return 1
    except DBAPIError as e:
        # A session the server ended on a timeout is an InternalError in psycopg.
        if not isinstance(e, OperationalError) and not e.connection_invalidated:
            raise
        out(CONNECT_FAILED)
        return 1


def _execute(connection: Connection, statement: str, out: Callable[[str], None]) -> int:
    """Run the statement inside one transaction, which the caller rolls back. On Postgres the
    session's advisory locks are released in that same transaction (through the pooler, a
    later one may be on another server connection), after a savepoint undoes a failed
    statement."""
    connection.begin()  # the read-only setup (`tik.db.session`), on this same connection
    # The driver's own cursor, given no parameters, so a `%` or `:name` in the text is never
    # read as a placeholder.
    dbapi = connection.dialect.loaded_dbapi
    postgres = connection.dialect.name == "postgresql"
    cursor = connection.connection.cursor()
    if postgres:
        cursor.execute("SAVEPOINT hosted_sql")
    try:
        try:
            cursor.execute(statement)
            # Read here too: SQLite computes later rows, and psycopg converts values, only now.
            rows = None if cursor.description is None else cursor.fetchall()
        except dbapi.Error as e:
            if postgres:
                cursor.execute("ROLLBACK TO SAVEPOINT hosted_sql")
            out(f"The database refused the statement: {str(e).strip()}")
            return 1
        if rows is None:
            out("(the statement returned no rows)")
            return 0
        out("\t".join(str(d[0]) for d in cursor.description))
        for row in rows:
            out("\t".join(_cell(v) for v in row))
        out(f"({len(rows)} row{'' if len(rows) == 1 else 's'})")
        return 0
    finally:
        if postgres:
            cursor.execute("SELECT pg_advisory_unlock_all()")


def main(argv: Sequence[str] | None = None, out: Callable[[str], None] = print) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in ("tik", "sql") or (args[0] == "sql" and len(args) != 2):
        out(USAGE)
        return 2
    os.environ[READ_ONLY_ENV] = "1"  # every engine below, the tik command's included
    settings = get_settings()
    engine = make_engine(settings.db_url, read_only=True, hide_parameters=True)
    try:
        try:
            why = refusal(engine, allowlist(os.environ))
        except OperationalError:
            out(CONNECT_FAILED)
            return 1
        if why is not None:
            out(why)
            return 1
        if args[0] == "sql":
            return run_sql(engine, args[1], out)
    finally:
        engine.dispose()
    from tik.cli import main as tik_main

    return tik_main(args[1:])


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
