"""Модель события: журнал заказа, только на добавление."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orchestrator.models.base import Base

if TYPE_CHECKING:  # pragma: no cover - только для аннотаций
    from orchestrator.models.order import Order


class Event(Base):
    """Событие журнала.

    Журнал append-only: `UPDATE` и `DELETE` запрещены триггером
    `trg_events_immutable` (создаётся миграцией). `id` — BIGSERIAL, поэтому
    порядок событий монотонный и по нему восстанавливается история заказа.
    """

    __tablename__ = "events"
    __table_args__ = (Index("idx_events_order", "order_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    step_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("steps.id"))
    type: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    order: Mapped[Order] = relationship(back_populates="events", lazy="raise")
