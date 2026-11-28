"""Репозиторий журнала событий.

Журнал только на добавление: `UPDATE` и `DELETE` запрещены триггером БД
(`trg_events_immutable`). Методы репозитория пишут события в транзакции
вызывающего вместе с изменением статуса — иначе журнал и состояние разъедутся.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.models.event import Event


class EventRepository:
    """Журнал событий заказа."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def log(
        self,
        event_type: str,
        *,
        order_id: uuid.UUID,
        step_id: uuid.UUID | None = None,
        data: dict[str, Any] | None = None,
    ) -> Event:
        """Добавляет событие в журнал."""
        event = Event(
            order_id=order_id,
            step_id=step_id,
            type=event_type,
            data=data or {},
        )
        self.session.add(event)
        await self.session.flush()
        return event

    async def list_for_order(self, order_id: uuid.UUID) -> list[Event]:
        """События заказа в порядке появления."""
        result = await self.session.execute(
            select(Event).where(Event.order_id == order_id).order_by(Event.id)
        )
        return list(result.scalars().all())

    async def list_for_step(self, step_id: uuid.UUID) -> list[Event]:
        """События одного шага в порядке появления."""
        result = await self.session.execute(
            select(Event).where(Event.step_id == step_id).order_by(Event.id)
        )
        return list(result.scalars().all())
