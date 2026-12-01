"""Executor и предохранитель: быстрый отказ, когда запрос к поставщику не уходил."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.domain.statuses import OrderStatus, Supplier
from orchestrator.models.step import Step
from orchestrator.retry.outcome import CallCategory
from orchestrator.suppliers.http import CIRCUIT_OPEN
from orchestrator.suppliers.models import CallResult, SupplierOperation
from tests.executor.fakes import (
    ALL_SUPPLIERS,
    FakeClock,
    FakeSimulator,
    ambiguous,
    read_events,
    read_order,
    read_steps,
)
from tests.executor.test_saga import START, WORKER, build_saga, make_claimed_order, simulator

pytestmark = pytest.mark.storage

OP = SupplierOperation


def circuit_open(supplier: Supplier, operation: SupplierOperation) -> CallResult:
    """Так HTTP-клиент отвечает, когда предохранитель не пропустил вызов."""
    return CallResult(supplier, operation, CallCategory.TEMPORARY_ERROR, error_code=CIRCUIT_OPEN)


async def test_supplier_behind_open_breaker_fails_fast(
    session_factory: async_sessionmaker[AsyncSession],
):
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    airline = simulator(simulators, Supplier.AIRLINE)
    airline.always_fail(OP.RESERVE, circuit_open(Supplier.AIRLINE, OP.RESERVE))
    order_id = await make_claimed_order(session_factory)
    clock = FakeClock(START)
    deadline = timedelta(seconds=60)
    saga = build_saga(session_factory, simulators, clock, unknown_deadline=deadline)

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.status is OrderStatus.CANCELLED
    assert clock.now < START + deadline  # дедлайн UNKNOWN не ждали

    order = await read_order(session_factory, order_id)
    assert order.failure_reason == "AIRLINE_REJECTED"
    steps = await read_steps(session_factory, order_id)
    assert steps["AIRLINE"].status == "REJECTED"
    async with session_factory() as session:
        reason = await session.scalar(
            select(Step.reject_reason).where(
                Step.order_id == order_id, Step.supplier == Supplier.AIRLINE.value
            )
        )
    assert reason == "SUPPLIER_UNAVAILABLE"
    assert {steps[s.value].status for s in ALL_SUPPLIERS if s is not Supplier.AIRLINE} == {
        "CANCELLED"
    }

    events = await read_events(session_factory, order_id)
    assert "STEP_UNKNOWN" not in events
    assert not any(op is OP.GET_STATUS for op, _ in airline.calls)


async def test_breaker_opening_mid_series_keeps_unknown_path(
    session_factory: async_sessionmaker[AsyncSession],
):
    # Первый reserve ушёл и потерялся — бронь у поставщика может быть.
    # Даже если дальше вызовы отбивает предохранитель, отказом это считать нельзя:
    # шаг идёт обычным путём UNKNOWN → дедлайн → отмена по ключу.
    simulators = [FakeSimulator(supplier) for supplier in ALL_SUPPLIERS]
    airline = simulator(simulators, Supplier.AIRLINE)
    airline.script(OP.RESERVE, ambiguous(Supplier.AIRLINE, OP.RESERVE, "TIMEOUT"))
    airline.always_fail(OP.RESERVE, circuit_open(Supplier.AIRLINE, OP.RESERVE))
    airline.always_fail(OP.GET_STATUS, circuit_open(Supplier.AIRLINE, OP.GET_STATUS))
    order_id = await make_claimed_order(session_factory)
    clock = FakeClock(START)
    saga = build_saga(session_factory, simulators, clock, unknown_deadline=timedelta(seconds=3))

    result = await saga.run_order(order_id, worker_id=WORKER)

    assert result.status is OrderStatus.CANCELLED
    order = await read_order(session_factory, order_id)
    assert order.failure_reason == "AIRLINE_UNRESOLVED"
    events = await read_events(session_factory, order_id)
    assert "STEP_UNKNOWN" in events
    steps = await read_steps(session_factory, order_id)
    assert steps["AIRLINE"].status == "CANCELLED"  # отменено по ключу
