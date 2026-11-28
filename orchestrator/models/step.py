import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import String, DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orchestrator.models.base import Base


class Step(Base):
    __tablename__ = "steps"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    
    # Ссылка на заказ (внешний ключ)
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("public.orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    
    # Тип поставщика (airline, hotel, insurance, transfer)
    provider_type: Mapped[str] = mapped_column(String(50), nullable=False)
    
    # Статус шага (PLANNED, RESERVING, RESERVED, CONFIRMED, REJECTED, UNKNOWN, CANCELLING, CANCELLED)
    status: Mapped[str] = mapped_column(
        String(50), default="PLANNED", nullable=False
    )
    
    # ID брони, который вернул поставщик
    reservation_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    
    # Время создания и обновления
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Связь с заказом
    order: Mapped["Order"] = relationship(back_populates="steps")