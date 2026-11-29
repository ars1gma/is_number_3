"""Отдельная история миграций для схемы simulators."""

import asyncio

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from orchestrator.config import get_settings

SIMULATOR_SCHEMA = "simulators"


def _include_name(name: str | None, type_: str, parent_names: dict) -> bool:
    """Пускает в сравнение только схему имитаторов."""
    if type_ == "schema":
        return name in (SIMULATOR_SCHEMA, None)
    return True


def _include_object(
    object_: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Миграции имитаторов не создают и не удаляют объекты чужих схем (в том числе public)."""
    if type_ == "table":
        return getattr(object_, "schema", None) in (SIMULATOR_SCHEMA, None)
    return True


def _configure(**kwargs: object) -> None:
    context.configure(
        version_table_schema=SIMULATOR_SCHEMA,
        include_schemas=True,
        include_name=_include_name,
        include_object=_include_object,
        **kwargs,
    )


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
