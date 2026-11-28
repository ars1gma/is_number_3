from typing import Optional
from uuid import UUID
from datetime import datetime, timezone, timedelta
from sqlalchemy import select, update, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError
from orchestrator.models.order import Order
from orchestrator.models.step import Step
from orchestrator.models.event import Event


class OrderRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create_order_with_steps(self, idempotency_key: str, providers: list[str]) -> Order:
        """
        Создает заказ и шаги для него в одной транзакции.
        Если ключ уже существует, выбрасывает ValueError.
        """
        # Проверка на дубликат ключа
        existing = await self.get_by_idempotency_key(idempotency_key)
        if existing:
            raise ValueError("Заказ с таким ключом идемпотентности уже существует")

        # Создаем заказ
        order = Order(idempotency_key=idempotency_key, status="PENDING")
        self.session.add(order)
        await self.session.flush()

        # Создаем шаги (4 штуки)
        for provider in providers:
            step = Step(order_id=order.id, provider_type=provider, status="PLANNED")
            self.session.add(step)
        
        # Создаем событие
        event = Event(order_id=order.id, event_type="ORDER_CREATED", payload={"key": idempotency_key})
        self.session.add(event)

        await self.session.flush()
        return order

    async def get_by_idempotency_key(self, key: str) -> Optional[Order]:
        """
        Ищет заказ по ключу идемпотентности.
        """
        result = await self.session.execute(
            select(Order).where(Order.idempotency_key == key)
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, order_id: UUID) -> Optional[Order]:
        """
        Ищет заказ по ID.
        """
        result = await self.session.execute(
            select(Order).where(Order.id == order_id)
        )
        return result.scalar_one_or_none()

    async def acquire_lease(self, order_id: UUID, worker_id: str, lease_seconds: int = 30) -> bool:
        """
        Атомарно захватывает заказ (аренда). Использует func.now() для времени.
        """
        # Используем func.now() в SQL запросе для избежания рассинхрона времени
        stmt = (
            update(Order)
            .where(
                Order.id == order_id,
                (Order.worker_id.is_(None)) | (Order.lease_expires_at < func.now())
            )
            .values(
                worker_id=worker_id,
                lease_expires_at=func.now() + timedelta(seconds=lease_seconds)
            )
            .returning(Order.id)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def update_status(self, order_id: UUID, worker_id: str, status: str) -> bool:
        """
        Обновляет статус заказа. Только если воркер владеет заказом и аренда активна.
        Возвращает True, если обновление прошло успешно.
        """
        stmt = (
            update(Order)
            .where(
                Order.id == order_id,
                Order.worker_id == worker_id, # Проверка, что это тот самый воркер
                Order.lease_expires_at > func.now() # Проверка, что аренда не истекла
            )
            .values(status=status)
            .returning(Order.id)
        )
        result = await self.session.execute(stmt)
        # Проверка результата (вернулась ли строка)
        return result.scalar_one_or_none() is not None