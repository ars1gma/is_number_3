from typing import List, Optional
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
        """
        step = Step(order_id=order_id, provider_type=provider_type, status="PLANNED")
        self.session.add(step)
        await self.session.flush()
        return step

    async def get_by_order_id(self, order_id: UUID) -> List[Step]:
        """
        Получает все шаги для конкретного заказа.
        """
        result = await self.session.execute(
            select(Step).where(Step.order_id == order_id)
        )
        return list(result.scalars().all())

    async def update_status(
        self, 
        step_id: UUID, 
        status: str, 
        expected_status: Optional[str] = None,
        reservation_id: Optional[str] = None
    ) -> bool:
        """
        Обновляет статус шага. Проверяет ожидаемый статус.
        Возвращает True, если обновление успешно.
        """
        values = {"status": status}
        if reservation_id:
            values["reservation_id"] = reservation_id
            
        stmt = update(Step).where(Step.id == step_id)
        
        # Если передан ожидаемый статус, добавляем проверку в WHERE
        if expected_status:
            stmt = stmt.where(Step.status == expected_status)
            
        stmt = stmt.values(**values).returning(Step.id)
        
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None