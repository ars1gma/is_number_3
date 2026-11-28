import pytest
import uuid
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from orchestrator.repositories import OrderRepository, StepRepository, EventRepository
from orchestrator.models import Order, Step

@pytest.mark.asyncio
async def test_create_order(db_session: AsyncSession):
    """Тест: создание заказа."""
    repo = OrderRepository(db_session)
    order = await repo.create(idempotency_key="key-1")
    assert order.id is not None
    assert order.status == "PENDING"

@pytest.mark.asyncio
async def test_duplicate_idempotency_key(db_session: AsyncSession):
    """Тест: повторный ключ (должна быть ошибка)."""
    repo = OrderRepository(db_session)
    await repo.create(idempotency_key="key-2")
    
    with pytest.raises(IntegrityError): # Ожидаем ошибку базы данных
        await repo.create(idempotency_key="key-2")

@pytest.mark.asyncio
async def test_create_steps(db_session: AsyncSession):
    """Тест: создание шагов."""
    order_repo = OrderRepository(db_session)
    step_repo = StepRepository(db_session)
    
    order = await order_repo.create(idempotency_key="key-3")
    step1 = await step_repo.create(order_id=order.id, provider_type="airline")
    step2 = await step_repo.create(order_id=order.id, provider_type="hotel")
    
    steps = await step_repo.get_by_order_id(order.id)
    assert len(steps) == 2
    assert steps[0].provider_type == "airline"

@pytest.mark.asyncio
async def test_acquire_lease(db_session: AsyncSession):
    """Тест: получение аренды."""
    repo = OrderRepository(db_session)
    order = await repo.create(idempotency_key="key-4")
    
    # Захватываем заказ воркером 1
    success = await repo.acquire_lease(order.id, "worker-1")
    assert success is True

@pytest.mark.asyncio
async def test_lease_not_available(db_session: AsyncSession):
    """Тест: нельзя получить чужую активную аренду."""
    repo = OrderRepository(db_session)
    order = await repo.create(idempotency_key="key-5")
    
    # Захватываем заказ воркером 1
    await repo.acquire_lease(order.id, "worker-1")
    
    # Пытаемся захватить тем же заказом воркером 2
    success = await repo.acquire_lease(order.id, "worker-2")
    assert success is False

@pytest.mark.asyncio
async def test_event_creation(db_session: AsyncSession):
    """Тест: создание события."""
    order_repo = OrderRepository(db_session)
    event_repo = EventRepository(db_session)
    
    order = await order_repo.create(idempotency_key="key-6")
    event = await event_repo.log("ORDER_CREATED", order_id=order.id, payload={"test": "data"})
    
    assert event.id is not None
    assert event.event_type == "ORDER_CREATED"
    assert event.payload["test"] == "data"