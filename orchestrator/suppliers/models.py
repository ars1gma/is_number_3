"""Модели ответа поставщика и результата вызова (contracts/supplier.md).

Клиент поставщика не принимает решений о шагах саги: он возвращает
CallResult — категорию по retry-policy.md и разобранный ответ.
Что делать со статусом шага, решает executor.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from orchestrator.domain.statuses import Supplier
from orchestrator.retry.outcome import CallCategory


class SupplierOperation(StrEnum):
    """Операция контракта поставщика."""

    RESERVE = "reserve"
    CONFIRM = "confirm"
    CANCEL = "cancel"
    GET_STATUS = "getStatus"


class SupplierState(StrEnum):
    """Состояние брони у поставщика (supplier.md, раздел 4)."""

    RESERVED = "RESERVED"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    #: Записи по ключу нет (ответ 404 на getStatus).
    NOT_FOUND = "NOT_FOUND"


@dataclass(frozen=True)
class SupplierResponse:
    """Разобранное тело ответа поставщика."""

    idempotency_key: str
    status: SupplierState
    reservation_id: str | None = None
    reason: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class CallResult:
    """Итог одного HTTP-вызова поставщика.

    Подходит для call_with_retries(): у него есть поле category.
    """

    supplier: Supplier
    operation: SupplierOperation
    category: CallCategory
    #: Разобранный ответ, если поставщик прислал корректное тело.
    response: SupplierResponse | None = None
    #: HTTP-код; None, если ответа не было (таймаут, нет соединения).
    http_status: int | None = None
    #: Код ошибки: из тела поставщика (CONFLICT, INVALID_REQUEST, …) или наш
    #: (TIMEOUT, CONNECT_ERROR, BAD_RESPONSE, KEY_MISMATCH, …).
    error_code: str | None = None
    #: Короткое пояснение для журнала событий; без персональных данных.
    detail: str | None = None
