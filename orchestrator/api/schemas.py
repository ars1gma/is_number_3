"""Схемы API оркестратора (contracts/api.md).

Поля в camelCase — так же, как в контракте поставщика и как ждёт мобильное
приложение. Запросы принимают и snake_case (`populate_by_name`).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from orchestrator.models.event import Event
from orchestrator.models.order import Order
from orchestrator.models.step import Step


class _CamelModel(BaseModel):
    """Базовая модель: camelCase в JSON, snake_case в Python."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class OrderCreateRequest(BaseModel):
    """Тело заказа: свободная форма, содержимое фиксирует контракт API.

    `extra="allow"` — заказ приходит целиком (города, даты, путешественники,
    параметры отеля), а раскладку по поставщикам делает executor.
    """

    model_config = ConfigDict(extra="allow")

    def payload_dict(self) -> dict[str, Any]:
        """Тело заказа как словарь — в этом виде оно хранится в `orders.payload`."""
        return self.model_dump()


class StepResponse(_CamelModel):
    """Состояние одного шага (поставщика)."""

    supplier: str
    status: str
    reservation_id: str | None = None
    attempts: int
    pending_operation: str | None = None
    last_error: str | None = None
    reject_reason: str | None = None
    updated_at: datetime

    @classmethod
    def from_step(cls, step: Step) -> StepResponse:
        return cls(
            supplier=step.supplier,
            status=step.status,
            reservation_id=step.reservation_id,
            attempts=step.attempts,
            pending_operation=step.pending_operation,
            last_error=step.last_error,
            reject_reason=step.reject_reason,
            updated_at=step.updated_at,
        )


class OrderResponse(_CamelModel):
    """Заказ с единым статусом и статусами всех четырёх шагов."""

    id: uuid.UUID
    status: str
    failure_reason: str | None = None
    payload: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    steps: list[StepResponse]

    @classmethod
    def from_order(cls, order: Order) -> OrderResponse:
        return cls(
            id=order.id,
            status=order.status,
            failure_reason=order.failure_reason,
            payload=order.payload,
            created_at=order.created_at,
            updated_at=order.updated_at,
            steps=[StepResponse.from_step(step) for step in order.steps],
        )


class OrderListResponse(_CamelModel):
    """Страница списка заказов (для истории в приложении)."""

    items: list[OrderResponse]
    total: int
    limit: int
    offset: int


class EventResponse(_CamelModel):
    """Событие журнала заказа."""

    id: int
    type: str
    step_id: uuid.UUID | None = None
    data: dict[str, Any]
    created_at: datetime

    @classmethod
    def from_event(cls, event: Event) -> EventResponse:
        return cls(
            id=event.id,
            type=event.type,
            step_id=event.step_id,
            data=event.data,
            created_at=event.created_at,
        )


class EventListResponse(_CamelModel):
    """Журнал заказа в порядке появления."""

    items: list[EventResponse]


class ErrorBody(_CamelModel):
    """Код и текст ошибки."""

    code: str
    message: str


class ErrorResponse(_CamelModel):
    """Единый формат ошибок API."""

    error: ErrorBody


class HealthResponse(_CamelModel):
    """Ответ проверки живости и готовности."""

    status: str
    #: Версия применённой миграции (только для `/ready`).
    migration: str | None = None


__all__ = [
    "ErrorBody",
    "ErrorResponse",
    "EventListResponse",
    "EventResponse",
    "HealthResponse",
    "OrderCreateRequest",
    "OrderListResponse",
    "OrderResponse",
    "StepResponse",
]
