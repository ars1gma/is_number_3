"""Перевод ответа поставщика в категорию (retry-policy.md §2, supplier.md §6).

Чистые функции без сети: на вход HTTP-код и тело (или исключение
транспорта), на выход CallResult. Их легко проверить тестами на все коды.
"""

import json
from datetime import datetime
from typing import Any

import httpx

from orchestrator.domain.statuses import Supplier
from orchestrator.retry.outcome import CallCategory
from orchestrator.suppliers.models import (
    CallResult,
    SupplierOperation,
    SupplierResponse,
    SupplierState,
)

Op = SupplierOperation

# Статусы, которые поставщик может прислать в теле ответа 200.
# NOT_FOUND в теле не бывает: это ответ 404 на getStatus.
_BODY_STATES = frozenset(SupplierState) - {SupplierState.NOT_FOUND}


def classify_response(
    supplier: Supplier,
    operation: SupplierOperation,
    idempotency_key: str,
    status_code: int,
    body: bytes,
) -> CallResult:
    """Категория для полученного HTTP-ответа."""

    def result(category: CallCategory, **fields: Any) -> CallResult:
        return CallResult(
            supplier=supplier,
            operation=operation,
            category=category,
            http_status=status_code,
            **fields,
        )

    if 200 <= status_code < 300:
        return _classify_success_body(result, operation, idempotency_key, body)

    error_code = _error_code(body) or f"HTTP_{status_code}"

    # Ошибка нашего запроса: повтор с тем же телом даст то же самое.
    if status_code in (400, 422):
        return result(CallCategory.PERMANENT_ERROR, error_code=error_code)

    if status_code == 404:
        if operation is Op.GET_STATUS:
            # «По ключу ничего нет» — это правдивый ответ, а не ошибка.
            response = SupplierResponse(idempotency_key, SupplierState.NOT_FOUND)
            return result(CallCategory.SUCCESS, response=response)
        if operation is Op.CONFIRM:
            return result(CallCategory.DEFINITIVE_REFUSAL, error_code=error_code)
        return result(
            CallCategory.PERMANENT_ERROR,
            error_code=error_code,
            detail=f"404 на {operation} противоречит контракту",
        )

    if status_code == 409:
        if operation is Op.CONFIRM:
            return result(CallCategory.DEFINITIVE_REFUSAL, error_code=error_code)
        return result(
            CallCategory.PERMANENT_ERROR,
            error_code=error_code,
            detail=f"409 на {operation} противоречит контракту",
        )

    # 5xx, 429 и любые неожиданные коды: операция могла выполниться.
    return result(CallCategory.AMBIGUOUS, error_code=error_code)


def classify_transport_error(
    supplier: Supplier, operation: SupplierOperation, error: httpx.TransportError
) -> CallResult:
    """Категория для сбоя транспорта, когда ответа нет."""

    def result(category: CallCategory, error_code: str) -> CallResult:
        return CallResult(
            supplier=supplier,
            operation=operation,
            category=category,
            error_code=error_code,
            detail=type(error).__name__,
        )

    # Соединение не установлено: запрос гарантированно не дошёл.
    if isinstance(error, httpx.ConnectTimeout | httpx.PoolTimeout):
        return result(CallCategory.TEMPORARY_ERROR, "CONNECT_TIMEOUT")
    if isinstance(error, httpx.ConnectError):
        return result(CallCategory.TEMPORARY_ERROR, "CONNECT_ERROR")

    # Запрос мог дойти и выполниться, а ответ потерялся.
    if isinstance(error, httpx.TimeoutException):
        return result(CallCategory.AMBIGUOUS, "TIMEOUT")
    return result(CallCategory.AMBIGUOUS, "CONNECTION_LOST")


def _classify_success_body(result, operation, idempotency_key, body) -> CallResult:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        # Ответ оборвался или пришёл мусор: что с операцией — неизвестно.
        return result(CallCategory.AMBIGUOUS, error_code="BAD_RESPONSE", detail="тело не JSON")

    if not isinstance(data, dict):
        return result(CallCategory.PERMANENT_ERROR, error_code="BAD_RESPONSE")

    status = data.get("status")
    if status not in _BODY_STATES:
        return result(
            CallCategory.PERMANENT_ERROR,
            error_code="UNEXPECTED_STATUS",
            detail=f"статус {status!r} не из контракта",
        )

    if data.get("idempotencyKey") != idempotency_key:
        return result(
            CallCategory.PERMANENT_ERROR,
            error_code="KEY_MISMATCH",
            detail="в ответе чужой ключ идемпотентности",
        )

    response = SupplierResponse(
        idempotency_key=idempotency_key,
        status=SupplierState(status),
        reservation_id=_optional_str(data.get("reservationId")),
        reason=_optional_str(data.get("reason")),
        updated_at=_parse_datetime(data.get("updatedAt")),
    )

    # Для getStatus любой статус — правдивый ответ на вопрос «что у вас?».
    if operation is not Op.GET_STATUS and response.status is SupplierState.REJECTED:
        return result(CallCategory.DEFINITIVE_REFUSAL, response=response)
    return result(CallCategory.SUCCESS, response=response)


def _error_code(body: bytes) -> str | None:
    """Код из тела ошибки {"error": {"code": ...}}, если он есть."""
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        code = data["error"].get("code")
        return code if isinstance(code, str) else None
    return None


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
