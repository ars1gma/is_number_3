"""Интеграционные тесты executor'а: реальный PostgreSQL и заглушки имитаторов."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.domain.statuses import OrderStatus, Supplier
from orchestrator.executor import SagaExecutor
from orchestrator.models.order import Order
from orchestrator.models.step import Step
from orchestrator.repositories import OrderRepository, StepRepository
from orchestrator.suppliers.models import SupplierOperation, SupplierState
from tests.executor.fakes import (
    ALL_SUPPLIERS,
    FakeClock,
    FakeSimulator,
    ambiguous,
    by_supplier,
    fast_retry,
    read_events,
    read_order,
    read_steps,
    refused,
)

pytestmark = pytest.mark.storage

OP = SupplierOperation
WORKER = "worker-1"
OTHER_WORKER = "worker-2"
START = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


async def make_claimed_order(
    factory: async_sessionmaker[AsyncSession],
    *,
    key: str = "order-1",
    worker: str = WORKER,
    payload: dict | None = None,
) -> uuid.UUID:
    """Заказ с четырьмя шагами, захваченный воркером."""
    async with factory() as session, session.begin():
        order, _ = await OrderRepository(session).create_order(
            idempotency_key=key, request_hash="hash", payload=payload or {"city": "Kazan"}
        )
        order_id = order.id
    async with factory() as session, session.begin():
        claimed = await OrderRepository(session).claim_orders(worker_id=worker, limit=10)
        assert order_id in claimed
    return order_id


def build_saga(
    factory: async_sessionmaker[AsyncSession],
    simulators: list[FakeSimulator],
    clock: FakeClock,
    **retry_kwargs,
) -> SagaExecutor:
    return SagaExecutor(
        session_factory=factory,
        clients=by_supplier(*simulators),
        retry=fast_retry(**retry_kwargs),
        now=clock,
        sleep=clock.sleep,
        rand=lambda: 0.5,
    )


def simulator(simulators: list[FakeSimulator], supplier: Supplier) -> FakeSimulator:
    return next(item for item in simulators if item.supplier is supplier)


async def test_happy_path_confirms_order(session_factory: async_sessionmaker[AsyncSession]):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_claimed_order(session_factory)
    saga = build_saga(session_factory, simulators, FakeClock(START))

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.finished is True
    assert result.status is OrderStatus.CONFIRMED
    assert (await read_order(session_factory, order_id)).status == "CONFIRMED"

    steps = await read_steps(session_factory, order_id)
    assert {row.status for row in steps.values()} == {"CONFIRMED"}
    assert all(row.reservation_id for row in steps.values())

    events = await read_events(session_factory, order_id)
    assert events[0] == "ORDER_CREATED"
    assert events.count("STEP_RESERVE_STARTED") == 4
    assert events.count("STEP_RESERVED") == 4
    assert events.count("STEP_CONFIRM_STARTED") == 4
    assert events.count("STEP_CONFIRMED") == 4
    assert "ORDER_STATUS_CHANGED" in events


async def test_four_reserves_run_in_parallel(session_factory: async_sessionmaker[AsyncSession]):
    """Все четыре `reserve` идут параллельно, `confirm` — только после барьера (ORCH-14).

    Заглушка каждого поставщика держит `reserve`, пока в вызов не войдут все
    четыре. При параллельном запуске (`asyncio.gather`) все четыре входят
    сразу; при последовательном — каждый ждёт впустую и попадает в счётчик
    `serial_waits`. Параллельно с этим проверяется барьер: `confirm` не
    начинается, пока у всех четырёх поставщиков нет брони.
    """
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    entered: set[Supplier] = set()
    all_entered = asyncio.Event()
    serial_waits = 0
    confirm_violations: list[Supplier] = []

    for sim in simulators:

        async def probe(key: str, sim: FakeSimulator = sim) -> str:
            nonlocal serial_waits
            operation, _ = sim.calls[-1]
            if operation is OP.RESERVE:
                entered.add(sim.supplier)
                if len(entered) == len(ALL_SUPPLIERS):
                    all_entered.set()
                try:
                    await asyncio.wait_for(all_entered.wait(), timeout=0.5)
                except TimeoutError:  # pragma: no cover - диагностика последовательного запуска
                    serial_waits += 1
            elif operation is OP.CONFIRM:
                # Ключ шага — `{orderId}_{SUPPLIER}`; у каждого поставщика свой.
                order_id, _ = key.rsplit("_", 1)
                reserved = {
                    item.supplier
                    for item in simulators
                    if item.states.get(f"{order_id}_{item.supplier.value}")
                    in (SupplierState.RESERVED, SupplierState.CONFIRMED)
                }
                if reserved != set(ALL_SUPPLIERS):
                    confirm_violations.append(sim.supplier)
            return "PENDING"

        sim.probe = probe

    order_id = await make_claimed_order(session_factory)
    saga = build_saga(session_factory, simulators, FakeClock(START))

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert entered == set(ALL_SUPPLIERS)
    assert serial_waits == 0, "reserve выполнялись последовательно"
    assert confirm_violations == [], "confirm начался до резерва всех четырёх шагов"
    assert result.status is OrderStatus.CONFIRMED


async def test_rejection_compensates_other_suppliers(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    hotel = simulator(simulators, Supplier.HOTEL)
    hotel.script(OP.RESERVE, refused(Supplier.HOTEL, OP.RESERVE, "NO_AVAILABILITY"))
    order_id = await make_claimed_order(session_factory)
    saga = build_saga(session_factory, simulators, FakeClock(START))

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.finished is True
    assert result.status is OrderStatus.CANCELLED
    order = await read_order(session_factory, order_id)
    assert order.status == "CANCELLED"
    assert order.failure_reason == "HOTEL_REJECTED"

    steps = await read_steps(session_factory, order_id)
    assert steps["HOTEL"].status == "REJECTED"
    assert {steps[s.value].status for s in ALL_SUPPLIERS if s is not Supplier.HOTEL} == {
        "CANCELLED"
    }

    events = await read_events(session_factory, order_id)
    assert "STEP_REJECTED" in events
    assert events.count("STEP_CANCELLED") == 3


async def test_lost_response_is_resolved_through_get_status(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Бронь создана, ответ потерян: повтор и `getStatus` не создают дубль."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    airline = simulator(simulators, Supplier.AIRLINE)

    def lost_response(key: str):
        airline.states[key] = SupplierState.RESERVED
        airline.reservations[key] = "res_lost"
        return ambiguous(Supplier.AIRLINE, OP.RESERVE, "TIMEOUT")

    airline.script(OP.RESERVE, lost_response, lost_response)
    order_id = await make_claimed_order(session_factory)
    saga = build_saga(session_factory, simulators, FakeClock(START))

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.status is OrderStatus.CONFIRMED
    key = f"{order_id}_AIRLINE"
    assert (OP.GET_STATUS, key) in airline.calls
    assert airline.reservation_id(key) == "res_lost"
    assert [call for call in airline.calls if call[0] is OP.RESERVE] == [
        (OP.RESERVE, key),
        (OP.RESERVE, key),
    ]

    steps = await read_steps(session_factory, order_id)
    assert steps["AIRLINE"].status == "CONFIRMED"
    events = await read_events(session_factory, order_id)
    assert "STEP_UNKNOWN" in events
    assert "STEP_RESOLVED" in events


async def test_unknown_past_deadline_leads_to_compensation(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    airline = simulator(simulators, Supplier.AIRLINE)
    airline.always_fail(OP.RESERVE, ambiguous(Supplier.AIRLINE, OP.RESERVE, "TIMEOUT"))
    airline.always_fail(OP.GET_STATUS, ambiguous(Supplier.AIRLINE, OP.GET_STATUS, "TIMEOUT"))
    order_id = await make_claimed_order(session_factory)
    clock = FakeClock(START)
    saga = build_saga(session_factory, simulators, clock, unknown_deadline=timedelta(seconds=3))

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.finished is True
    assert result.status is OrderStatus.CANCELLED
    assert clock.now >= START + timedelta(seconds=3)  # дедлайн действительно ждали

    steps = await read_steps(session_factory, order_id)
    assert steps["AIRLINE"].status == "CANCELLED"
    events = await read_events(session_factory, order_id)
    assert "STEP_UNKNOWN" in events
    assert "STEP_CANCELLED" in events


async def test_cancel_failure_goes_to_manual_intervention(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    hotel = simulator(simulators, Supplier.HOTEL)
    hotel.script(OP.RESERVE, refused(Supplier.HOTEL, OP.RESERVE, "NO_AVAILABILITY"))
    airline = simulator(simulators, Supplier.AIRLINE)
    airline.always_fail(OP.CANCEL, ambiguous(Supplier.AIRLINE, OP.CANCEL, "TIMEOUT"))
    order_id = await make_claimed_order(session_factory)
    saga = build_saga(session_factory, simulators, FakeClock(START))

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.finished is True
    assert result.status is OrderStatus.MANUAL_INTERVENTION
    steps = await read_steps(session_factory, order_id)
    assert steps["AIRLINE"].status == "CANCEL_FAILED"
    assert "STEP_CANCEL_FAILED" in await read_events(session_factory, order_id)


async def test_intent_is_written_before_supplier_call(
    session_factory: async_sessionmaker[AsyncSession],
):
    """write-ahead: в момент вызова шаг уже в RESERVING."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    airline = simulator(simulators, Supplier.AIRLINE)

    async def probe(key: str) -> str:
        async with session_factory() as session:
            status = await session.scalar(select(Step.status).where(Step.idempotency_key == key))
        assert status is not None
        return status

    airline.probe = probe
    order_id = await make_claimed_order(session_factory)
    saga = build_saga(session_factory, simulators, FakeClock(START))

    await saga.run_order(order_id, worker_id=WORKER)

    assert airline.status_at_call, "заглушка не получила ни одного вызова"
    # В момент вызова шаг уже в статусе «вызов начат» — иначе падение
    # процесса между TX1 и TX2 потеряло бы намерение.
    in_flight = {OP.RESERVE: "RESERVING", OP.CONFIRM: "CONFIRMING"}
    assert {operation: status for operation, _, status in airline.status_at_call} == {
        operation: in_flight[operation] for operation, _, _ in airline.status_at_call
    }


async def test_planned_steps_are_cancelled_without_calls(
    session_factory: async_sessionmaker[AsyncSession],
):
    """После падения: отель отказал, остальные даже не начинали — отменяем без вызовов."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_claimed_order(session_factory)
    steps = await read_steps(session_factory, order_id)

    async with session_factory() as session, session.begin():
        assert await OrderRepository(session).set_status(
            order_id,
            worker_id=WORKER,
            status="COMPENSATING",
            failure_reason="HOTEL_REJECTED",
        )
        assert await StepRepository(session).set_status(
            steps["HOTEL"].id,
            status="REJECTED",
            expected_status="PLANNED",
            worker_id=WORKER,
            event_type="STEP_REJECTED",
        )

    saga = build_saga(session_factory, simulators, FakeClock(START))
    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.status is OrderStatus.CANCELLED
    final = await read_steps(session_factory, order_id)
    assert final["HOTEL"].status == "REJECTED"
    assert {final[s.value].status for s in ALL_SUPPLIERS if s is not Supplier.HOTEL} == {
        "CANCELLED"
    }
    assert all(not item.calls for item in simulators), "поставщиков не должны вызывать"


async def test_writes_require_lease(session_factory: async_sessionmaker[AsyncSession]):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_claimed_order(session_factory, worker=OTHER_WORKER)
    saga = build_saga(session_factory, simulators, FakeClock(START))

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.lease_lost is True
    assert (await read_order(session_factory, order_id)).status == "PENDING"
    assert {row.status for row in (await read_steps(session_factory, order_id)).values()} == {
        "PLANNED"
    }
    assert all(not item.calls for item in simulators)


async def test_inconsistent_state_goes_to_manual_intervention(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Заказ CONFIRMED без подтверждённых шагов — ошибка данных, а не переход."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_claimed_order(session_factory)

    async with session_factory() as session, session.begin():
        await session.execute(update(Order).where(Order.id == order_id).values(status="CONFIRMED"))

    saga = build_saga(session_factory, simulators, FakeClock(START))
    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.invalid_state is True
    assert (await read_order(session_factory, order_id)).status == "MANUAL_INTERVENTION"
    assert "ANOMALY_INVALID_STATE" in await read_events(session_factory, order_id)


async def test_exhausted_cancel_attempts_need_a_human(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Отмена уже шла и попытки исчерпаны: поставщика больше не зовём."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_claimed_order(session_factory)
    steps = await read_steps(session_factory, order_id)

    async with session_factory() as session, session.begin():
        assert await OrderRepository(session).set_status(
            order_id, worker_id=WORKER, status="COMPENSATING", failure_reason="HOTEL_REJECTED"
        )
        repository = StepRepository(session)
        for supplier, row in steps.items():
            if supplier in ("AIRLINE", "HOTEL"):
                continue
            assert await repository.set_status(
                row.id,
                status="CANCELLED",
                expected_status="PLANNED",
                worker_id=WORKER,
                event_type="STEP_CANCELLED",
            )
        # Отель отказал, остальные отменены; авиа уже отменялась и потратила попытки.
        assert await repository.set_status(
            steps["HOTEL"].id,
            status="REJECTED",
            expected_status="PLANNED",
            worker_id=WORKER,
            event_type="STEP_REJECTED",
        )
        assert await repository.set_status(
            steps["AIRLINE"].id,
            status="CANCELLING",
            expected_status="PLANNED",
            worker_id=WORKER,
            attempts=2,
        )

    saga = build_saga(session_factory, simulators, FakeClock(START))
    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.status is OrderStatus.MANUAL_INTERVENTION
    final = await read_steps(session_factory, order_id)
    assert final["AIRLINE"].status == "CANCEL_FAILED"
    assert all(not item.calls for item in simulators), "поставщиков звать уже нельзя"


async def test_missing_order_is_reported(session_factory: async_sessionmaker[AsyncSession]):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    saga = build_saga(session_factory, simulators, FakeClock(START))

    result = await saga.run_order(uuid.uuid4(), worker_id=WORKER)

    assert result.missing is True
    assert result.finished is False


async def test_iteration_limit_stops_the_loop(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Защита от бесконечного цикла: лимит итераций возвращает управление воркеру."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_claimed_order(session_factory)
    clock = FakeClock(START)
    saga = SagaExecutor(
        session_factory=session_factory,
        clients=by_supplier(*simulators),
        retry=fast_retry(),
        now=clock,
        sleep=clock.sleep,
        rand=lambda: 0.5,
        max_iterations=1,
    )

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.iteration_limit is True
    assert result.finished is False


async def test_not_found_on_get_status_repeats_operation(
    session_factory: async_sessionmaker[AsyncSession],
):
    """`getStatus` = NOT_FOUND: повторяем reserve тем же ключом и доводим заказ."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    airline = simulator(simulators, Supplier.AIRLINE)
    # Первые две попытки: ответ потерян, брони у поставщика нет.
    airline.script(
        OP.RESERVE,
        ambiguous(Supplier.AIRLINE, OP.RESERVE, "TIMEOUT"),
        ambiguous(Supplier.AIRLINE, OP.RESERVE, "TIMEOUT"),
    )
    order_id = await make_claimed_order(session_factory)
    saga = build_saga(session_factory, simulators, FakeClock(START))

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.status is OrderStatus.CONFIRMED
    key = f"{order_id}_AIRLINE"
    reserve_calls = [call for call in airline.calls if call[0] is OP.RESERVE]
    assert reserve_calls == [(OP.RESERVE, key)] * 3, "reserve должен повториться после NOT_FOUND"
    assert airline.reservation_id(key) is not None

    steps = await read_steps(session_factory, order_id)
    assert steps["AIRLINE"].status == "CONFIRMED"
    events = await read_events(session_factory, order_id)
    assert events.count("STEP_RESERVE_STARTED") >= 3


async def test_in_flight_step_after_crash_is_marked_unknown_and_resolved(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Процесс упал между TX1 и TX2: шаг в RESERVING, исход выясняем через getStatus."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    hotel = simulator(simulators, Supplier.HOTEL)
    order_id = await make_claimed_order(session_factory)
    steps = await read_steps(session_factory, order_id)
    key = f"{order_id}_HOTEL"

    async with session_factory() as session, session.begin():
        assert await StepRepository(session).set_status(
            steps["HOTEL"].id,
            status="RESERVING",
            expected_status="PLANNED",
            worker_id=WORKER,
            event_type="STEP_RESERVE_STARTED",
            attempts_delta=1,
        )
    # Бронь у поставщика уже создана — просто ответ не дошёл.
    hotel.states[key] = SupplierState.RESERVED
    hotel.reservations[key] = "res_crash"

    saga = build_saga(session_factory, simulators, FakeClock(START))
    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.status is OrderStatus.CONFIRMED
    steps_after = await read_steps(session_factory, order_id)
    assert steps_after["HOTEL"].status == "CONFIRMED"
    assert steps_after["HOTEL"].reservation_id == "res_crash"
    events = await read_events(session_factory, order_id)
    assert "STEP_UNKNOWN" in events
    assert "STEP_RESOLVED" in events
    assert [op for op, _ in hotel.calls if op is OP.RESERVE] == [], (
        "reserve повторно не вызываем: бронь уже была"
    )


async def test_duplicate_reservation_is_recorded_as_anomaly(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Поставщик выдал вторую бронь (режим DUPLICATE): держим первую и пишем аномалию."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    airline = simulator(simulators, Supplier.AIRLINE)
    order_id = await make_claimed_order(session_factory)
    steps = await read_steps(session_factory, order_id)
    key = f"{order_id}_AIRLINE"

    # Процесс упал после reserve: шаг в UNKNOWN, первая бронь уже записана.
    async with session_factory() as session, session.begin():
        assert await StepRepository(session).set_status(
            steps["AIRLINE"].id,
            status="UNKNOWN",
            expected_status="PLANNED",
            worker_id=WORKER,
            event_type="STEP_UNKNOWN",
            pending_operation="RESERVE",
            unknown_since=START,
            attempts=1,
        )
        await session.execute(
            update(Step).where(Step.id == steps["AIRLINE"].id).values(reservation_id="res_1")
        )

    # Поставщик знает про вторую бронь с другим идентификатором.
    airline.states[key] = SupplierState.RESERVED
    airline.reservations[key] = "res_2"

    saga = build_saga(session_factory, simulators, FakeClock(START))
    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.status is OrderStatus.CONFIRMED
    final = await read_steps(session_factory, order_id)
    assert final["AIRLINE"].reservation_id == "res_1", "держим первую бронь"
    events = await read_events(session_factory, order_id)
    assert "ANOMALY_DUPLICATE_RESERVATION" in events


async def test_lost_lease_is_recorded_in_journal(
    session_factory: async_sessionmaker[AsyncSession],
):
    """Запись не прошла, потому что аренда у другого воркера: фиксируем в журнале."""
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    order_id = await make_claimed_order(session_factory, worker=OTHER_WORKER)
    saga = build_saga(session_factory, simulators, FakeClock(START))

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.lease_lost is True
    events = await read_events(session_factory, order_id)
    assert "LEASE_LOST" in events
    assert "LEASE_ACQUIRED" in events
