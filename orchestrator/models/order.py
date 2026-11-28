"""Модель заказа: единый статус, тело запроса и аренда для воркера."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orchestrator.models.base import Base
from orchestrator.models.values import ORDER_STATUSES, sql_in

if TYPE_CHECKING:  # pragma: no cover - только для аннотаций
    from orchestrator.models.event import Event
    from orchestrator.models.step import Step


class Order(Base):
    """Заказ поездки.

    Статус заказа вычисляется из статусов шагов (`contracts/statuses.md`).
    Аренда (`lease_owner`, `lease_until`) нужна воркеру восстановления, чтобы
    один заказ не взяли два процесса одновременно.
    """

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(f"status IN ({sql_in(ORDER_STATUSES)})", name="ck_orders_status"),
        UniqueConstraint("idempotency_key", name="uq_orders_idempotency_key"),
        # Партиальный индекс под запрос воркера восстановления (docs/architecture.md §5).
        Index(
            "idx_orders_recovery",
            "status",
            "lease_until",
            postgresql_where=text("status IN ('PENDING', 'COMPENSATING')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Значение заголовка Idempotency-Key: второй такой же запрос не создаёт заказ.
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    # SHA-256 нормализованного тела запроса: тот же ключ с другим телом — ошибка.
    request_hash: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="PENDING", server_default=text("'PENDING'")
    )
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    # Причина ухода в COMPENSATING (HOTEL_REJECTED и т. п.), заполняется один раз.
    failure_reason: Mapped[str | None] = mapped_column(Text)
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # Шаги всегда нужны раннеру вместе с заказом (4 строки), поэтому selectin.
    steps: Mapped[list[Step]] = relationship(
        back_populates="order", lazy="selectin", order_by="Step.supplier"
    )
    # Журнал читается через EventRepository: ленивая подгрузка в async запрещена.
    events: Mapped[list[Event]] = relationship(back_populates="order", lazy="raise")
