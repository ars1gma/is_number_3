"""Сборка клиентов всех четырёх поставщиков из настроек."""

import httpx

from orchestrator.config import Settings
from orchestrator.domain.statuses import Supplier
from orchestrator.suppliers.http import HttpSupplierClient


def build_supplier_clients(
    settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
) -> dict[Supplier, HttpSupplierClient]:
    """По одному клиенту на поставщика: адреса из окружения, таймауты из retry-policy.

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
        )
        for supplier, url in settings.supplier_urls().items()
    }
