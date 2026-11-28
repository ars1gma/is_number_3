import uuid
from datetime import datetime
from typing import Optional, Any

from sqlalchemy import String, DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orchestrator.models.base import Base


class Event(Base):
    __tablename__ = "events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    
    # Ссылка на заказ (может быть NULL, если событие системное)
    order_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("public.orders.id", ondelete="CASCADE"), nullable=True, index=True
    )
    
    # Тип события (ORDER_CREATED, STEP_RESERVED, STEP_REJECTED и т.д.)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    
    # Дополнительные данные (JSON)
    payload: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONB, nullable=True)
    
    # Время создания (журнал append-only, поэтому только created_at)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    # Связь с заказом
    order: Mapped[Optional["Order"]] = relationship(back_populates="events")