"""Тесты репозитория заказов: идемпотентность, транзакции, статусы."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.models import Event, Order, Step
from orchestrator.models.values import SUPPLIERS
from orchestrator.repositories import IdempotencyKeyReused, OrderRepository

pytestmark = pytest.mark.storage


async def test_create_order_with_four_steps_and_event(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    order, created = await repo.create_order(
        idempotency_key="key-1", request_hash="hash-1", payload={"nights": 2}
    )

    assert created is True
    assert order.status == "PENDING"
    assert order.payload == {"nights": 2}

    steps = (await db_session.scalars(select(Step).where(Step.order_id == order.id))).all()
    assert {step.supplier for step in steps} == set(SUPPLIERS)
    assert {step.idempotency_key for step in steps} == {
        f"{order.id}_{supplier}" for supplier in SUPPLIERS
    }
    assert {step.status for step in steps} == {"PLANNED"}

    events = (await db_session.scalars(select(Event).where(Event.order_id == order.id))).all()
    assert [event.type for event in events] == ["ORDER_CREATED"]


async def test_repeat_request_returns_existing_order(db_session: AsyncSession) -> None:
    """Тот же ключ и то же тело — тот же заказ, без второго набора шагов."""
    repo = OrderRepository(db_session)
    first, created_first = await repo.create_order(idempotency_key="key-2", request_hash="hash-2")
    second, created_second = await repo.create_order(idempotency_key="key-2", request_hash="hash-2")

    assert created_first is True
    assert created_second is False
    assert second.id == first.id

    steps = (await db_session.scalars(select(Step).where(Step.order_id == first.id))).all()
    events = (await db_session.scalars(select(Event).where(Event.order_id == first.id))).all()
    assert len(steps) == 4
    assert [event.type for event in events] == ["ORDER_CREATED"]


async def test_same_key_with_other_body_is_rejected(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    await repo.create_order(idempotency_key="key-3", request_hash="hash-3")

    with pytest.raises(IdempotencyKeyReused):
        await repo.create_order(idempotency_key="key-3", request_hash="another-hash")


async def test_invalid_supplier_set_is_rejected(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    with pytest.raises(ValueError, match="ровно 4 шага"):
        await repo.create_order(
            idempotency_key="key-4", request_hash="hash-4", suppliers=["AIRLINE"]
        )


async def test_order_and_steps_are_persisted(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Коммит сохраняет заказ, четыре шага и событие."""
    async with session_factory() as session:
        order, _ = await OrderRepository(session).create_order(
            idempotency_key="key-5", request_hash="hash-5"
        )
        order_id = order.id
        await session.commit()

    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 1
        assert await session.scalar(select(func.count()).select_from(Step)) == 4
        assert await session.scalar(select(func.count()).select_from(Event)) == 1
        assert await session.get(Order, order_id) is not None


async def test_failed_transaction_leaves_no_partial_data(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Падение в середине транзакции не оставляет половину заказа."""
    async with session_factory() as session:
        await OrderRepository(session).create_order(idempotency_key="key-6", request_hash="hash-6")
        await session.commit()

    async with session_factory() as session:
        order, _ = await OrderRepository(session).create_order(
            idempotency_key="key-6-broken", request_hash="hash-6"
        )
        # Ломаем транзакцию уже после вставки заказа и четырёх шагов.
        session.add(Step(order_id=order.id, supplier="AIRLINE", idempotency_key="dup"))
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 1
        assert await session.scalar(select(func.count()).select_from(Step)) == 4
        assert await session.scalar(select(func.count()).select_from(Event)) == 1


async def test_set_status_requires_lease(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    order, _ = await repo.create_order(idempotency_key="key-7", request_hash="hash-7")

    assert await repo.set_status(order.id, worker_id="worker-1", status="CONFIRMED") is False

    events = (await db_session.scalars(select(Event).where(Event.order_id == order.id))).all()
    assert [event.type for event in events] == ["ORDER_CREATED"]


async def test_set_status_writes_event(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    order, _ = await repo.create_order(idempotency_key="key-8", request_hash="hash-8")
    await repo.claim_orders(worker_id="worker-1", limit=10)

    changed = await repo.set_status(
        order.id,
        worker_id="worker-1",
        status="COMPENSATING",
        failure_reason="HOTEL_REJECTED",
    )
    assert changed is True

    await db_session.refresh(order)
    assert order.status == "COMPENSATING"
    assert order.failure_reason == "HOTEL_REJECTED"

    events = (
        await db_session.scalars(select(Event).where(Event.order_id == order.id).order_by(Event.id))
    ).all()
    assert [event.type for event in events] == [
        "ORDER_CREATED",
        "LEASE_ACQUIRED",
        "ORDER_STATUS_CHANGED",
    ]
    assert events[-1].data == {"from": "PENDING", "to": "COMPENSATING"}


async def test_claim_writes_lease_acquired_event(db_session: AsyncSession) -> None:
    """Взятие аренды видно в журнале (contracts/data-model.md §5)."""
    repo = OrderRepository(db_session)
    order, _ = await repo.create_order(idempotency_key="key-10", request_hash="hash")

    claimed = await repo.claim_orders(worker_id="worker-1", limit=10)

    assert claimed == [order.id]
    events = (
        await db_session.scalars(select(Event).where(Event.order_id == order.id).order_by(Event.id))
    ).all()
    assert [event.type for event in events] == ["ORDER_CREATED", "LEASE_ACQUIRED"]
    assert events[-1].data == {"workerId": "worker-1"}
