"""Отдельная история миграций для схемы simulators."""

import asyncio

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from orchestrator.config import get_settings


def _configure(**kwargs: object) -> None:
    context.configure(version_table_schema="simulators", include_schemas=True, **kwargs)


def _migrate(connection: Connection) -> None:
    _configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def _run() -> None:
    engine = create_async_engine(get_settings().database_url, poolclass=pool.NullPool)
    try:
        async with engine.begin() as connection:
            # Все имитаторы используют одну историю миграций.
            await connection.exec_driver_sql(
                "SELECT pg_advisory_xact_lock(hashtext('is-number-3-simulators'), 0)"
            )
            await connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS simulators")
            await connection.run_sync(_migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    _configure(url=get_settings().database_url, literal_binds=True)
    with context.begin_transaction():
        context.execute("CREATE SCHEMA IF NOT EXISTS simulators")
        context.run_migrations()
else:
    asyncio.run(_run())
