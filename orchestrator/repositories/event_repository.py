from typing import Optional, Dict, Any
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from orchestrator.models.event import Event


class EventRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def log(self, event_type: str, order_id: Optional[UUID] = None, payload: Optional[Dict[str, Any]] = None) -> Event:
        event = Event(
            order_id=order_id,
            event_type=event_type,
            payload=payload or {}
        )
        self.session.add(event)
        await self.session.flush()
        return event