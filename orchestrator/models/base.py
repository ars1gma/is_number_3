from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """
    Базовый класс для всех моделей.
    Все таблицы, унаследованные от него, будут автоматически
    привязаны к схеме public.
    """
    __table_args__ = {"schema": "public"}