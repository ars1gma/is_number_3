"""Миграции имитаторов: свои таблицы в схеме `simulators`, `public` не трогают.

Оркестратор и имитаторы — соседи по одной базе, но у каждого своя история
миграций. Тесты проверяют обе стороны изоляции; обратная сторона (миграции
оркестратора не трогают `simulators`) — в `tests/storage/test_migrations.py`.
"""

from __future__ import annotations

import asyncpg
import pytest

from orchestrator.config import Settings
from tests.conftest import asyncpg_dsn, drop_database, recreate_database, run_simulator_alembic

pytestmark = pytest.mark.storage

SIMULATOR_TABLES = {
    ("simulators", "reservations"),
    ("simulators", "behavior"),
    ("simulators", "duplicate_reservations"),
    ("simulators", "alembic_version"),
}


async def test_simulator_migrations_do_not_touch_public(settings: Settings) -> None:
    """`upgrade head` имитаторов создаёт таблицы в `simulators` и не трогает `public`."""
    database = settings.postgres_db_migrations
    await recreate_database(settings, database)
    connection = await asyncpg.connect(asyncpg_dsn(settings.sqlalchemy_url(database)))
    try:
        await connection.execute("CREATE TABLE public.orchestrator_marker (id int primary key)")
        await connection.execute("INSERT INTO public.orchestrator_marker (id) VALUES (1)")

        upgrade = run_simulator_alembic("upgrade", "head", database=database)
        assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr

        tables = await connection.fetch(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_schema IN ('public', 'simulators')"
        )
        found = {(row["table_schema"], row["table_name"]) for row in tables}
        assert found >= SIMULATOR_TABLES
        # В public появилась только наша таблица-маркер: имитаторы туда не пишут.
        assert {name for schema, name in found if schema == "public"} == {"orchestrator_marker"}
        assert await connection.fetchval("SELECT count(*) FROM public.orchestrator_marker") == 1

        downgrade = run_simulator_alembic("downgrade", "base", database=database)
        assert downgrade.returncode == 0, downgrade.stdout + downgrade.stderr
        assert await connection.fetchval("SELECT count(*) FROM public.orchestrator_marker") == 1
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'"
            )
            == 1
        )
    finally:
        await connection.close()
        await drop_database(settings, database)
