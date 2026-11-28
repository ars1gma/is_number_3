from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from orchestrator.config import settings

# Создаем асинхронный движок (подключение к базе)
engine = create_async_engine(
    settings.database_url,
    echo=False,  # Поставьте True, если хотите видеть все SQL-запросы в консоли
    pool_pre_ping=True, # Проверка соединения перед использованием
)

# Создаем фабрику сессий (через нее мы будем делать запросы к БД)
async_session_maker = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


# Вспомогательная функция для получения сессии (пригодится в FastAPI)
async def get_session() -> AsyncSession:
    async with async_session_maker() as session:
        yield session