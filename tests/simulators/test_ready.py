"""Тесты готовности имитаторов: `/health` — живость, `/ready` — база и миграции.

Формат проверок совпадает с оркестратором (`orchestrator/api/health.py`), но
миграции имитаторов живут в своей таблице версий — `simulators.alembic_version`
(см. `docs/observability.md`).
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import SQLAlchemyError

pytestmark = pytest.mark.storage


class BrokenSession:
    """Сессия, у которой база «недоступна»."""

    async def execute(self, *args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("нет связи")

    async def scalar(self, *args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("нет связи")


class EmptyMigrationsSession:
    """Сессия рабочей базы, но без применённых миграций имитаторов."""

    async def execute(self, *args: object, **kwargs: object) -> None:
        return None

    async def scalar(self, *args: object, **kwargs: object) -> None:
        return None


class StubSessionFactory:
    """Фабрика сессий: отдаёт заранее заданную сессию вместо настоящей."""

    def __init__(self, session: object) -> None:
        self._session = session

    def __call__(self) -> StubSessionFactory:
        return self

    async def __aenter__(self) -> object:
        return self._session

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


def override_session(sim_app: FastAPI, session: object) -> None:
    """Подменяет фабрику сессий приложения на заглушку."""
    sim_app.state.session_factory = StubSessionFactory(session)


async def test_health_does_not_need_database(sim_app: FastAPI, client: httpx.AsyncClient):
    override_session(sim_app, BrokenSession())

    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_reports_applied_migrations(client: httpx.AsyncClient):
    response = await client.get("/ready")

    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    assert body["status"] == "ready"
    assert body["migration"]


async def test_ready_reports_unavailable_database(sim_app: FastAPI, client: httpx.AsyncClient):
    override_session(sim_app, BrokenSession())

    response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "DATABASE_UNAVAILABLE"


async def test_ready_reports_missing_migrations(sim_app: FastAPI, client: httpx.AsyncClient):
    override_session(sim_app, EmptyMigrationsSession())

    response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "MIGRATIONS_NOT_APPLIED"
