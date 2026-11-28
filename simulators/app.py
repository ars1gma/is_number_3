"""Общий каркас HTTP-приложения поставщика."""

from asyncio import sleep
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from logging import getLogger
from os import _exit, getenv
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import get_settings
from orchestrator.database import create_engine, create_session_factory
from orchestrator.domain.statuses import Supplier

from . import behavior, storage
from .schemas import ReservationResponse, ReserveRequest


def create_app(supplier: Supplier, payload_model: type[BaseModel]) -> FastAPI:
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
    ) -> bool:
        mode, delay_ms = await behavior.consume_pre_operation_mode(session, supplier, operation)
        if mode == "CRASH":
            getLogger("uvicorn.error").warning("Simulated %s crash before %s", supplier, operation)
            _exit(1)
        if mode == "DELAY":
            await sleep(delay_ms / 1000)
        return mode == "DELAY"

    app = FastAPI(title=f"{supplier.value} simulator", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _error: RequestValidationError) -> JSONResponse:
        return _error_response(400, "INVALID_REQUEST", "Invalid reservation request")

    @app.post("/v1/reservations", response_model=ReservationResponse)
    async def reserve(
        body: ReserveRequest, session: Annotated[AsyncSession, Depends(get_session)]
    ) -> ReservationResponse | JSONResponse:
        try:
            payload_model.model_validate(body.payload)
        except ValidationError:
            return _error_response(400, "INVALID_REQUEST", "Invalid supplier payload")

        delayed = await apply_pre_operation_mode(session, "reserve")
        try:
            reservation, mode = await storage.reserve(session, supplier, body, delayed=delayed)
        except storage.IdempotencyKeyReusedError:
            return _error_response(
                422, "IDEMPOTENCY_KEY_REUSED", "Key already used with other data"
            )

        if reservation is None:
            return _error_response(500, "INTERNAL_ERROR", "Simulated supplier error")
        if mode == "TIMEOUT_AFTER_SUCCESS":
            # Бронь зафиксирована. Клиент должен успеть исчерпать свой таймаут чтения.
            await sleep(get_settings().supplier_read_timeout_ms / 1000 + 1)
        return reservation

    @app.get("/v1/reservations/{key}", response_model=ReservationResponse)
    async def get_status(
        key: str, session: Annotated[AsyncSession, Depends(get_session)]
    ) -> ReservationResponse | JSONResponse:
        await apply_pre_operation_mode(session, "getStatus")
        reservation = await storage.find_reservation(session, supplier, key)
        if reservation is None:
            return _error_response(404, "NOT_FOUND", "No reservation for key")
        return reservation

    @app.post("/v1/reservations/{key}/confirm", response_model=ReservationResponse)
    async def confirm(
        key: str, session: Annotated[AsyncSession, Depends(get_session)]
    ) -> ReservationResponse | JSONResponse:
        delayed = await apply_pre_operation_mode(session, "confirm")
        reservation = await storage.confirm_reservation(session, supplier, key, delayed=delayed)
        if reservation is None:
            return _error_response(404, "NOT_FOUND", "No reservation for key")
        if reservation.status != "CONFIRMED":
            return _error_response(409, "CONFLICT", "Reservation cannot be confirmed")
        return reservation

    @app.post("/v1/reservations/{key}/cancel", response_model=ReservationResponse)
    async def cancel(
        key: str, session: Annotated[AsyncSession, Depends(get_session)]
    ) -> ReservationResponse:
        await apply_pre_operation_mode(session, "cancel")
        return await storage.cancel_reservation(session, supplier, key)

    if getenv("SIMULATOR_ADMIN_ENABLED") == "1":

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


def _error_response(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})
