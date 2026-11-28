"""Ограничения целостности в БД: уникальность, CHECK, FK, append-only."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.models import Event, Order, Step
from orchestrator.repositories import OrderRepository

pytestmark = pytest.mark.storage


async def make_order(session: AsyncSession) -> Order:
    """Заказ с четырьмя шагами."""
    order, _ = await OrderRepository(session).create_order(
        idempotency_key=f"key-{uuid.uuid4()}", request_hash="hash"
    )
    return order


async def test_idempotency_key_is_unique(db_session: AsyncSession) -> None:
    order = await make_order(db_session)
    db_session.add(Order(idempotency_key=order.idempotency_key, request_hash="other"))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_order_requires_request_hash(db_session: AsyncSession) -> None:
    db_session.add(Order(idempotency_key="no-hash"))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_order_status_is_checked(db_session: AsyncSession) -> None:
    order = await make_order(db_session)
    with pytest.raises(IntegrityError):
        await db_session.execute(update(Order).where(Order.id == order.id).values(status="BOGUS"))
    await db_session.rollback()


async def test_step_supplier_is_uppercase_and_checked(db_session: AsyncSession) -> None:
    """`airline` из старого кода не пройдёт: в контракте — `AIRLINE`."""
    order = await make_order(db_session)
    db_session.add(Step(order_id=order.id, supplier="airline", idempotency_key="dup"))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_step_status_is_checked(db_session: AsyncSession) -> None:
    order = await make_order(db_session)
    with pytest.raises(IntegrityError):
        await db_session.execute(
            update(Step).where(Step.order_id == order.id).values(status="BOGUS")
        )
    await db_session.rollback()


async def test_step_pending_operation_is_checked(db_session: AsyncSession) -> None:
    order = await make_order(db_session)
    with pytest.raises(IntegrityError):
        await db_session.execute(
            update(Step)
            .where(Step.order_id == order.id)
            .values(status="UNKNOWN", pending_operation="CANCEL")
        )
    await db_session.rollback()


async def test_order_cannot_have_two_steps_for_one_supplier(
    db_session: AsyncSession,
) -> None:
    order = await make_order(db_session)
    db_session.add(Step(order_id=order.id, supplier="AIRLINE", idempotency_key="another-key"))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_step_requires_existing_order(db_session: AsyncSession) -> None:
    db_session.add(
        Step(
            order_id=uuid.uuid4(),
            supplier="HOTEL",
            idempotency_key=f"{uuid.uuid4()}_HOTEL",
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_event_requires_order(db_session: AsyncSession) -> None:
    db_session.add(Event(order_id=None, type="SYSTEM"))  # type: ignore[arg-type]
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_event_requires_data(db_session: AsyncSession) -> None:
    """NOT NULL на data проверяем в обход ORM-дефолта `{}`."""
    order = await make_order(db_session)
    with pytest.raises(IntegrityError):
        await db_session.execute(
            text("INSERT INTO events (order_id, type, data) VALUES (:order_id, 'X', NULL)"),
            {"order_id": order.id},
        )
    await db_session.rollback()


async def test_events_are_append_only(db_session: AsyncSession) -> None:
    """UPDATE и DELETE журнала запрещены триггером."""
    order = await make_order(db_session)

    with pytest.raises(DBAPIError, match="append-only"):
        async with db_session.begin_nested():
            await db_session.execute(
                update(Event).where(Event.order_id == order.id).values(type="REWRITTEN")
            )

    with pytest.raises(DBAPIError, match="append-only"):
        async with db_session.begin_nested():
            await db_session.execute(delete(Event).where(Event.order_id == order.id))

    events = (await db_session.scalars(select(Event).where(Event.order_id == order.id))).all()
    assert [event.type for event in events] == ["ORDER_CREATED"]
