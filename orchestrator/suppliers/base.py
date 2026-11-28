"""Общий интерфейс поставщика.

Executor работает с любым объектом, у которого есть эти четыре метода:
настоящим HTTP-клиентом или заглушкой в тестах. Поэтому оркестратор
не знает, с каким именно поставщиком говорит.
"""

from typing import Any, Protocol

from orchestrator.domain.statuses import Supplier
from orchestrator.suppliers.models import CallResult


class SupplierClient(Protocol):
    """Операции контракта поставщика. Методы не бросают исключений на сбоях
    сети и HTTP-ошибках: сбой выражается категорией в CallResult."""

    @property
    def supplier(self) -> Supplier: ...

    async def reserve(
        self, idempotency_key: str, order_id: str, payload: dict[str, Any]
    ) -> CallResult: ...

    async def confirm(self, idempotency_key: str) -> CallResult: ...

    async def cancel(self, idempotency_key: str) -> CallResult: ...

    async def get_status(self, idempotency_key: str) -> CallResult: ...
