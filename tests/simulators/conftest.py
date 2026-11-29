"""Фикстуры тестов каркаса имитаторов: тестовая БД, схема simulators и ASGI-клиент."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from orchestrator.config import Settings
from orchestrator.database import create_engine, create_session_factory
from orchestrator.domain.statuses import Supplier
from simulators.app import create_app
from simulators.schemas import AirlinePayload
from tests.conftest import run_simulator_alembic


@pytest.fixture(scope="session", autouse=True)
async def simulator_schema(migrated_database: None, settings: Settings) -> None:
    """Накладывает миграции имитаторов на тестовую базу.

    Зависит от `migrated_database`: та пересоздаёт базу и накатывает миграции
    оркестратора, после чего здесь появляется схема `simulators`.
    """
    result = run_simulator_alembic("upgrade", "head", database=settings.postgres_db_test)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
async def sim_engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    """Движок с `search_path=simulators`: как у настоящего имитатора."""
    engine = create_engine(settings.test_database_url, search_path="simulators")
    yield engine
    await engine.dispose()


@pytest.fixture(autouse=True)
async def clean_simulators(sim_engine: AsyncEngine) -> AsyncIterator[None]:
    """После каждого теста имитатор пустой: тесты не зависят друг от друга."""
    yield
    async with sim_engine.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE simulators.reservations, simulators.duplicate_reservations, "
                "simulators.behavior"
            )
        )


@pytest.fixture(autouse=True)
def short_timeout_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """`TIMEOUT_AFTER_SUCCESS` держит соединение read_timeout+1 с — в тестах коротко."""
    monkeypatch.setattr(
        "simulators.app.get_settings", lambda: Settings(supplier_read_timeout_ms=100)
    )


@pytest.fixture
def sim_app(sim_engine: AsyncEngine) -> FastAPI:
    """Приложение имитатора авиакомпании с тестовой БД."""
    app = create_app(Supplier.AIRLINE, AirlinePayload)
    app.state.session_factory = create_session_factory(sim_engine)
    return app


@pytest.fixture
async def client(sim_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP-клиент поверх ASGI (без сети и без запуска сервера)."""
    transport = httpx.ASGITransport(app=sim_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://sim") as client:
        yield client
