"""Подключение к PostgreSQL: движок, фабрика сессий и границы транзакций.

Единственная точка входа оркестратора в базу. Таблиц имитаторов здесь нет:
их состояние живёт в схеме `simulators`, и оркестратор к ней не обращается
(см. `docs/storage.md`).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from orchestrator.config import get_settings

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None

#: Ограничение видимости схем: оркестратор работает только со своей схемой.
#: Поэтому неквалифицированные имена таблиц не могут задеть схему `simulators`.
SEARCH_PATH = "public"


def create_engine(database_url: str, *, search_path: str = SEARCH_PATH) -> AsyncEngine:
    """Создаёт асинхронный движок SQLAlchemy.

    Отдельная функция нужна, чтобы тесты и воркеры подставляли свою базу, а не
    пользовались единственным движком, созданным при импорте модуля.
    `search_path` сужает видимость до схемы оркестратора.
    """
    return create_async_engine(
        database_url,
        echo=False,
        pool_pre_ping=True,
        connect_args={"server_settings": {"search_path": search_path}},
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Фабрика сессий. `expire_on_commit=False`, чтобы объекты жили после commit."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def get_engine() -> AsyncEngine:
    """Движок процесса (создаётся лениво)."""
    global _engine
    if _engine is None:
        _engine = create_engine(get_settings().database_url)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Фабрика сессий процесса."""
    global _session_factory
    if _session_factory is None:
        _session_factory = create_session_factory(get_engine())
    return _session_factory


async def get_session() -> AsyncIterator[AsyncSession]:
    """Зависимость FastAPI: сессия на один HTTP-запрос."""
    async with get_session_factory()() as session:
        yield session


@asynccontextmanager
async def transaction() -> AsyncIterator[AsyncSession]:
    """Одна транзакция на блок кода.

    Вызовы поставщиков делаются **вне** этой транзакции: сначала фиксируется
    намерение (write-ahead), потом идёт вызов, потом фиксируется результат.
    """
    async with get_session_factory()() as session, session.begin():
        yield session


async def dispose_engine() -> None:
    """Закрывает пул соединений (в тестах и при остановке процесса)."""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
