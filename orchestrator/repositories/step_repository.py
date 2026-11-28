from typing import List
from uuid import UUID
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from orchestrator.models.step import Step


class StepRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(self, order_id: UUID, provider_type: str) -> Step:
        """
        Создает новый шаг для заказа.

        Args:
            order_id (UUID): ID родительского заказа.
            provider_type (str): Тип поставщика (airline, hotel и т.д.).

        Returns:
            Step: Созданный объект шага.
        """
        step = Step(order_id=order_id, provider_type=provider_type, status="PLANNED")
        self.session.add(step)
        await self.session.flush()
        return step

    async def get_by_order_id(self, order_id: UUID) -> List[Step]:
        """
        Получает все шаги для конкретного заказа.

        Args:
            order_id (UUID): ID заказа.

        Returns:
            List[Step]: Список шагов.
        """
        result = await self.session.execute(
            select(Step).where(Step.order_id == order_id)
        )
        return list(result.scalars().all())

    async def update_status(self, step_id: UUID, status: str, reservation_id: str = None) -> None:
        """
        Обновляет статус шага и (опционально) ID брони.

        Args:
            step_id (UUID): ID шага.
            status (str): Новый статус.
            reservation_id (str, optional): ID брони от поставщика.
        """
        values = {"status": status}
        if reservation_id:
            values["reservation_id"] = reservation_id
            
        stmt = update(Step).where(Step.id == step_id).values(**values)
        await self.session.execute(stmt)