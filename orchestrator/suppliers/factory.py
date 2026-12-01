"""Сборка клиентов всех четырёх поставщиков из настроек."""

import httpx

from orchestrator.config import Settings
from orchestrator.domain.statuses import Supplier
from orchestrator.suppliers.breaker import CircuitBreaker
from orchestrator.suppliers.http import HttpSupplierClient


def build_supplier_clients(
    settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
) -> dict[Supplier, HttpSupplierClient]:
    """По одному клиенту на поставщика: адреса из окружения, таймауты из retry-policy.

    У каждого клиента свой предохранитель (если он включён): падение одного
    поставщика не блокирует остальных. Создавайте клиентов один раз на процесс —
    предохранитель помнит историю вызовов, пока жив клиент.

    Клиенты держат соединения открытыми — закройте их через aclose(),
    когда оркестратор останавливается.
    """
    retry = settings.retry_settings()
    return {
        supplier: HttpSupplierClient(
            supplier,
            url,
            connect_timeout=retry.connect_timeout,
            read_timeout=retry.read_timeout,
            transport=transport,
            breaker=_breaker(settings),
        )
        for supplier, url in settings.supplier_urls().items()
    }


def _breaker(settings: Settings) -> CircuitBreaker | None:
    if not settings.circuit_breaker_enabled:
        return None
    return CircuitBreaker(
        failure_threshold=settings.circuit_failure_threshold,
        reset_timeout=settings.circuit_reset_timeout_ms / 1000,
    )
