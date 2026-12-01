"""HTTP-клиент контракта поставщика на httpx (contracts/supplier.md §3).

Один класс на всех четырёх поставщиков: отличаются только адрес и имя.
Клиент не повторяет запросы сам и не меняет статусы шагов: он делает
ровно один HTTP-вызов и возвращает CallResult. Повторы — call_with_retries,
решения — executor.
"""

import logging
import time
from typing import Any, Self
from urllib.parse import quote

import httpx

from orchestrator.domain.statuses import Supplier
from orchestrator.retry.outcome import CallCategory
from orchestrator.suppliers.breaker import CircuitBreaker
from orchestrator.suppliers.classify import classify_response, classify_transport_error
from orchestrator.suppliers.models import CallResult, SupplierOperation

Op = SupplierOperation

#: Код результата, когда предохранитель не пропустил вызов: запрос не отправлялся.
CIRCUIT_OPEN = "CIRCUIT_OPEN"

logger = logging.getLogger("orchestrator.suppliers")


class HttpSupplierClient:
    """Клиент одного поставщика. Реализует протокол SupplierClient."""

    def __init__(
        self,
        supplier: Supplier,
        base_url: str,
        *,
        connect_timeout: float,
        read_timeout: float,
        transport: httpx.AsyncBaseTransport | None = None,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        """
        Args:
            supplier: какой это поставщик; проверяется по ключам идемпотентности.
            base_url: адрес поставщика, например http://localhost:8102.
            connect_timeout: таймаут установки соединения, секунды.
            read_timeout: таймаут ожидания ответа на одну попытку, секунды.
            transport: подмена транспорта в тестах (httpx.MockTransport).
            breaker: предохранитель этого поставщика; None — без предохранителя.
        """
        self._supplier = supplier
        self._breaker = breaker
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout, pool=connect_timeout),
            transport=transport,
        )

    @property
    def supplier(self) -> Supplier:
        return self._supplier

    async def reserve(
        self, idempotency_key: str, order_id: str, payload: dict[str, Any]
    ) -> CallResult:
        """POST /v1/reservations — зарезервировать."""
        body = {"idempotencyKey": idempotency_key, "orderId": order_id, "payload": payload}
        return await self._call(Op.RESERVE, idempotency_key, "POST", "/v1/reservations", body)

    async def confirm(self, idempotency_key: str) -> CallResult:
        """POST /v1/reservations/{key}/confirm — подтвердить резерв."""
        path = f"/v1/reservations/{quote(idempotency_key, safe='')}/confirm"
        return await self._call(Op.CONFIRM, idempotency_key, "POST", path)

    async def cancel(self, idempotency_key: str) -> CallResult:
        """POST /v1/reservations/{key}/cancel — отменить (идемпотентно)."""
        path = f"/v1/reservations/{quote(idempotency_key, safe='')}/cancel"
        return await self._call(Op.CANCEL, idempotency_key, "POST", path)

    async def get_status(self, idempotency_key: str) -> CallResult:
        """GET /v1/reservations/{key} — узнать фактическое состояние."""
        path = f"/v1/reservations/{quote(idempotency_key, safe='')}"
        return await self._call(Op.GET_STATUS, idempotency_key, "GET", path)

    async def aclose(self) -> None:
        """Закрыть соединения."""
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def _call(
        self,
        operation: SupplierOperation,
        idempotency_key: str,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> CallResult:
        self._check_key(idempotency_key)
        # Отмену пропускаем всегда и не учитываем: это последний шанс не оставить
        # клиенту чужую бронь, а её исход не говорит о том, работает ли бронирование.
        guarded = self._breaker is not None and operation is not Op.CANCEL
        if guarded and not self._breaker.allow():
            result = CallResult(
                supplier=self._supplier,
                operation=operation,
                category=CallCategory.TEMPORARY_ERROR,
                error_code=CIRCUIT_OPEN,
                detail="предохранитель разомкнут: запрос не отправлялся",
            )
            self._log(result, idempotency_key, 0.0)
            return result

        started = time.monotonic()
        try:
            response = await self._client.request(method, path, json=body)
        except httpx.TransportError as error:
            result = classify_transport_error(self._supplier, operation, error)
        else:
            result = classify_response(
                self._supplier, operation, idempotency_key, response.status_code, response.content
            )
        if guarded:
            self._breaker.record(result.category)
        self._log(result, idempotency_key, time.monotonic() - started)
        return result

    def _check_key(self, idempotency_key: str) -> None:
        # Ключ формирует оркестратор: {orderId}_{SUPPLIER}. Клиент его не
        # придумывает, а только проверяет, что ключ предназначен этому поставщику.
        if not idempotency_key.endswith(f"_{self._supplier}"):
            raise ValueError(f"Ключ {idempotency_key!r} не относится к поставщику {self._supplier}")

    def _log(self, result: CallResult, idempotency_key: str, seconds: float) -> None:
        # Безопасное логирование: только служебные поля. Тело запроса
        # (имена пассажиров и т. п.) и тело ответа в лог не пишем.
        fields = {
            "order_id": _order_id_from_key(idempotency_key),
            "supplier": str(result.supplier),
            "operation": str(result.operation),
            "result": result.error_code or str(result.category),
            "idempotency_key": idempotency_key,
            "http_status": result.http_status,
            "category": str(result.category),
            "error_code": result.error_code,
            "duration_ms": round(seconds * 1000),
        }
        level = logging.INFO if result.error_code is None else logging.WARNING
        logger.log(
            level,
            "supplier call %(supplier)s %(operation)s -> %(category)s "
            "(http=%(http_status)s, error=%(error_code)s, %(duration_ms)s ms)",
            fields,
            extra=fields,
        )


def _order_id_from_key(idempotency_key: str) -> str:
    """Идентификатор заказа из ключа идемпотентности ``{orderId}_{SUPPLIER}``.

    Нужен, чтобы строки логов клиента собирались по ``order_id`` так же, как
    строки executor'а. Ключ формирует оркестратор, формат проверяет
    :meth:`HttpSupplierClient._check_key`.
    """
    return idempotency_key.rsplit("_", 1)[0]
