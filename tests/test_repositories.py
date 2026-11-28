import pytest
from uuid import uuid4
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.repositories import OrderRepository, StepRepository, EventRepository
from orchestrator.models import Order, Step

@pytest.mark.asyncio
async def test_create_order_with_steps(db_session: AsyncSession):
    """Тест: создание заказа и шагов в одной транзакции."""
    repo = OrderRepository(db_session)
    providers = ["airline", "hotel", "insurance", "transfer"]
    
    # Создаем заказ и шаги
    order = await repo.create_order_with_steps(idempotency_key="key-1", providers=providers)
    
    assert order.id is not None
    assert order.status == "PENDING"
    
    # Проверяем, что шаги создались
    step_repo = StepRepository(db_session)
    steps = await step_repo.get_by_order_id(order.id)
    assert len(steps) == 4
    assert steps[0].provider_type == "airline"

@pytest.mark.asyncio
async def test_duplicate_idempotency_key(db_session: AsyncSession):
    """Тест: повторный ключ (должен быть ValueError)."""
    repo = OrderRepository(db_session)
    providers = ["airline"]
    
    await repo.create_order_with_steps(idempotency_key="key-2", providers=providers)
    
    with pytest.raises(ValueError, match="Заказ с таким ключом идемпотентности уже существует"):
        await repo.create_order_with_steps(idempotency_key="key-2", providers=providers)

@pytest.mark.asyncio
async def test_acquire_lease(db_session: AsyncSession):
    """Тест: получение аренды."""
    repo = OrderRepository(db_session)
    order = await repo.create_order_with_steps(idempotency_key="key-3", providers=["airline"])
    
    success = await repo.acquire_lease(order.id, "worker-1")
    assert success is True

@pytest.mark.asyncio
async def test_update_status_with_wrong_worker(db_session: AsyncSession):
    """Тест: воркер не может обновить чужой заказ."""
    repo = OrderRepository(db_session)
    order = await repo.create_order_with_steps(idempotency_key="key-4", providers=["airline"])
    
    # Захватываем воркером 1
    await repo.acquire_lease(order.id, "worker-1")
    
    # Пытаемся обновить воркером 2
    success = await repo.update_status(order.id, "worker-2", "CONFIRMED")
    assert success is False

@pytest.mark.asyncio
async def test_update_step_status(db_session: AsyncSession):
    """Тест: обновление статуса шага с проверкой ожидаемого статуса."""
    order_repo = OrderRepository(db_session)
    step_repo = StepRepository(db_session)
    
    order = await order_repo.create_order_with_steps(idempotency_key="key-5", providers=["airline"])
    steps = await step_repo.get_by_order_id(order.id)
    step = steps[0]
    
    # Успешное обновление
    success = await step_repo.update_status(step.id, "RESERVED", expected_status="PLANNED")
    assert success is True
    
    # Неуспешное (статус уже не PLANNED)
    success = await step_repo.update_status(step.id, "CONFIRMED", expected_status="PLANNED")
    assert success is False