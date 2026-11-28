import pytest
import asyncio
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from orchestrator.config import settings
from orchestrator.models import Base


@pytest.fixture(scope="session")
def event_loop():
    """Создает event loop для всех тестов."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="function")
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Создает новую сессию и новое подключение для каждого теста.
    После теста всё полностью закрывается.
    """
    # 1. Создаем отдельный движок для каждого теста (безопасно, но чуть медленнее)
    test_engine = create_async_engine(settings.database_url, echo=False)
    
    # 2. Создаем таблицы (если их нет)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # 3. Создаем фабрику сессий
    session_maker = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False
    )

    # 4. Открываем сессию и отдаем её тесту
    async with session_maker() as session:
        yield session
    
    # 5. После теста полностью закрываем движок (соединение)
    await test_engine.dispose()