"""Проверки живости и готовности API (соглашения ORCH-25).

`/health` отвечает, что процесс жив; `/ready` проверяет, что сервис готов
работать: база доступна и миграции применены.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.api.errors import ApiError
from orchestrator.api.schemas import HealthResponse
from orchestrator.database import get_session

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse, summary="Процесс жив")
async def health() -> HealthResponse:
    """Liveness: отвечает всегда, пока процесс обслуживает запросы."""
    return HealthResponse(status="ok")


@router.get("/ready", response_model=HealthResponse, summary="Сервис готов работать")
async def ready(session: AsyncSession = Depends(get_session)) -> HealthResponse:
    """Readiness: база доступна и миграции применены."""
    try:
        await session.execute(text("SELECT 1"))
        version = await session.scalar(text("SELECT version_num FROM alembic_version LIMIT 1"))
    except SQLAlchemyError as error:
        raise ApiError(
            503,
            "DATABASE_UNAVAILABLE",
            f"База недоступна: {type(error).__name__}",
        ) from error

    if not version:
        raise ApiError(
            503,
            "MIGRATIONS_NOT_APPLIED",
            "Миграции не применены: в alembic_version нет записи",
        )
    return HealthResponse(status="ready", migration=str(version))


__all__ = ["router"]
