"""Фикстуры тестов хранилища.

Тесты идут на настоящем PostgreSQL: миграции, CHECK-ограничения, триггер
append-only, `FOR UPDATE SKIP LOCKED` и схемы на SQLite не проверяются.
Параметры подключения берутся из окружения (`POSTGRES_*`, см. `.env.example`).
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from orchestrator.config import Settings, get_settings
from orchestrator.database import create_engine, create_session_factory

ROOT = Path(__file__).resolve().parent.parent

TABLES = ("public.events", "public.steps", "public.orders")


def asyncpg_dsn(sqlalchemy_url: str) -> str:
    """DSN для asyncpg: убирает диалект SQLAlchemy из URL."""
    return sqlalchemy_url.replace("+asyncpg", "")


async def recreate_database(settings: Settings, database: str) -> None:
    """Пересоздаёт базу: тесты должны начинать с пустой схемы."""
    connection = await asyncpg.connect(asyncpg_dsn(settings.admin_database_url))
    try:
        await connection.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        await connection.execute(f'CREATE DATABASE "{database}"')
    finally:
        await connection.close()


async def drop_database(settings: Settings, database: str) -> None:
    """Удаляет временную базу."""
    connection = await asyncpg.connect(asyncpg_dsn(settings.admin_database_url))
    try:
        await connection.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
    finally:
        await connection.close()


def run_alembic(*args: str, database: str) -> subprocess.CompletedProcess[str]:
    """Запускает Alembic как отдельный процесс — так же, как это делает CI."""
    env = {**os.environ, "POSTGRES_DB": database}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def run_simulator_alembic(*args: str, database: str) -> subprocess.CompletedProcess[str]:
    """Запускает Alembic имитаторов (своё окружение `simulators/alembic.ini`)."""
    env = {**os.environ, "POSTGRES_DB": database}
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "simulators/alembic.ini", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="session")
def settings() -> Settings:
    """Настройки подключения из окружения."""
    return get_settings()


@pytest.fixture(scope="session")
async def engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    """Движок тестовой базы."""
    test_engine = create_engine(settings.test_database_url)
    yield test_engine
    await test_engine.dispose()


@pytest.fixture(scope="session", autouse=True)
async def migrated_database(settings: Settings) -> AsyncIterator[None]:
    """Пустая тестовая база со схемой, накатанной миграциями.

    Именно миграцией, а не `create_all`: иначе расхождение моделей и миграции
    (и падение `alembic check`) тесты бы не заметили.
    """
    await recreate_database(settings, settings.postgres_db_test)
    result = run_alembic("upgrade", "head", database=settings.postgres_db_test)
    if result.returncode != 0:  # pragma: no cover - диагностика
        raise RuntimeError(f"alembic upgrade head упал:\n{result.stdout}\n{result.stderr}")
    yield


@pytest.fixture
async def session_factory(
    engine: AsyncEngine,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Фабрика независимых сессий (нужна для проверки аренды и гонок).

    После теста данные вычищаются: такие тесты коммитят по-настоящему.
    """
    factory = create_session_factory(engine)
    yield factory
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))


@pytest.fixture
async def db_session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Сессия в транзакции, которая откатывается после теста.

    `join_transaction_mode="create_savepoint"` позволяет тесту звать `commit()`
    внутри репозиториев: это станет savepoint, а внешняя транзакция всё равно
    откатится, поэтому база остаётся чистой.
    """
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            await transaction.rollback()
