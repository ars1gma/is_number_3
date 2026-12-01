"""Тесты фонового воркера: захват, обработка, аренда и восстановление."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.config import Settings
from orchestrator.domain.statuses import OrderStatus, Supplier
from orchestrator.executor import SagaExecutor, SagaResult
from orchestrator.models.order import Order
from orchestrator.models.step import Step
from orchestrator.repositories import OrderRepository, StepRepository
from orchestrator.suppliers.models import SupplierState
from orchestrator.worker import RecoveryWorker
from tests.executor.fakes import (
    ALL_SUPPLIERS,
    FakeClock,
    FakeSimulator,
    by_supplier,
    fast_retry,
    read_order,
    read_steps,
)

pytestmark = pytest.mark.storage

WORKER = "worker-1"
OTHER_WORKER = "worker-2"
START = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


async def make_order(
    factory: async_sessionmaker[AsyncSession],
    *,
    key: str = "order-1",
    payload: dict | None = None,
) -> uuid.UUID:
    """Заказ с четырьмя шагами в PENDING (никем не захвачен)."""
    async with factory() as session, session.begin():
        order, _ = await OrderRepository(session).create_order(
            idempotency_key=key, request_hash="hash", payload=payload or {"city": "Kazan"}
        )
        return order.id


def build_worker(
    factory: async_sessionmaker[AsyncSession],
    simulators: list[FakeSimulator],
    *,
    worker_id: str = WORKER,
    batch_size: int = 10,
    concurrency: int = 1,
    lease_seconds: int = 30,
    clock: FakeClock | None = None,
) -> RecoveryWorker:
    clock = clock or FakeClock(START)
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
        worker_id=worker_id,
        poll_interval=0.01,
        batch_size=batch_size,
        concurrency=concurrency,
        lease_seconds=lease_seconds,
        sleep=clock.sleep,
    )


async def test_worker_processes_pending_order(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_order(session_factory)
    worker = build_worker(session_factory, simulators)

    cycle = await worker.run_once()

    assert cycle.claimed == (order_id,)
    assert cycle.finished == 1
    assert (await read_order(session_factory, order_id)).status == "CONFIRMED"


async def test_terminal_orders_are_not_claimed(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_order(session_factory)
    async with session_factory() as session, session.begin():
        await session.execute(update(Order).where(Order.id == order_id).values(status="CANCELLED"))
    worker = build_worker(session_factory, simulators)

    cycle = await worker.run_once()

    assert cycle.claimed == ()
    assert all(not item.calls for item in simulators)


async def test_worker_does_not_steal_active_lease(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Пока заказ в аренде у другого воркера, второй его не берёт."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_order(session_factory)
    async with session_factory() as session, session.begin():
        claimed = await OrderRepository(session).claim_orders(worker_id=OTHER_WORKER)
        assert claimed == [order_id]

    first = build_worker(session_factory, simulators, worker_id=WORKER)
    assert (await first.run_once()).claimed == ()

    # Аренду отпустили — заказ снова доступен.
    async with session_factory() as session, session.begin():
        assert await OrderRepository(session).release_lease(order_id, worker_id=OTHER_WORKER)
    cycle = await first.run_once()
    assert cycle.claimed == (order_id,)
    assert (await read_order(session_factory, order_id)).status == "CONFIRMED"


async def test_lease_is_released_after_processing(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_order(session_factory)
    worker = build_worker(session_factory, simulators)

    await worker.run_once()

    order = await read_order(session_factory, order_id)
    assert order.status == "CONFIRMED"
    assert order.lease_owner is None, "после обработки аренда отпускается"


async def test_restart_continues_unfinished_order(
    session_factory: async_sessionmaker[AsyncSession],
):
    """После падения: аренда истекла, шаг в RESERVING — новый воркер доводит заказ."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    hotel = next(item for item in simulators if item.supplier is Supplier.HOTEL)
    order_id = await make_order(session_factory)
    steps = await read_steps(session_factory, order_id)
    key = f"{order_id}_HOTEL"

    async with session_factory() as session, session.begin():
        assert await OrderRepository(session).claim_orders(worker_id="dead-worker")
        assert await StepRepository(session).set_status(
            steps["HOTEL"].id,
            status="RESERVING",
            expected_status="PLANNED",
            worker_id="dead-worker",
            event_type="STEP_RESERVE_STARTED",
            attempts_delta=1,
        )
    # Бронь создана, ответ не дошёл; аренда «мертвого» воркера истекла.
    hotel.states[key] = SupplierState.RESERVED
    hotel.reservations[key] = "res_crash"
    async with session_factory() as session, session.begin():
        await session.execute(
            update(Order)
            .where(Order.id == order_id)
            .values(lease_until=func.clock_timestamp() - timedelta(seconds=1))
        )

    worker = build_worker(session_factory, simulators)
    cycle = await worker.run_once()

    assert cycle.finished == 1
    order = await read_order(session_factory, order_id)
    assert order.status == "CONFIRMED"
    final = await read_steps(session_factory, order_id)
    assert final["HOTEL"].reservation_id == "res_crash"


async def test_batch_size_is_honoured(session_factory: async_sessionmaker[AsyncSession]):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    for index in range(3):
        await make_order(session_factory, key=f"order-{index}")
    worker = build_worker(session_factory, simulators, batch_size=2)

    first = await worker.run_once()
    second = await worker.run_once()

    assert len(first.claimed) == 2
    assert len(second.claimed) == 1
    assert first.finished == 2
    assert second.finished == 1


async def test_run_forever_works_and_stops_by_limit(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_order(session_factory)
    worker = build_worker(session_factory, simulators)

    await worker.run_forever(max_cycles=2)

    assert (await read_order(session_factory, order_id)).status == "CONFIRMED"


async def test_requested_stop_prevents_new_work(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_order(session_factory)
    worker = build_worker(session_factory, simulators)
    worker.request_stop()

    await worker.run_forever(max_cycles=5)

    assert (await read_order(session_factory, order_id)).status == "PENDING"
    assert all(not item.calls for item in simulators)


async def test_invalid_state_moves_order_to_manual_intervention(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Кривые данные в БД не должны вешать воркер: заказ уходит человеку.

    Заказ в PENDING, но шаг уже в статусе компенсации — такого быть не может.
    """
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_order(session_factory)
    steps = await read_steps(session_factory, order_id)
    async with session_factory() as session, session.begin():
        assert await StepRepository(session).set_status(
            steps["HOTEL"].id,
            status="CANCELLING",
            expected_status="PLANNED",
            event_type="STEP_CANCEL_STARTED",
        )
    worker = build_worker(session_factory, simulators)

    cycle = await worker.run_once()

    assert cycle.finished == 0
    assert (await read_order(session_factory, order_id)).status == "MANUAL_INTERVENTION"


async def test_lease_owner_is_the_worker_during_calls(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Во время вызовов поставщика заказ помечен арендой именно этого воркера."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    airline = next(item for item in simulators if item.supplier is Supplier.AIRLINE)

    async def probe(key: str) -> str:
        async with session_factory() as session:
            owner = await session.scalar(
                select(Order.lease_owner)
                .join(Step, Step.order_id == Order.id)
                .where(Step.idempotency_key == key)
            )
        return owner or ""

    airline.probe = probe
    await make_order(session_factory)

    await build_worker(session_factory, simulators).run_once()

    assert airline.status_at_call, "заглушка не получила вызовов"
    assert {owner for _, _, owner in airline.status_at_call} == {WORKER}


async def test_cycle_is_empty_when_there_is_nothing_to_do(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    worker = build_worker(session_factory, simulators)

    cycle = await worker.run_once()

    assert cycle.claimed == ()
    assert cycle.finished == 0
    assert cycle.results == ()
    assert cycle.lease_lost == 0


async def test_order_status_is_checked_in_cycle_results(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_order(session_factory)
    worker = build_worker(session_factory, simulators)

    cycle = await worker.run_once()

    assert cycle.results[0].order_id == order_id
    assert cycle.results[0].status is OrderStatus.CONFIRMED


def test_from_settings_wires_loop_parameters(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Параметры цикла берутся из настроек, а не из кода."""
    settings = Settings(
        worker_id="worker-x",
        worker_poll_interval_ms=250,
        worker_batch_size=3,
        worker_concurrency=2,
        worker_lease_seconds=45,
    )

    worker = RecoveryWorker.from_settings(
        session_factory=session_factory, settings=settings, clients={}
    )

    assert worker.worker_id == "worker-x"
    assert worker.poll_interval == 0.25
    assert worker.batch_size == 3
    assert worker.concurrency == 2
    assert worker.lease_seconds == 45


def test_worker_name_falls_back_to_host_and_pid():
    settings = Settings(worker_id="")

    assert "-" in settings.worker_name
    assert settings.worker_name == settings.worker_name  # стабильно в пределах процесса
    assert settings.worker_name == Settings(worker_id="").worker_name


def test_worker_name_is_unique_per_process_start():
    # Перезапуск в том же контейнере даёт тот же hostname и pid 1;
    # метка запуска отличает новый процесс от старого.
    import subprocess
    import sys

    code = "from orchestrator.config import Settings; print(Settings(worker_id='').worker_name)"
    names = {
        subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True
        ).stdout.strip()
        for _ in range(2)
    }

    assert len(names) == 2


@pytest.mark.parametrize(("field", "value"), [("batch_size", 0), ("concurrency", 0)])
def test_invalid_loop_parameters_are_rejected(
    session_factory: async_sessionmaker[AsyncSession], field: str, value: int
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    with pytest.raises(ValueError, match="не меньше 1"):
        build_worker(session_factory, simulators, **{field: value})


def test_worker_logs_each_outcome(caplog: pytest.LogCaptureFixture):
    """Все исходы цикла попадают в лог с полями (без персональных данных)."""
    worker = RecoveryWorker(
        session_factory=None,  # type: ignore[arg-type] - логирование БД не использует
        saga=None,  # type: ignore[arg-type]
        worker_id="worker-x",
        poll_interval=1.0,
        batch_size=1,
    )

    with caplog.at_level(logging.INFO, logger="orchestrator.worker"):
        worker._log_result(SagaResult(order_id=uuid.uuid4(), lease_lost=True, iterations=1))
        worker._log_result(
            SagaResult(
                order_id=uuid.uuid4(),
                status=OrderStatus.CONFIRMED,
                finished=True,
                iterations=3,
            )
        )
        worker._log_result(SagaResult(order_id=uuid.uuid4(), iteration_limit=True, iterations=100))

    messages = [record.message for record in caplog.records]
    assert "lease lost, order skipped" in messages
    assert "order finished" in messages
    assert "order not finished yet" in messages
    assert caplog.records[0].service == "worker"  # type: ignore[attr-defined]
    assert caplog.records[0].worker_id == "worker-x"  # type: ignore[attr-defined]
