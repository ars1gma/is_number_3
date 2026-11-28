"""Проверки миграций: схема, изоляция `simulators`, `alembic check`."""

from __future__ import annotations

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import asyncpg_dsn, drop_database, recreate_database, run_alembic

pytestmark = pytest.mark.storage


async def test_migration_creates_orchestrator_tables(engine: AsyncEngine) -> None:
    """Миграция создаёт orders, steps, events в схеме public."""
    async with engine.connect() as connection:
        rows = (
            await connection.execute(
                text(
                    "SELECT table_name, table_schema FROM information_schema.tables "
                    "WHERE table_schema = 'public'"
                )
            )
        ).all()
    found = {name for name, _ in rows}
    assert {"orders", "steps", "events", "alembic_version"} <= found


async def test_all_orchestrator_tables_are_in_public(engine: AsyncEngine) -> None:
    """Ни одна таблица оркестратора не оказалась в чужой схеме."""
    async with engine.connect() as connection:
        schemas = (
            (
                await connection.execute(
                    text(
                        "SELECT DISTINCT table_schema FROM information_schema.tables "
                        "WHERE table_name IN ('orders', 'steps', 'events')"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert schemas == ["public"]


async def test_alembic_check_is_clean(settings) -> None:
    """Модели и миграция совпадают: `alembic check` не находит расхождений."""
    result = run_alembic("check", database=settings.postgres_db_test)
    assert result.returncode == 0, result.stdout + result.stderr


async def test_migrations_ignore_simulators_schema(settings) -> None:
    """Таблицы имитаторов переживают upgrade и downgrade оркестратора."""
    database = settings.postgres_db_migrations
    await recreate_database(settings, database)

    connection = await asyncpg.connect(asyncpg_dsn(settings.sqlalchemy_url(database)))
    try:
        await connection.execute("CREATE SCHEMA simulators")
        await connection.execute("CREATE TABLE simulators.behavior (id int primary key)")
        await connection.execute("INSERT INTO simulators.behavior (id) VALUES (1)")

        upgrade = run_alembic("upgrade", "head", database=database)
        assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr
        # Повторный upgrade — no-op, а не «создать заново».
        assert run_alembic("upgrade", "head", database=database).returncode == 0

        tables = await connection.fetch(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_schema IN ('public', 'simulators')"
        )
        found = {(row["table_schema"], row["table_name"]) for row in tables}
        assert ("public", "orders") in found
        assert ("public", "alembic_version") in found
        assert ("simulators", "behavior") in found

        downgrade = run_alembic("downgrade", "base", database=database)
        assert downgrade.returncode == 0, downgrade.stdout + downgrade.stderr
        survived = await connection.fetchval("SELECT count(*) FROM simulators.behavior")
        assert survived == 1
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = 'orders'"
            )
            == 0
        )
    finally:
        await connection.close()
        await drop_database(settings, database)
