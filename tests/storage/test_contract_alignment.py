"""Сверка значений и колонок хранилища с контрактами.

Контракт — источник правды: если код и `contracts/` разойдутся, тест упадёт
сразу, а не в рантайме у executor'а.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.models.values import (
    ORDER_STATUSES,
    PENDING_OPERATIONS,
    STEP_STATUSES,
    SUPPLIERS,
)

pytestmark = pytest.mark.storage

ROOT = Path(__file__).resolve().parents[2]
STATUSES_MD = (ROOT / "contracts" / "statuses.md").read_text(encoding="utf-8")
DATA_MODEL_MD = (ROOT / "contracts" / "data-model.md").read_text(encoding="utf-8")

#: Колонки, без которых не работают статусы, идемпотентность и восстановление.
CRITICAL_COLUMNS = (
    "idempotency_key",
    "request_hash",
    "failure_reason",
    "lease_owner",
    "lease_until",
    "supplier",
    "pending_operation",
    "reservation_id",
    "attempts",
    "unknown_since",
    "next_attempt_at",
    "last_error",
    "reject_reason",
    "step_id",
)


@pytest.mark.parametrize("status", ORDER_STATUSES + STEP_STATUSES)
def test_statuses_are_in_contract(status: str) -> None:
    assert status in STATUSES_MD


@pytest.mark.parametrize("supplier", SUPPLIERS)
def test_suppliers_are_in_contract(supplier: str) -> None:
    assert supplier in DATA_MODEL_MD
    assert supplier in STATUSES_MD


@pytest.mark.parametrize("column", CRITICAL_COLUMNS)
def test_critical_columns_are_documented(column: str) -> None:
    assert column in DATA_MODEL_MD, f"колонка {column} не описана в contracts/data-model.md"


def test_data_model_documents_simulators_schema() -> None:
    """Схема имитаторов описана отдельно и не смешана со схемой оркестратора."""
    assert "simulators" in DATA_MODEL_MD


def test_values_match_domain_enums() -> None:
    """Сверка со статусами домена (ORCH-3), когда они появятся в ветке."""
    domain = pytest.importorskip("orchestrator.domain.statuses")

    assert tuple(status.value for status in domain.OrderStatus) == ORDER_STATUSES
    assert tuple(status.value for status in domain.StepStatus) == STEP_STATUSES
    assert tuple(supplier.value for supplier in domain.Supplier) == SUPPLIERS
    assert tuple(operation.value for operation in domain.PendingOperation) == (PENDING_OPERATIONS)
