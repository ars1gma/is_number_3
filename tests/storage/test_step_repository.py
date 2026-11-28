"""Тесты репозитория шагов: CAS-переходы, защита арендой, события."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.models import Event, Step
from orchestrator.models.values import SUPPLIERS
from orchestrator.repositories import OrderRepository, StepRepository

pytestmark = pytest.mark.storage


async def prepare(session: AsyncSession, key: str) -> tuple[StepRepository, list[Step]]:
    """Заказ, захваченный worker-1, и его шаги."""
    order_repo = OrderRepository(session)
    order, _ = await order_repo.create_order(idempotency_key=key, request_hash=f"hash-{key}")
    await order_repo.claim_orders(worker_id="worker-1", limit=10)
    return StepRepository(session), await StepRepository(session).list_for_order(order.id)


async def test_list_for_order_returns_all_suppliers(db_session: AsyncSession) -> None:
    _, steps = await prepare(db_session, "step-1")
    assert [step.supplier for step in steps] == list(SUPPLIERS)


async def test_set_status_is_compare_and_set(db_session: AsyncSession) -> None:
    repo, steps = await prepare(db_session, "step-2")
    step = steps[0]

    assert (
        await repo.set_status(
            step.id, status="RESERVED", expected_status="PLANNED", worker_id="worker-1"
        )
        is True
    )
    # Второй раз с тем же ожидаемым статусом — уже не пройдёт.
    assert (
        await repo.set_status(
            step.id, status="CONFIRMED", expected_status="PLANNED", worker_id="worker-1"
        )
        is False
    )


async def test_set_status_requires_order_lease(db_session: AsyncSession) -> None:
    repo, steps = await prepare(db_session, "step-3")
    step = steps[0]

    assert (
        await repo.set_status(
            step.id, status="RESERVED", expected_status="PLANNED", worker_id="worker-2"
        )
        is False
    )
    assert (
        await repo.set_status(
            step.id, status="RESERVED", expected_status="PLANNED", worker_id="worker-1"
        )
        is True
    )


async def test_set_status_updates_fields_and_writes_event(db_session: AsyncSession) -> None:
    repo, steps = await prepare(db_session, "step-4")
    step = steps[0]
    unknown_since = datetime.now(UTC)

    changed = await repo.set_status(
        step.id,
        status="UNKNOWN",
        expected_status="PLANNED",
        worker_id="worker-1",
        event_type="STEP_UNKNOWN",
        event_data={"attempt": 2},
        pending_operation="RESERVE",
        unknown_since=unknown_since,
        attempts_delta=2,
        last_error="timeout",
    )
    assert changed is True

    await db_session.refresh(step)
    assert step.status == "UNKNOWN"
    assert step.pending_operation == "RESERVE"
    assert step.unknown_since == unknown_since
    assert step.attempts == 2
    assert step.last_error == "timeout"

    events = (await db_session.scalars(select(Event).where(Event.step_id == step.id))).all()
    assert [event.type for event in events] == ["STEP_UNKNOWN"]
    assert events[0].data == {"status": "UNKNOWN", "attempt": 2}


async def test_create_duplicate_step_is_rejected(db_session: AsyncSession) -> None:
    order_repo = OrderRepository(db_session)
    order, _ = await order_repo.create_order(idempotency_key="step-5", request_hash="hash")
    repo = StepRepository(db_session)

    with pytest.raises(IntegrityError):
        await repo.create(order_id=order.id, supplier="AIRLINE")
    await db_session.rollback()


async def test_set_status_can_reset_attempts(db_session: AsyncSession) -> None:
    """Смена операции сбрасывает счётчик: attempts задаётся явно."""
    repo, steps = await prepare(db_session, "step-6")
    step = steps[0]

    assert await repo.set_status(
        step.id, status="RESERVED", expected_status="PLANNED", worker_id="worker-1", attempts=3
    )
    await db_session.refresh(step)
    assert step.attempts == 3

    assert await repo.set_status(
        step.id, status="CONFIRMED", expected_status="RESERVED", worker_id="worker-1", attempts=1
    )
    await db_session.refresh(step)
    assert step.attempts == 1

    assert await repo.set_status(
        step.id,
        status="CONFIRMING",
        expected_status="CONFIRMED",
        worker_id="worker-1",
        attempts_delta=2,
    )
    await db_session.refresh(step)
    assert step.attempts == 3
