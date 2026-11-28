from typing import Optional
from uuid import UUID
from datetime import datetime, timedelta
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from orchestrator.models.order import Order


class OrderRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(self, idempotency_key: str) -> Order:
        order = Order(idempotency_key=idempotency_key, status="PENDING")
        self.session.add(order)
        await self.session.flush()
        return order

    async def get_by_idempotency_key(self, key: str) -> Optional[Order]:
        result = await self.session.execute(
            select(Order).where(Order.idempotency_key == key)
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, order_id: UUID) -> Optional[Order]:
        result = await self.session.execute(
            select(Order).where(Order.id == order_id)
        )
        return result.scalar_one_or_none()

    async def acquire_lease(self, order_id: UUID, worker_id: str, lease_seconds: int = 30) -> bool:
        lease_time = datetime.utcnow() + timedelta(seconds=lease_seconds)
        stmt = (
            update(Order)
            .where(
                Order.id == order_id,
                (Order.worker_id.is_(None)) | (Order.lease_expires_at < datetime.utcnow())
            )
            .values(worker_id=worker_id, lease_expires_at=lease_time)
            .returning(Order.id)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def update_status(self, order_id: UUID, status: str) -> None:
        stmt = update(Order).where(Order.id == order_id).values(status=status)
        await self.session.execute(stmt)