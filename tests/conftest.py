import pytest
import asyncio
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from orchestrator.config import settings
from orchestrator.models import Base

# Создаем тестовый движок (подключение к базе)
engine = create_async_engine(settings.database_url, echo=False)

# Создаем фабрику сессий
TestingSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


@pytest.fixture(scope="session")
def event_loop():
    """Создает event loop для всех тестов."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="function")
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Фикстура, которая создает чистую сессию для каждого теста.
    После теста изменения откатываются (rollback), чтобы база оставалась чистой.
    """
    # Создаем таблицы (если их нет) перед тестами
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # Создаем сессию
    async with TestingSessionLocal() as session:
        # Начинаем транзакцию
        async with session.begin():
            yield session
            # После теста откатываем все изменения
            await session.rollback()