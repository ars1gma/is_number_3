import uuid
from datetime import datetime
from typing import List, Optional

from sqlalchemy import String, DateTime, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orchestrator.models.base import Base


class Order(Base):
    __tablename__ = "orders"

    # Уникальный ID заказа (UUID)
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    
    # Ключ идемпотентности (защита от дублей от клиента)
    idempotency_key: Mapped[str] = mapped_column(
        String(255), unique=True, index=True, nullable=False
    )
    
    # Общий статус заказа (PENDING, CONFIRMED, CANCELLED, MANUAL_INTERVENTION)
    status: Mapped[str] = mapped_column(
        String(50), default="PENDING", nullable=False
    )
    
    # Поля для аренды (lease) - чтобы два воркера не взяли один заказ
    worker_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Время создания и обновления
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Связь с шагами (один заказ -> много шагов)
    steps: Mapped[List["Step"]] = relationship(back_populates="order")
    # Связь с событиями
    events: Mapped[List["Event"]] = relationship(back_populates="order")