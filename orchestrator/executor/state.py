"""Снимок состояния заказа и правила «ответ поставщика → что писать в шаг»."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from orchestrator.domain.models import OrderState, StepState
from orchestrator.domain.statuses import (
    OrderStatus,
    PendingOperation,
    StepStatus,
    Supplier,
)
from orchestrator.models.order import Order
from orchestrator.repositories.common import UNSET
from orchestrator.retry.outcome import CallCategory
from orchestrator.suppliers.models import (
    CallResult,
    SupplierOperation,
    SupplierResponse,
    SupplierState,
)

OP = SupplierOperation


@dataclass(frozen=True)
class StepPlan:
    """Что записать в шаг после ответа поставщика.

    Поля со значением `UNSET` не трогаем; `None` означает «очистить».
    """

    status: StepStatus
    event_type: str | None = None
    event_data: dict[str, Any] = field(default_factory=dict)
    reservation_id: Any = UNSET
    pending_operation: Any = UNSET
    unknown_since: Any = UNSET
    last_error: Any = UNSET
    reject_reason: Any = UNSET


#: Событие «намерение записано, вызов начинается» по операции.
STARTED_EVENTS: dict[SupplierOperation, str | None] = {
    OP.RESERVE: "STEP_RESERVE_STARTED",
    OP.CONFIRM: "STEP_CONFIRM_STARTED",
    OP.CANCEL: "STEP_CANCEL_STARTED",
    OP.GET_STATUS: None,
}

#: Статус шага, пока вызов выполняется.
IN_FLIGHT: dict[SupplierOperation, StepStatus] = {
    OP.RESERVE: StepStatus.RESERVING,
    OP.CONFIRM: StepStatus.CONFIRMING,
    OP.CANCEL: StepStatus.CANCELLING,
}


@dataclass(frozen=True)
class StepView:
    """Шаг из БД в объёме, который нужен исполнителю."""

    id: uuid.UUID
    supplier: Supplier
    status: StepStatus
    idempotency_key: str
    payload: dict[str, Any]
    reservation_id: str | None
    pending_operation: PendingOperation | None
    attempts: int


def steps_view(order: Order) -> dict[Supplier, StepView]:
    """Шаги заказа по поставщикам."""
    return {
        Supplier(step.supplier): StepView(
            id=step.id,
            supplier=Supplier(step.supplier),
            status=StepStatus(step.status),
            idempotency_key=step.idempotency_key,
            payload=step.payload or {},
            reservation_id=step.reservation_id,
            pending_operation=(
                PendingOperation(step.pending_operation) if step.pending_operation else None
            ),
            attempts=step.attempts,
        )
        for step in order.steps
    }


def to_order_state(order: Order) -> OrderState:
    """Снимок для `decide()`. Бросает `InvalidStateError`, если данные кривые."""
    steps = tuple(
        StepState(
            supplier=Supplier(step.supplier),
            status=StepStatus(step.status),
            pending_operation=(
                PendingOperation(step.pending_operation) if step.pending_operation else None
            ),
            unknown_since=step.unknown_since,
        )
        for step in order.steps
    )
    return OrderState(OrderStatus(order.status), steps)


def plan_after_call(
    *,
    operation: SupplierOperation,
    result: CallResult,
    now: datetime,
) -> StepPlan | None:
    """Что записать в шаг после вызова. `None` — статус не меняем."""
    if result.category is CallCategory.SUCCESS and result.response is not None:
        return _plan_success(operation, result.response, now)

    error = result.error_code

    if result.category is CallCategory.DEFINITIVE_REFUSAL:
        if operation is OP.RESERVE:
            reason = (result.response.reason if result.response else None) or error
            return StepPlan(
                StepStatus.REJECTED,
                "STEP_REJECTED",
                {"reason": reason},
                reject_reason=reason,
            )
        # confirm: поставщик не подтвердил; cancel: брони у него уже нет
        reason = (result.response.reason if result.response else None) or error
        return StepPlan(
            StepStatus.CANCELLED, "STEP_CANCELLED", {"reason": reason}, reject_reason=reason
        )

    if result.category is CallCategory.PERMANENT_ERROR:
        if operation is OP.RESERVE:
            return StepPlan(
                StepStatus.REJECTED,
                "STEP_REJECTED",
                {"error": error},
                reject_reason=error,
            )
        if operation is OP.CONFIRM:
            return StepPlan(
                StepStatus.CANCELLED, "STEP_CANCELLED", {"error": error}, last_error=error
            )
        return StepPlan(
            StepStatus.CANCEL_FAILED, "STEP_CANCEL_FAILED", {"error": error}, last_error=error
        )

    # TEMPORARY_ERROR / AMBIGUOUS: исход вызова неизвестен.
    if operation is OP.CANCEL:
        # Для отмены состояния UNKNOWN нет: повторяем, а после попыток — CANCEL_FAILED.
        return StepPlan(
            StepStatus.CANCEL_FAILED, "STEP_CANCEL_FAILED", {"error": error}, last_error=error
        )

    pending = PendingOperation.RESERVE if operation is OP.RESERVE else PendingOperation.CONFIRM
    return _unknown_plan(pending, error or "UNKNOWN", now)


def plan_after_status(
    *, pending_operation: PendingOperation | None, response: SupplierResponse
) -> StepPlan | None:
    """Что записать в шаг в состоянии UNKNOWN по ответу `getStatus`.

    Переходы отсюда разрешены контрактом: `UNKNOWN` может стать `RESERVED`,
    `REJECTED`, `CANCELLED`, `CONFIRMED`. Для `NOT_FOUND` (записи у поставщика
    нет) возвращается `None`: статус не меняем, а операцию повторяем — так
    требует контракт («`UNKNOWN` → `RESERVING`/`CONFIRMING`: повтор с тем же
    ключом»). Статус выставит сама повторная операция.
    """
    plans: dict[PendingOperation, dict[SupplierState, StepStatus]] = {
        PendingOperation.RESERVE: {
            SupplierState.RESERVED: StepStatus.RESERVED,
            SupplierState.REJECTED: StepStatus.REJECTED,
            SupplierState.CANCELLED: StepStatus.CANCELLED,
            SupplierState.CONFIRMED: StepStatus.CONFIRMED,
        },
        PendingOperation.CONFIRM: {
            SupplierState.CONFIRMED: StepStatus.CONFIRMED,
            SupplierState.RESERVED: StepStatus.CONFIRMING,  # повторить confirm
            SupplierState.CANCELLED: StepStatus.CANCELLED,
            SupplierState.REJECTED: StepStatus.CANCELLED,  # подтвердить уже нельзя
        },
    }
    if pending_operation is None:
        # По контракту UNKNOWN всегда с операцией (проверяет StepState);
        # если операция неизвестна — состояние не трогаем.
        return None

    state = response.status
    target = plans[pending_operation].get(state)
    if target is None:
        # NOT_FOUND: у поставщика записи нет — повторяем операцию.
        return None

    data: dict[str, Any] = {"supplierStatus": state.value}
    extra: dict[str, Any] = {"reject_reason": "REJECTED"} if target is StepStatus.REJECTED else {}
    # Бронь могла быть создана до потери ответа: сохраняем её идентификатор.
    return StepPlan(
        target,
        "STEP_RESOLVED",
        data,
        reservation_id=response.reservation_id,
        **extra,
    )


def _plan_success(
    operation: SupplierOperation, response: SupplierResponse, now: datetime
) -> StepPlan | None:
    """Ответ 200 с телом: что делать по операции и состоянию у поставщика."""
    state = response.status
    reservation_id = response.reservation_id

    if operation is OP.RESERVE:
        if state is SupplierState.RESERVED:
            return StepPlan(
                StepStatus.RESERVED,
                "STEP_RESERVED",
                {"reservationId": reservation_id},
                reservation_id=reservation_id,
            )
        if state is SupplierState.CANCELLED:
            return StepPlan(
                StepStatus.CANCELLED,
                "STEP_CANCELLED",
                {"reason": "LATE_RESERVE_AFTER_CANCEL"},
            )
        if state is SupplierState.REJECTED:
            return StepPlan(
                StepStatus.REJECTED,
                "STEP_REJECTED",
                {"reason": response.reason},
                reject_reason=response.reason,
            )
        # CONFIRMED после reserve: считаем исход неясным и выясняем через getStatus.
        return _unknown_plan(PendingOperation.CONFIRM, "CONFIRMED_ON_RESERVE", now)

    if operation is OP.CONFIRM:
        if state is SupplierState.CONFIRMED:
            return StepPlan(StepStatus.CONFIRMED, "STEP_CONFIRMED")
        if state is SupplierState.CANCELLED:
            return StepPlan(StepStatus.CANCELLED, "STEP_CANCELLED", {"reason": "CANCELLED"})
        if state is SupplierState.REJECTED:
            return StepPlan(
                StepStatus.CANCELLED,
                "STEP_CANCELLED",
                {"reason": response.reason or "REJECTED"},
                reject_reason=response.reason,
            )
        # RESERVED: confirm не применился — исход неясен.
        return _unknown_plan(PendingOperation.CONFIRM, "RESERVED_ON_CONFIRM", now)

    if operation is OP.CANCEL:
        if state is SupplierState.CANCELLED:
            return StepPlan(StepStatus.CANCELLED, "STEP_CANCELLED")
        if state is SupplierState.REJECTED:
            return StepPlan(StepStatus.CANCELLED, "STEP_CANCELLED", {"reason": "REJECTED"})
        # Поставщик считает, что бронь ещё жива: пробуем отменить ещё раз.
        return None

    return None  # pragma: no cover - getStatus идёт через plan_after_status


def _unknown_plan(pending: PendingOperation, reason: str, now: datetime) -> StepPlan:
    return StepPlan(
        StepStatus.UNKNOWN,
        "STEP_UNKNOWN",
        {"operation": pending.value, "reason": reason},
        pending_operation=pending.value,
        unknown_since=now,
    )


#: Какую операцию повторить, если у поставщика записи по ключу нет.
REPEAT_ON_NOT_FOUND: dict[PendingOperation, SupplierOperation] = {
    PendingOperation.RESERVE: OP.RESERVE,
    PendingOperation.CONFIRM: OP.CONFIRM,
}


def repeat_operation(pending_operation: PendingOperation | None) -> SupplierOperation | None:
    """Операция для повтора после `NOT_FOUND` (или `None`, если операция неизвестна)."""
    if pending_operation is None:
        return None
    return REPEAT_ON_NOT_FOUND[pending_operation]


__all__ = [
    "IN_FLIGHT",
    "REPEAT_ON_NOT_FOUND",
    "STARTED_EVENTS",
    "StepPlan",
    "StepView",
    "plan_after_call",
    "plan_after_status",
    "repeat_operation",
    "steps_view",
    "to_order_state",
]
