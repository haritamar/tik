"""Helpers for Alembic revisions.

Hosted tik runs on Postgres, which starts from one baseline revision (`pg_baseline`) that
creates the whole current schema. Every revision before it describes how a local SQLite file
got there (many rebuild tables in SQLite batch mode), so on any other database they do nothing.
New revisions are written for both dialects and do not use this decorator.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps

from alembic import op


def _only_on(dialect: str) -> Callable[[Callable[[], None]], Callable[[], None]]:
    def decorate(fn: Callable[[], None]) -> Callable[[], None]:
        @wraps(fn)
        def wrapper() -> None:
            if op.get_context().dialect.name == dialect:
                fn()

        return wrapper

    return decorate


# Run a revision's `upgrade()` or `downgrade()` on one dialect only. `sqlite_only` marks every
# revision before the baseline; `postgres_only` marks the baseline itself.
sqlite_only = _only_on("sqlite")
postgres_only = _only_on("postgresql")


# The data version on Postgres (old#528): a one-row counter (`data_version`) that moves once for
# every committed transaction that wrote a table the figures read, whichever process wrote it
# (the service, a Cloud Run Job, a script), through the ORM, a bulk `update()`/`delete()` or raw
# SQL, because the triggers live in the database. It is read by the UI's data-version poll, the
# Transactions totals cache and the analytics cache.
#
# Why deferred constraint triggers: the counter row is updated at commit time, after every other
# lock the transaction took, so writers never deadlock on it and hold its row lock only for the
# commit itself; and the new value becomes visible exactly when the data does (a sequence's
# value would be visible before the commit, so a reader could store old data under a new version).
# The function bumps at most once per transaction (a setting local to the transaction marks it),
# so a bulk import is one update of the counter, not one per row. TRUNCATE can't fire a row
# trigger: a statement trigger (not deferrable) covers it.
#
# Tables the figures never read, that are written often or are private, don't bump it (a refresh
# job's own row or a notification would otherwise make every page refetch): this list. A table
# that is new is counted by default: a migration that adds one calls `add_data_version_triggers`
# (a test fails when a model's table has no trigger and isn't listed here).
DATA_VERSION_EXCLUDED = frozenset({
    "users", "user_secrets", "push_devices", "notifications", "memberships", "invitations",
    "allowed_people", "jobs", "feedback", "error_log", "data_version", "analytics_cache",
    "alembic_version", "connector_clients", "connector_requests", "connections", "connector_codes",
    "connector_tokens", "proposals", "security_suggestions", "security_suggestion_links",
    "security_suggestion_senders", "connector_changes",
    "connector_files",
})  # fmt: skip

DATA_VERSION_TRIGGER = "tik_data_version"
DATA_VERSION_TRUNCATE_TRIGGER = "tik_data_version_truncate"
DATA_VERSION_FUNCTION = "tik_bump_data_version"

CREATE_DATA_VERSION_FUNCTION = f"""
CREATE OR REPLACE FUNCTION {DATA_VERSION_FUNCTION}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF current_setting('tik.data_version_bumped', true) IS DISTINCT FROM 'on' THEN
    PERFORM set_config('tik.data_version_bumped', 'on', true);
    UPDATE data_version SET value = value + 1 WHERE id = 1;
  END IF;
  RETURN NULL;
END;
$$
"""


def data_version_triggers(table: str) -> list[str]:
    """The statements that make writes to `table` move the data version (Postgres)."""
    return [
        f"CREATE CONSTRAINT TRIGGER {DATA_VERSION_TRIGGER} AFTER INSERT OR UPDATE OR DELETE "
        f'ON "{table}" DEFERRABLE INITIALLY DEFERRED FOR EACH ROW '
        f"EXECUTE FUNCTION {DATA_VERSION_FUNCTION}()",
        f'CREATE TRIGGER {DATA_VERSION_TRUNCATE_TRIGGER} AFTER TRUNCATE ON "{table}" '
        f"FOR EACH STATEMENT EXECUTE FUNCTION {DATA_VERSION_FUNCTION}()",
    ]


def drop_data_version_triggers(table: str) -> list[str]:
    return [
        f'DROP TRIGGER IF EXISTS {DATA_VERSION_TRIGGER} ON "{table}"',
        f'DROP TRIGGER IF EXISTS {DATA_VERSION_TRUNCATE_TRIGGER} ON "{table}"',
    ]


def add_data_version_triggers(table: str) -> None:
    """For a migration that creates a table the figures may read (Postgres only; SQLite has no
    triggers here: its data version is the file's change counter)."""
    if op.get_context().dialect.name == "postgresql":
        for statement in data_version_triggers(table):
            op.execute(statement)
