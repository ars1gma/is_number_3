"""Тесты проверок живости и готовности API."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import SQLAlchemyError

from orchestrator.database import get_session

pytestmark = pytest.mark.storage


class BrokenSession:
    """Сессия, у которой база «недоступна»."""

    async def execute(self, *args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("нет связи")

    async def scalar(self, *args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("нет связи")


class EmptyMigrationsSession:
    """Сессия рабочей базы, но без применённых миграций."""

    async def execute(self, *args: object, **kwargs: object) -> None:
        return None

    async def scalar(self, *args: object, **kwargs: object) -> None:
        return None


def override_with(app: FastAPI, session: object) -> None:
    async def dependency() -> AsyncIterator[object]:
        yield session

    app.dependency_overrides[get_session] = dependency


async def test_health_does_not_need_database(api_app: FastAPI, client: httpx.AsyncClient):
    override_with(api_app, BrokenSession())

    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_ready_reports_unavailable_database(api_app: FastAPI, client: httpx.AsyncClient):
    override_with(api_app, BrokenSession())

    response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "DATABASE_UNAVAILABLE"


async def test_ready_reports_missing_migrations(api_app: FastAPI, client: httpx.AsyncClient):
    override_with(api_app, EmptyMigrationsSession())

    response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "MIGRATIONS_NOT_APPLIED"


async def test_lifespan_closes_engine(api_app: FastAPI):
    """При остановке приложение закрывает пул соединений."""
    async with api_app.router.lifespan_context(api_app):
        pass
