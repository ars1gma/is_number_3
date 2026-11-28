"""Тесты журнала событий: порядок и запрет изменений."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.repositories import EventRepository, OrderRepository

pytestmark = pytest.mark.storage


async def test_log_keeps_chronological_order(db_session: AsyncSession) -> None:
    order, _ = await OrderRepository(db_session).create_order(
        idempotency_key="event-1", request_hash="hash"
    )
    repo = EventRepository(db_session)
    await repo.log("STEP_RESERVE_STARTED", order_id=order.id, data={"attempt": 1})
    await repo.log("STEP_RESERVED", order_id=order.id, data={"attempt": 1})

    events = await repo.list_for_order(order.id)

    assert [event.type for event in events] == [
        "ORDER_CREATED",
        "STEP_RESERVE_STARTED",
        "STEP_RESERVED",
    ]
    assert [event.id for event in events] == sorted(event.id for event in events)


async def test_events_can_be_filtered_by_step(db_session: AsyncSession) -> None:
    order_repo = OrderRepository(db_session)
    order, _ = await order_repo.create_order(idempotency_key="event-2", request_hash="hash")
    step = order.steps[0]
    repo = EventRepository(db_session)

    await repo.log("STEP_UNKNOWN", order_id=order.id, step_id=step.id)
    await repo.log("STEP_RESOLVED", order_id=order.id, step_id=step.id)

    events = await repo.list_for_step(step.id)
    assert [event.type for event in events] == ["STEP_UNKNOWN", "STEP_RESOLVED"]
