import pytest
from uuid import uuid4
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.repositories import OrderRepository, StepRepository, EventRepository


@pytest.mark.asyncio
async def test_create_order(db_session: AsyncSession):
    """Тест: создание заказа и поиск по ключу идемпотентности."""
    repo = OrderRepository(db_session)
    
    # Создаем заказ
    order = await repo.create(idempotency_key="test-key-123")
    assert order.id is not None
    assert order.status == "PENDING"
    
    # Ищем его по ключу
    found_order = await repo.get_by_idempotency_key("test-key-123")
    assert found_order is not None
    assert found_order.id == order.id