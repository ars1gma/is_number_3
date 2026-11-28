"""Репозиторий шагов: чтение и смена статуса шага с записью события.

Обновление статуса — атомарная операция сравнения-и-записи: указывается
ожидаемый статус, и если его уже изменили (например, другой воркер или
восстановление после падения), запись не проходит.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.models.event import Event
from orchestrator.models.order import Order
from orchestrator.models.step import Step
from orchestrator.repositories.common import UNSET, is_unset


class StepRepository:
    """Шаги заказа."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_for_order(self, order_id: uuid.UUID) -> list[Step]:
        """Шаги заказа в фиксированном порядке поставщиков."""
        result = await self.session.execute(
            select(Step).where(Step.order_id == order_id).order_by(Step.supplier)
        )
        return list(result.scalars().all())

    async def create(self, *, order_id: uuid.UUID, supplier: str) -> Step:
        """Создаёт шаг. Дубликат пары (заказ, поставщик) не пройдёт по UNIQUE."""
        step = Step(
            order_id=order_id,
            supplier=supplier,
            idempotency_key=f"{order_id}_{supplier}",
            status="PLANNED",
        )
        self.session.add(step)
        await self.session.flush()
        return step

    async def set_status(
        self,
        step_id: uuid.UUID,
        *,
        status: str,
        expected_status: str | None = None,
        worker_id: str | None = None,
        event_type: str | None = None,
        event_data: dict[str, Any] | None = None,
        reservation_id: Any = UNSET,
        pending_operation: Any = UNSET,
        unknown_since: Any = UNSET,
        next_attempt_at: Any = UNSET,
        last_error: Any = UNSET,
        reject_reason: Any = UNSET,
        attempts: Any = UNSET,
        attempts_delta: int = 0,
    ) -> bool:
        """Меняет статус шага и (если задан `event_type`) пишет событие.

        `expected_status` включает защиту от гонок: если шаг уже не в этом
        статусе, вернётся `False` и ничего не изменится. Если передан
        `worker_id`, шаг обновляется только у заказа, арендованного этим
        воркером с действующей арендой.

        `attempts` задаёт значение счётчика явно (сброс при смене операции),
        `attempts_delta` — приращение к текущему значению.
        """
        values: dict[str, Any] = {"status": status, "updated_at": func.clock_timestamp()}
        for field, value in (
            ("reservation_id", reservation_id),
            ("pending_operation", pending_operation),
            ("unknown_since", unknown_since),
            ("next_attempt_at", next_attempt_at),
            ("last_error", last_error),
            ("reject_reason", reject_reason),
        ):
            if not is_unset(value):
                values[field] = value
        if not is_unset(attempts):
            values["attempts"] = attempts
        elif attempts_delta:
            values["attempts"] = Step.attempts + attempts_delta

        stmt = update(Step).where(Step.id == step_id)
        if expected_status is not None:
            stmt = stmt.where(Step.status == expected_status)
        if worker_id is not None:
            stmt = stmt.where(
                Step.order_id.in_(
                    select(Order.id).where(
                        Order.lease_owner == worker_id,
                        Order.lease_until > func.clock_timestamp(),
                    )
                )
            )

        row = (
            await self.session.execute(
                stmt.values(**values).returning(Step.id, Step.order_id, Step.status)
            )
        ).one_or_none()
        if row is None:
            return False

        if event_type is not None:
            self.session.add(
                Event(
                    order_id=row.order_id,
                    step_id=row.id,
                    type=event_type,
                    data={"status": status, **(event_data or {})},
                )
            )
        await self.session.flush()
        return True
