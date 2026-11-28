import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import String, DateTime, ForeignKey, func, CheckConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orchestrator.models.base import Base


class Step(Base):
    __tablename__ = "steps"

    # Добавляем ограничение на допустимые значения provider_type
    __table_args__ = (
        CheckConstraint(
            "provider_type IN ('airline', 'hotel', 'insurance', 'transfer')",
            name="check_provider_type"
        ),
        {"schema": "public"}
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    
    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("public.orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    
    provider_type: Mapped[str] = mapped_column(String(50), nullable=False)
    
    status: Mapped[str] = mapped_column(
        String(50), default="PLANNED", nullable=False
    )
    
    reservation_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    order: Mapped["Order"] = relationship(back_populates="steps")