"""Клиент контракта поставщика (contracts/supplier.md, ORCH-13).

Наружу отдаём только то, чем пользуется executor: протокол клиента, результат
вызова с категорией (для `call_with_retries`) и фабрику клиентов из настроек.
"""

from orchestrator.suppliers.base import SupplierClient
from orchestrator.suppliers.factory import build_supplier_clients
from orchestrator.suppliers.http import HttpSupplierClient
from orchestrator.suppliers.models import (
    CallResult,
    SupplierOperation,
    SupplierResponse,
    SupplierState,
)

__all__ = [
    "CallResult",
    "HttpSupplierClient",
    "SupplierClient",
    "SupplierOperation",
    "SupplierResponse",
    "SupplierState",
    "build_supplier_clients",
]
