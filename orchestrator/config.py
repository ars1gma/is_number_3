"""Настройки из переменных окружения (и `.env`).

Пароли и адреса не хранятся в коде: значения приходят из окружения.
Шаблон переменных — `.env.example`.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Параметры подключения оркестратора к PostgreSQL."""

    postgres_user: str = "postgres"
    postgres_password: str = "postgres"
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    #: Рабочая база оркестратора.
    postgres_db: str = "orchestrator"
    #: База для тестов: её можно чистить и пересоздавать.
    postgres_db_test: str = "orchestrator_test"
    #: База для тестов миграций (создаётся и удаляется тестами).
    postgres_db_migrations: str = "orchestrator_migrations"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    def sqlalchemy_url(self, database: str) -> str:
        """URL для asyncpg к указанной базе."""
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{database}"
        )

    @property
    def database_url(self) -> str:
        """Рабочая база оркестратора."""
        return self.sqlalchemy_url(self.postgres_db)

    @property
    def test_database_url(self) -> str:
        """База, на которой гоняются тесты репозиториев."""
        return self.sqlalchemy_url(self.postgres_db_test)

    @property
    def migrations_database_url(self) -> str:
        """Одноразовая база для проверки миграций."""
        return self.sqlalchemy_url(self.postgres_db_migrations)

    @property
    def admin_database_url(self) -> str:
        """Служебное подключение к базе `postgres` (создание/удаление баз в тестах)."""
        return self.sqlalchemy_url("postgres")


@lru_cache
def get_settings() -> Settings:
    """Настройки процесса. Кешируются, чтобы `.env` читался один раз."""
    return Settings()
