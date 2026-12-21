"""Alembic 环境（async 模板）。

URL 从应用配置（DATABASE_URL）注入；迁移用 asyncpg 驱动执行。
"""

from __future__ import annotations

import asyncio
import sys
from logging.config import fileConfig
from pathlib import Path

from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.persistence.models import Base  # noqa: E402
from app.core.config import get_settings  # noqa: E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# ConfigParser treats percent-encoded URL credentials as interpolation syntax.
config.set_main_option("sqlalchemy.url", get_settings().database_url.replace("%", "%%"))

target_metadata = Base.metadata

# Created by 0001, with map_asset renamed in 0008. Only these five tables
# are maintained by hand-written revisions without a corresponding ORM model.
_DDL_ONLY_TABLES = {
    "site_credential",
    "approval_policy",
    "map_asset_legacy",
    "kernel_profile",
    "adapter_registry",
}


def include_name(name: str | None, type_: str, parent_names: object) -> bool:
    if type_ == "table" and name in _DDL_ONLY_TABLES:
        return name in target_metadata.tables
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_name=include_name,
        compare_type=True,
    )
    with context.begin_transaction():
        if connection.dialect.name == "postgresql":
            # Site and center may start against the same DB simultaneously.
            connection.execute(text("SELECT pg_advisory_xact_lock(7217800365678997)"))
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        do_run_migrations(connection)
    else:
        asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
