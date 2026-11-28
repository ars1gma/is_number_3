"""Модель шага: состояние работы с одним поставщиком."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orchestrator.models.base import Base
from orchestrator.models.values import (
    PENDING_OPERATIONS,
    STEP_STATUSES,
    SUPPLIERS,
    sql_in,
)

if TYPE_CHECKING:  # pragma: no cover - только для аннотаций
    from orchestrator.models.order import Order


class Step(Base):
    """Шаг заказа у одного поставщика.

    У заказа ровно четыре шага, по одному на поставщика: это гарантирует
    `UNIQUE (order_id, supplier)`.
    """

    __tablename__ = "steps"
    __table_args__ = (
        CheckConstraint(f"supplier IN ({sql_in(SUPPLIERS)})", name="ck_steps_supplier"),
        CheckConstraint(f"status IN ({sql_in(STEP_STATUSES)})", name="ck_steps_status"),
        CheckConstraint(
            f"pending_operation IS NULL OR pending_operation IN ({sql_in(PENDING_OPERATIONS)})",
            name="ck_steps_pending_operation",
        ),
        UniqueConstraint("order_id", "supplier", name="uq_steps_order_id_supplier"),
        UniqueConstraint("idempotency_key", name="uq_steps_idempotency_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"), nullable=False)
    supplier: Mapped[str] = mapped_column(Text, nullable=False)
    # Ключ для поставщика: {order_id}_{SUPPLIER}, одинаковый для всех повторов.
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="PLANNED", server_default=text("'PLANNED'")
    )
    # Для UNKNOWN: какая операция осталась неясной (RESERVE или CONFIRM).
    pending_operation: Mapped[str | None] = mapped_column(Text)
    reservation_id: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    unknown_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    reject_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    order: Mapped[Order] = relationship(back_populates="steps", lazy="raise")
