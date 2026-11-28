"""Заглушки имитаторов и вспомогательные функции для тестов executor'а."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.domain.statuses import Supplier
from orchestrator.models.event import Event
from orchestrator.models.order import Order
from orchestrator.models.step import Step
from orchestrator.retry.outcome import CallCategory
from orchestrator.retry.policy import RetryPolicy, RetrySettings
from orchestrator.suppliers.classify import classify_response
from orchestrator.suppliers.models import CallResult, SupplierOperation, SupplierState

OP = SupplierOperation

#: Исход вызова, который можно запрограммировать в заглушке.
Outcome = CallResult | Callable[[str], CallResult]


def ok(
    supplier: Supplier,
    operation: SupplierOperation,
    key: str,
    status: SupplierState,
    reservation_id: str | None = None,
    reason: str | None = None,
) -> CallResult:
    """Ответ 200 с телом контракта — прогоняем через настоящий разбор."""
    body = json.dumps(
        {
            "idempotencyKey": key,
            "status": status.value,
            "reservationId": reservation_id,
            "reason": reason,
            "updatedAt": datetime.now(UTC).isoformat(),
        }
    ).encode()
    return classify_response(supplier, operation, key, 200, body)


def not_found(supplier: Supplier, operation: SupplierOperation, key: str) -> CallResult:
    return classify_response(supplier, operation, key, 404, b"{}")


def ambiguous(
    supplier: Supplier, operation: SupplierOperation, code: str = "TIMEOUT"
) -> CallResult:
    return CallResult(supplier, operation, CallCategory.AMBIGUOUS, error_code=code)


def refused(
    supplier: Supplier, operation: SupplierOperation, reason: str = "NO_AVAILABILITY"
) -> CallResult:
    return CallResult(
        supplier, operation, CallCategory.DEFINITIVE_REFUSAL, error_code=reason, detail=reason
    )


def permanent(
    supplier: Supplier, operation: SupplierOperation, code: str = "BAD_REQUEST"
) -> CallResult:
    return CallResult(supplier, operation, CallCategory.PERMANENT_ERROR, error_code=code)


class FakeSimulator:
    """Имитатор поставщика в памяти: ведёт состояние брони и умеет ломаться.

    Поведение по умолчанию повторяет контракт: «надгробия», идемпотентность,
    повторный `reserve` не создаёт вторую бронь. Через `script()` можно задать
    исходы отдельных вызовов, а через `leftovers` — бесконечный режим сбоя.
    """

    def __init__(self, supplier: Supplier) -> None:
        self.supplier = supplier
        self.states: dict[str, SupplierState] = {}
        self.reservations: dict[str, str] = {}
        self.calls: list[tuple[SupplierOperation, str]] = []
        self.scripted: dict[SupplierOperation, list[Outcome]] = {}
        self.failure: dict[SupplierOperation, Outcome] = {}
        self.probe: Callable[[str], Awaitable[str]] | None = None
        self.status_at_call: list[tuple[SupplierOperation, str, str]] = []

    def script(self, operation: SupplierOperation, *outcomes: Outcome) -> FakeSimulator:
        self.scripted.setdefault(operation, []).extend(outcomes)
        return self

    def always_fail(self, operation: SupplierOperation, outcome: Outcome) -> FakeSimulator:
        self.failure[operation] = outcome
        return self

    def reservation_id(self, key: str) -> str | None:
        return self.reservations.get(key)

    # --- операции контракта ---

    async def reserve(self, key: str, order_id: str, payload: dict[str, Any]) -> CallResult:
        return await self._handle(OP.RESERVE, key, self._reserve)

    async def confirm(self, key: str) -> CallResult:
        return await self._handle(OP.CONFIRM, key, self._confirm)

    async def cancel(self, key: str) -> CallResult:
        return await self._handle(OP.CANCEL, key, self._cancel)

    async def get_status(self, key: str) -> CallResult:
        return await self._handle(OP.GET_STATUS, key, self._get_status)

    # --- поведение по умолчанию ---

    def _reserve(self, key: str) -> CallResult:
        if key not in self.states:
            self.states[key] = SupplierState.RESERVED
            self.reservations[key] = f"res_{uuid.uuid4().hex[:6]}"
        return ok(
            self.supplier,
            OP.RESERVE,
            key,
            self.states[key],
            self.reservations.get(key),
        )

    def _confirm(self, key: str) -> CallResult:
        state = self.states.get(key)
        if state is SupplierState.RESERVED:
            self.states[key] = SupplierState.CONFIRMED
            return ok(self.supplier, OP.CONFIRM, key, SupplierState.CONFIRMED)
        if state is SupplierState.CONFIRMED:
            return ok(self.supplier, OP.CONFIRM, key, SupplierState.CONFIRMED)
        return refused(self.supplier, OP.CONFIRM, "CONFLICT")

    def _cancel(self, key: str) -> CallResult:
        state = self.states.get(key)
        if state in (None, SupplierState.CANCELLED, SupplierState.REJECTED):
            self.states[key] = SupplierState.CANCELLED
            return ok(self.supplier, OP.CANCEL, key, SupplierState.CANCELLED)
        self.states[key] = SupplierState.CANCELLED
        return ok(self.supplier, OP.CANCEL, key, SupplierState.CANCELLED)

    def _get_status(self, key: str) -> CallResult:
        state = self.states.get(key)
        if state is None:
            return not_found(self.supplier, OP.GET_STATUS, key)
        return ok(self.supplier, OP.GET_STATUS, key, state, self.reservations.get(key))

    # --- внутреннее ---

    async def _handle(
        self,
        operation: SupplierOperation,
        key: str,
        default: Callable[[str], CallResult],
    ) -> CallResult:
        self.calls.append((operation, key))
        if self.probe is not None:
            self.status_at_call.append((operation, key, await self.probe(key)))
        queue = self.scripted.get(operation)
        if queue:
            outcome = queue.pop(0)
            return outcome(key) if callable(outcome) else outcome
        failure = self.failure.get(operation)
        if failure is not None:
            return failure(key) if callable(failure) else failure
        return default(key)


@dataclass
class FakeClock:
    """Время и `sleep` под контролем теста: дедлайны проверяются мгновенно."""

    now: datetime

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def fast_retry(
    *,
    call_attempts: int = 2,
    cancel_attempts: int = 2,
    unknown_deadline: timedelta = timedelta(seconds=5),
) -> RetrySettings:
    """Политика с нулевыми паузами, чтобы тесты шли быстро."""
    return RetrySettings(
        connect_timeout=0.1,
        read_timeout=0.1,
        call=RetryPolicy(max_attempts=call_attempts, base_delay=0.0, max_delay=0.0, jitter=0.0),
        unknown_poll=RetryPolicy(max_attempts=None, base_delay=1.0, max_delay=1.0, jitter=0.0),
        unknown_deadline=unknown_deadline,
        cancel=RetryPolicy(max_attempts=cancel_attempts, base_delay=0.0, max_delay=0.0, jitter=0.0),
    )


# --- чтение состояния из БД ---


async def read_order(factory: async_sessionmaker[AsyncSession], order_id: uuid.UUID) -> Any:
    async with factory() as session:
        return (
            await session.execute(
                select(Order.status, Order.failure_reason, Order.lease_owner).where(
                    Order.id == order_id
                )
            )
        ).one()


async def read_steps(
    factory: async_sessionmaker[AsyncSession], order_id: uuid.UUID
) -> dict[str, Any]:
    async with factory() as session:
        rows = (
            await session.execute(
                select(
                    Step.supplier,
                    Step.status,
                    Step.attempts,
                    Step.pending_operation,
                    Step.reservation_id,
                    Step.idempotency_key,
                    Step.id,
                ).where(Step.order_id == order_id)
            )
        ).all()
    return {row.supplier: row for row in rows}


async def read_events(factory: async_sessionmaker[AsyncSession], order_id: uuid.UUID) -> list[str]:
    async with factory() as session:
        rows = (
            await session.execute(
                select(Event.type).where(Event.order_id == order_id).order_by(Event.id)
            )
        ).scalars()
    return list(rows)


def by_supplier(*simulators: FakeSimulator) -> dict[Supplier, FakeSimulator]:
    return {simulator.supplier: simulator for simulator in simulators}


ALL_SUPPLIERS = (Supplier.AIRLINE, Supplier.HOTEL, Supplier.INSURANCE, Supplier.TRANSFER)
