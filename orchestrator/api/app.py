"""Сборка FastAPI-приложения оркестратора."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

from orchestrator.api.errors import ApiError, api_error_handler, validation_error_handler
from orchestrator.api.health import router as health_router
from orchestrator.api.orders import router as orders_router
from orchestrator.config import get_settings
from orchestrator.database import dispose_engine


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """При остановке закрываем пул соединений."""
    yield
    await dispose_engine()


def create_app(*, cors_origins: Sequence[str] | None = None) -> FastAPI:
    """Приложение API: единый формат ошибок и роутеры заказов и проверок.

    `cors_origins` — список источников для web-фронтенда; по умолчанию берётся
    из `CORS_ALLOW_ORIGINS`. Пусто — CORS не включается (мобильному приложению
    он не нужен).
    """
    app = FastAPI(
        title="Оркестратор заказов поездки",
        version="0.1.0",
        description=(
            "Принимает заказы, отдаёт единый статус и журнал. Обработку ведёт "
            "фоновый воркер; контракт описан в contracts/api.md."
        ),
        lifespan=lifespan,
    )
    origins = list(cors_origins) if cors_origins is not None else get_settings().cors_origins()
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            # Куки не используем, а с `allow_origins=["*"]` credentials запрещены.
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.include_router(health_router)
    app.include_router(orders_router)
    return app


app = create_app()

__all__ = ["app", "create_app", "lifespan"]
