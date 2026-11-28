"""Сборка FastAPI-приложения оркестратора."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from orchestrator.api.errors import ApiError, api_error_handler, validation_error_handler
from orchestrator.api.health import router as health_router
from orchestrator.api.orders import router as orders_router
from orchestrator.database import dispose_engine


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """При остановке закрываем пул соединений."""
    yield
    await dispose_engine()


def create_app() -> FastAPI:
    """Приложение API: единый формат ошибок и роутеры заказов и проверок."""
    app = FastAPI(
        title="Оркестратор заказов поездки",
        version="0.1.0",
        description=(
            "Принимает заказы, отдаёт единый статус и журнал. Обработку ведёт "
            "фоновый воркер; контракт описан в contracts/api.md."
        ),
        lifespan=lifespan,
    )
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.include_router(health_router)
    app.include_router(orders_router)
    return app


app = create_app()

__all__ = ["app", "create_app", "lifespan"]
