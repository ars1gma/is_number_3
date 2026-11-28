from typing import Optional
from uuid import UUID
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from orchestrator.models.order import Order


class OrderRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(self, idempotency_key: str) -> Order:
        """
        Создает новый заказ в базе данных.

        Args:
            idempotency_key (str): Уникальный ключ идемпотентности от клиента.

        Returns:
            Order: Созданный объект заказа.
        """
        order = Order(idempotency_key=idempotency_key, status="PENDING")
        self.session.add(order)
        await self.session.flush()
        return order

    async def get_by_idempotency_key(self, key: str) -> Optional[Order]:
        """
        Ищет заказ по ключу идемпотентности (защита от дублей).

        Args:
            key (str): Ключ идемпотентности.

        Returns:
            Optional[Order]: Найденный заказ или None.
        """
        result = await self.session.execute(
            select(Order).where(Order.idempotency_key == key)
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, order_id: UUID) -> Optional[Order]:
        """
        Ищет заказ по его уникальному ID.

        Args:
            order_id (UUID): Идентификатор заказа.

        Returns:
            Optional[Order]: Найденный заказ или None.
        """
        result = await self.session.execute(
            select(Order).where(Order.id == order_id)
        )
        return result.scalar_one_or_none()

    async def acquire_lease(self, order_id: UUID, worker_id: str, lease_seconds: int = 30) -> bool:
        """
        Атомарно захватывает заказ (аренда) для обработки воркером.
        Захват возможен, только если аренда истекла или не назначена.

        Args:
            order_id (UUID): ID заказа.
            worker_id (str): ID воркера, который захватывает заказ.
            lease_seconds (int): Время аренды в секундах.

        Returns:
            bool: True, если захват успешен, иначе False.
        """
        # Используем timezone-aware datetime
        now = datetime.now(timezone.utc)
        lease_time = now + timedelta(seconds=lease_seconds)
        
        stmt = (
            update(Order)
            .where(
                Order.id == order_id,
                (Order.worker_id.is_(None)) | (Order.lease_expires_at < now)
            )
            .values(worker_id=worker_id, lease_expires_at=lease_time)
            .returning(Order.id)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def update_status(self, order_id: UUID, status: str) -> None:
        """
        Обновляет общий статус заказа.

        Args:
            order_id (UUID): ID заказа.
            status (str): Новый статус.
        """
        stmt = update(Order).where(Order.id == order_id).values(status=status)
        await self.session.execute(stmt)