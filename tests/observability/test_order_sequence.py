"""Тесты: по `order_id` восстанавливается последовательность обработки.

Прогоняется настоящий `RecoveryWorker` с `SagaExecutor` и заглушками
поставщиков на тестовой БД; проверяются JSON-строки логов, а не записи
`LogRecord`: так проверяется и формат, и порядок событий.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.domain.statuses import Supplier
from orchestrator.executor import SagaExecutor
from orchestrator.repositories import OrderRepository
from orchestrator.suppliers.models import SupplierOperation
from orchestrator.worker import RecoveryWorker
from tests.executor.fakes import (
    ALL_SUPPLIERS,
    FakeClock,
    FakeSimulator,
    by_supplier,
    fast_retry,
    refused,
)

pytestmark = pytest.mark.storage

OP = SupplierOperation
START = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


async def make_order(factory: async_sessionmaker[AsyncSession], *, key: str = "obs-1") -> uuid.UUID:
    """Заказ с четырьмя шагами в PENDING."""
    async with factory() as session, session.begin():
        order, _ = await OrderRepository(session).create_order(
            idempotency_key=key, request_hash="hash", payload={"city": "Kazan"}
        )
        return order.id


def build_worker(
    factory: async_sessionmaker[AsyncSession], simulators: list[FakeSimulator]
) -> RecoveryWorker:
    """Воркер с фейковыми поставщиками и мгновенными задержками."""
    clock = FakeClock(START)
    saga = SagaExecutor(
        session_factory=factory,
        clients=by_supplier(*simulators),
        retry=fast_retry(),
        now=clock,
        sleep=clock.sleep,
        rand=lambda: 0.5,
    )
    return RecoveryWorker(
        session_factory=factory,
        saga=saga,
        worker_id="worker-obs",
        poll_interval=0.01,
        batch_size=10,
        concurrency=1,
        lease_seconds=30,
        sleep=clock.sleep,
    )


async def test_successful_order_sequence_is_recoverable(
    session_factory: async_sessionmaker[AsyncSession], json_logs
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_order(session_factory)

    await build_worker(session_factory, simulators).run_once()

    lines = json_logs.with_order(order_id)
    assert lines, "в логах нет ни одной записи с order_id"
    assert all(line["order_id"] == str(order_id) for line in lines)

    messages = [str(line["message"]) for line in lines]
    operations = [line["operation"] for line in lines]

    assert messages[0] == "lease acquired"
    assert "reserve" in operations
    assert "confirm" in operations
    assert "order finished" in messages
    # Последним заказ закрывается итогом обработки; аренда отпускается раньше.
    assert messages[-1] == "order finished"
    finished = lines[-1]
    assert finished["result"] == "CONFIRMED"

    # Порядок строк в логе — порядок обработки: время не убывает.
    timestamps = [str(line["ts"]) for line in lines]
    assert timestamps == sorted(timestamps)


async def test_compensation_sequence_is_recoverable(
    session_factory: async_sessionmaker[AsyncSession], json_logs
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    hotel = next(item for item in simulators if item.supplier is Supplier.HOTEL)
    hotel.always_fail(OP.RESERVE, refused(Supplier.HOTEL, OP.RESERVE, "NO_AVAILABILITY"))
    order_id = await make_order(session_factory, key="obs-2")

    await build_worker(session_factory, simulators).run_once()

    lines = json_logs.with_order(order_id)
    messages = [str(line["message"]) for line in lines]
    operations = [line["operation"] for line in lines]

    assert "compensation started" in messages
    assert "compensation finished" in messages
    assert messages.index("compensation started") < messages.index("compensation finished")
    assert "cancel" in operations

    started = next(line for line in lines if line["message"] == "compensation started")
    assert started["result"] == "HOTEL_REJECTED"
    finished = next(line for line in lines if line["message"] == "compensation finished")
    assert finished["result"] == "CANCELLED"

    timestamps = [str(line["ts"]) for line in lines]
    assert timestamps == sorted(timestamps)
