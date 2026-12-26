"""Alembic environment: DB URL from tik config, metadata from tik models."""

from __future__ import annotations

import logging
from logging.config import fileConfig

from alembic import context
from sqlalchemy import Column, engine_from_config, pool
from sqlalchemy.schema import SchemaItem

from tik.config import get_settings
from tik.db import models
from tik.db.base import RETIRED_COLUMNS, RETIRED_TABLES
from tik.db.session import sqlite_path

config = context.config
if config.config_file_name is not None and not any(
    getattr(h, "_tik_logsafe", False) for h in logging.getLogger().handlers
):
    # Keep tik's own loggers alive when migrations run in-process (`tik migrate`); and leave
    # logging as it is when tik has already set it up (`tik.logsafe`): fileConfig would replace
    # its handlers.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# tik.db.migrate passes its settings' URL; plain `alembic` CLI runs read the environment.
db_url = config.attributes.get("db_url") or get_settings().db_url
config.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
target_metadata = models.Base.metadata

db_file = sqlite_path(db_url)
if db_file is not None:
    db_file.parent.mkdir(parents=True, exist_ok=True)


def include_object(
    item: SchemaItem, name: str | None, type_: str, _reflected: bool, _compare_to: object
) -> bool:
    """Autogenerate leaves a retired table or column alone (in the database, not in the models)."""
    if isinstance(item, Column):
        return f"{item.table.name}.{item.name}" not in RETIRED_COLUMNS
    return not (type_ == "table" and name in RETIRED_TABLES)


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
            include_object=include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
