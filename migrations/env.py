"""Окружение Alembic для миграций оркестратора.

Соглашения зафиксированы здесь и описаны в `docs/storage.md`:

* миграции оркестратора управляют **только** схемой `public`;
* схема `simulators` принадлежит имитаторам: её таблицы не создаются,
  не изменяются и не удаляются миграциями оркестратора;
* таблица версий (`public.alembic_version`) лежит в схеме оркестратора,
  поэтому у имитаторов может быть своя история миграций.
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from orchestrator.config import get_settings
from orchestrator.database import SEARCH_PATH
from orchestrator.models import Base
from orchestrator.models.base import ORCHESTRATOR_SCHEMA

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

#: Схемы, которыми разрешено управлять миграциям оркестратора.
ALLOWED_SCHEMAS = {ORCHESTRATOR_SCHEMA, None}

#: Служебная таблица Alembic: её нельзя ни создавать, ни удалять в миграциях.
VERSION_TABLE = "alembic_version"


def include_name(name: str | None, type_: str, parent_names: dict) -> bool:
    """Пускает в автогенерацию только схемы оркестратора."""
    if type_ == "schema":
        return name in ALLOWED_SCHEMAS
    return True


def include_object(
    object_: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Не трогает объекты чужих схем (в первую очередь `simulators`)."""
    if type_ == "table":
        if name == VERSION_TABLE:
            return False
        return getattr(object_, "schema", None) in ALLOWED_SCHEMAS
    return True


def _configure(**kwargs: object) -> None:
    context.configure(
        target_metadata=target_metadata,
        include_schemas=True,
        include_name=include_name,
        include_object=include_object,
        version_table_schema=ORCHESTRATOR_SCHEMA,
        compare_type=True,
        **kwargs,
    )


def run_migrations_offline() -> None:
    """Режим `--sql`: миграции печатаются, а не выполняются."""
    _configure(
        url=get_settings().database_url,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    _configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = create_async_engine(
        get_settings().database_url,
        poolclass=pool.NullPool,
        connect_args={"server_settings": {"search_path": SEARCH_PATH}},
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
