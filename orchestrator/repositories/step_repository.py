from typing import List
from uuid import UUID
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from orchestrator.models.step import Step


class StepRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(self, order_id: UUID, provider_type: str) -> Step:
        step = Step(order_id=order_id, provider_type=provider_type, status="PLANNED")
        self.session.add(step)
        await self.session.flush()
        return step

    async def get_by_order_id(self, order_id: UUID) -> List[Step]:
        result = await self.session.execute(
            select(Step).where(Step.order_id == order_id)
        )
        return list(result.scalars().all())

    async def update_status(self, step_id: UUID, status: str, reservation_id: str = None) -> None:
        values = {"status": status}
        if reservation_id:
            values["reservation_id"] = reservation_id
            
        stmt = update(Step).where(Step.id == step_id).values(**values)
        await self.session.execute(stmt)