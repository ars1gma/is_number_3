"""Базовый класс моделей оркестратора.

Таблицы оркестратора физически живут в схеме `public`; состояние имитаторов —
в схеме `simulators` (её описывают модели имитаторов, см. `docs/storage.md`).

Схема здесь не указывается намеренно: соединение оркестратора ограничено
`search_path=public` (см. `orchestrator.database.create_engine`), поэтому
неквалифицированные имена таблиц не могут попасть в чужую схему, а миграции
и модели не расходятся из-за квалификации (проверяется `alembic check`).
"""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

#: Схема, в которой живут данные оркестратора.
ORCHESTRATOR_SCHEMA = "public"


class Base(DeclarativeBase):
    """Базовый класс всех моделей оркестратора."""

    metadata = MetaData()
