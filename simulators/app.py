"""Общий каркас HTTP-приложения поставщика.

Порядок обработки запроса:

1. проверить тело (payload конкретного поставщика);
2. применить «дооперационный» режим сбоя (`DELAY`, `CRASH`, `ERROR`,
   `TIMEOUT_AFTER_SUCCESS`) — он не зависит от состояния брони;
3. выполнить операцию над бронью (`reserve`/`confirm`/`cancel`/`getStatus`);
4. если был `TIMEOUT_AFTER_SUCCESS` — додержать соединение дольше таймаута
   оркестратора и не отправить ответ.

Админ-API (`/admin/*`) включён по умолчанию; выключается
`SIMULATOR_ADMIN_ENABLED=0`.
"""

import os
from asyncio import sleep
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from logging import getLogger
from os import getenv
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import get_settings
from orchestrator.database import create_engine, create_session_factory
from orchestrator.domain.statuses import Supplier

from . import behavior, storage
from .schemas import ReservationResponse, ReserveRequest


def create_app(supplier: Supplier, payload_model: type[BaseModel]) -> FastAPI:
    """Собирает приложение имитатора одного поставщика."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(get_settings().database_url, search_path="simulators")
        app.state.session_factory = create_session_factory(engine)
        try:
            yield
        finally:
            await engine.dispose()

    async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
        async with request.app.state.session_factory() as session:
            yield session

    async def apply_pre_operation_mode(
        session: AsyncSession, operation: behavior.SupplierOperation
    ) -> behavior.Mode:
        """Потребляет режим до операции.

        `DELAY` отрабатывается здесь и дальше всё идёт как обычно; `CRASH`
        завершает процесс; `ERROR` и `TIMEOUT_AFTER_SUCCESS` возвращаются
        вызывающему, чтобы он не выполнял операцию или додержал соединение.
        """
        mode, delay_ms = await behavior.consume_pre_operation_mode(session, supplier, operation)
        if mode == "CRASH":
            getLogger("uvicorn.error").warning("Simulated %s crash before %s", supplier, operation)
            os._exit(1)
        if mode == "DELAY":
            await sleep(delay_ms / 1000)
            return "OK"
        return mode

    def hold_seconds() -> float:
        """Сколько держать соединение, чтобы оркестратор исчерпал свой таймаут."""
        return get_settings().supplier_read_timeout_ms / 1000 + 1

    app = FastAPI(title=f"{supplier.value} simulator", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Liveness: процесс жив, база не проверяется."""
        return {"status": "ok"}

    @app.get("/ready", response_model=None)
    async def ready(
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, str] | JSONResponse:
        """Readiness: база доступна и миграции имитаторов применены."""
        try:
            await session.execute(text("SELECT 1"))
            version = await session.scalar(
                text("SELECT version_num FROM simulators.alembic_version LIMIT 1")
            )
        except SQLAlchemyError as error:
            return _error_response(
                503,
                "DATABASE_UNAVAILABLE",
                f"База недоступна: {type(error).__name__}",
            )
        if not version:
            return _error_response(
                503,
                "MIGRATIONS_NOT_APPLIED",
                "Миграции имитаторов не применены: в simulators.alembic_version нет записи",
            )
        return {"status": "ready", "migration": str(version)}

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, error: RequestValidationError) -> JSONResponse:
        """Ошибки валидации: у админ-API свой код, у контракта поставщика — свой."""
        if _request.url.path.startswith("/admin"):
            return _error_response(422, "INVALID_BEHAVIOR_RULE", _first_error_message(error))
        return _error_response(400, "INVALID_REQUEST", "Invalid reservation request")

    @app.post("/v1/reservations", response_model=ReservationResponse)
    async def reserve(
        body: ReserveRequest, session: Annotated[AsyncSession, Depends(get_session)]
    ) -> ReservationResponse | JSONResponse:
        try:
            payload_model.model_validate(body.payload)
        except ValidationError:
            return _error_response(400, "INVALID_REQUEST", "Invalid supplier payload")

        mode = await apply_pre_operation_mode(session, "reserve")
        if mode == "ERROR":
            return _error_response(500, "INTERNAL_ERROR", "Simulated supplier error")
        try:
            reservation = await storage.reserve(session, supplier, body)
        except storage.IdempotencyKeyReusedError:
            return _error_response(
                422, "IDEMPOTENCY_KEY_REUSED", "Key already used with other data"
            )
        if mode == "TIMEOUT_AFTER_SUCCESS":
            # Бронь зафиксирована. Клиент должен успеть исчерпать свой таймаут чтения.
            await sleep(hold_seconds())
        return reservation

    @app.get("/v1/reservations/{key}", response_model=ReservationResponse)
    async def get_status(
        key: str, session: Annotated[AsyncSession, Depends(get_session)]
    ) -> ReservationResponse | JSONResponse:
        mode = await apply_pre_operation_mode(session, "getStatus")
        if mode == "ERROR":
            return _error_response(500, "INTERNAL_ERROR", "Simulated supplier error")
        reservation = await storage.find_reservation(session, supplier, key)
        if reservation is None:
            return _error_response(404, "NOT_FOUND", "No reservation for key")
        if mode == "TIMEOUT_AFTER_SUCCESS":
            # Ответ есть, но он не дойдёт: оркестратор исчерпает таймаут чтения.
            await sleep(hold_seconds())
        return reservation

    @app.post("/v1/reservations/{key}/confirm", response_model=ReservationResponse)
    async def confirm(
        key: str, session: Annotated[AsyncSession, Depends(get_session)]
    ) -> ReservationResponse | JSONResponse:
        mode = await apply_pre_operation_mode(session, "confirm")
        if mode == "ERROR":
            return _error_response(500, "INTERNAL_ERROR", "Simulated supplier error")
        reservation = await storage.confirm_reservation(session, supplier, key)
        if reservation is None:
            return _error_response(404, "NOT_FOUND", "No reservation for key")
        if reservation.status != "CONFIRMED":
            return _error_response(409, "CONFLICT", "Reservation cannot be confirmed")
        if mode == "TIMEOUT_AFTER_SUCCESS":
            await sleep(hold_seconds())
        return reservation

    @app.post("/v1/reservations/{key}/cancel", response_model=ReservationResponse)
    async def cancel(
        key: str, session: Annotated[AsyncSession, Depends(get_session)]
    ) -> ReservationResponse | JSONResponse:
        mode = await apply_pre_operation_mode(session, "cancel")
        if mode == "ERROR":
            return _error_response(500, "INTERNAL_ERROR", "Simulated supplier error")
        reservation = await storage.cancel_reservation(session, supplier, key)
        if mode == "TIMEOUT_AFTER_SUCCESS":
            await sleep(hold_seconds())
        return reservation

    if getenv("SIMULATOR_ADMIN_ENABLED", "1") != "0":

        @app.put("/admin/behavior")
        async def set_behavior(
            rule: behavior.BehaviorRule, session: Annotated[AsyncSession, Depends(get_session)]
        ) -> behavior.BehaviorRule:
            await behavior.set_rule(session, supplier, rule)
            return rule

        @app.get("/admin/behavior")
        async def get_behavior(
            session: Annotated[AsyncSession, Depends(get_session)],
        ) -> list[behavior.BehaviorRule]:
            return await behavior.list_rules(session, supplier)

        @app.delete("/admin/behavior", status_code=204)
        async def clear_behavior(session: Annotated[AsyncSession, Depends(get_session)]) -> None:
            async with session.begin():
                await behavior.clear_rules(session, supplier)

        @app.get("/admin/reservations")
        async def reservations(
            session: Annotated[AsyncSession, Depends(get_session)],
        ) -> list[ReservationResponse]:
            return await storage.list_reservations(session, supplier)

        @app.post("/admin/reset", status_code=204)
        async def reset(session: Annotated[AsyncSession, Depends(get_session)]) -> None:
            await storage.reset_supplier(session, supplier)

    return app


def _first_error_message(error: RequestValidationError) -> str:
    """Человекочитаемое сообщение первой ошибки валидации."""
    errors = error.errors()
    if not errors:
        return "Некорректное правило поведения"
    message = str(errors[0].get("msg", "Некорректное правило поведения"))
    return message.removeprefix("Value error, ")


def _error_response(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})
