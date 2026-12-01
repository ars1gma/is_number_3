"""Настройки из переменных окружения (и `.env`).

Пароли и адреса не хранятся в коде: значения приходят из окружения.
Шаблон переменных — `.env.example`.
"""

import os
import socket
import uuid
from datetime import timedelta
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

from orchestrator.domain.statuses import Supplier
from orchestrator.retry.policy import RetryPolicy, RetrySettings

#: Метка этого запуска процесса. Контейнер после `kill` + `up -d` получает тот же
#: hostname и тот же pid 1 — без метки новый воркер назывался бы как старый, и
#: аренда (`WHERE lease_owner = :me`) не отличила бы их друг от друга.
_PROCESS_TOKEN = uuid.uuid4().hex[:6]


class Settings(BaseSettings):
    """Параметры оркестратора: PostgreSQL, адреса поставщиков, таймауты и повторы."""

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

    # Адреса поставщиков (порты — docs/architecture.md). Внутри Docker Compose
    # вместо localhost указывается имя сервиса, например http://hotel:8102.
    supplier_airline_url: str = "http://localhost:8101"
    supplier_hotel_url: str = "http://localhost:8102"
    supplier_insurance_url: str = "http://localhost:8103"
    supplier_transfer_url: str = "http://localhost:8104"

    # Таймауты и повторы вызовов поставщиков: contracts/retry-policy.md.
    # Значения в миллисекундах, как в документе и в .env-файлах.
    supplier_connect_timeout_ms: int = 1000
    supplier_read_timeout_ms: int = 5000
    call_max_attempts: int = 3
    call_backoff_base_ms: int = 500
    call_backoff_max_ms: int = 4000
    unknown_poll_interval_ms: int = 2000
    unknown_poll_max_interval_ms: int = 10000
    unknown_deadline_ms: int = 60000
    cancel_max_attempts: int = 6
    cancel_backoff_base_ms: int = 1000
    cancel_backoff_max_ms: int = 10000
    backoff_jitter: float = 0.2

    # Предохранитель (circuit breaker) на каждого поставщика: retry-policy.md §11.
    circuit_breaker_enabled: bool = True
    #: Сколько неудач подряд (таймаут, обрыв, 5xx) размыкают предохранитель.
    circuit_failure_threshold: int = 5
    #: Охлаждение до пробного вызова, миллисекунды.
    circuit_reset_timeout_ms: int = 30000

    # API оркестратора (ORCH-16).
    api_host: str = "0.0.0.0"
    api_port: int = 8000

    #: Разрешённые источники CORS через запятую (web-фронтенд). Пусто — CORS
    #: выключен: мобильному приложению он не нужен, а браузер без него не пустит.
    cors_allow_origins: str = ""

    # Фоновый воркер (ORCH-15): как часто искать заказы, сколько брать за раз,
    # сколько заказов вести параллельно и на какой срок брать аренду.
    worker_poll_interval_ms: int = 1000
    worker_batch_size: int = 10
    worker_concurrency: int = 4
    worker_lease_seconds: int = 30
    #: Имя воркера в аренде; пусто — соберём из имени хоста и pid.
    worker_id: str = ""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def worker_name(self) -> str:
        """Имя воркера для аренды: из настроек или hostname-pid-метка запуска.

        Метка своя у каждого запуска процесса, поэтому перезапущенный воркер —
        это другой владелец аренды, даже в том же контейнере с тем же pid.
        """
        return self.worker_id or f"{socket.gethostname()}-{os.getpid()}-{_PROCESS_TOKEN}"

    def listen_port(self) -> int:
        """Порт API: `PORT` платформы важнее локального `API_PORT`.

        Railway и подобные хостинги сами назначают порт и ждут, что сервис
        слушает именно его; локально и в Compose `PORT` не задан.
        """
        platform_port = os.getenv("PORT")
        return int(platform_port) if platform_port else self.api_port

    def cors_origins(self) -> list[str]:
        """Источники CORS из `CORS_ALLOW_ORIGINS` (список через запятую)."""
        return [origin.strip() for origin in self.cors_allow_origins.split(",") if origin.strip()]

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

    def supplier_urls(self) -> dict[Supplier, str]:
        """Адрес каждого из четырёх поставщиков."""
        return {
            Supplier.AIRLINE: self.supplier_airline_url,
            Supplier.HOTEL: self.supplier_hotel_url,
            Supplier.INSURANCE: self.supplier_insurance_url,
            Supplier.TRANSFER: self.supplier_transfer_url,
        }

    def retry_settings(self) -> RetrySettings:
        """Политика повторов из настроек (миллисекунды переводятся в секунды)."""
        jitter = self.backoff_jitter
        return RetrySettings(
            connect_timeout=self.supplier_connect_timeout_ms / 1000,
            read_timeout=self.supplier_read_timeout_ms / 1000,
            call=RetryPolicy(
                max_attempts=self.call_max_attempts,
                base_delay=self.call_backoff_base_ms / 1000,
                max_delay=self.call_backoff_max_ms / 1000,
                jitter=jitter,
            ),
            unknown_poll=RetryPolicy(
                max_attempts=None,
                base_delay=self.unknown_poll_interval_ms / 1000,
                max_delay=self.unknown_poll_max_interval_ms / 1000,
                jitter=jitter,
            ),
            unknown_deadline=timedelta(milliseconds=self.unknown_deadline_ms),
            cancel=RetryPolicy(
                max_attempts=self.cancel_max_attempts,
                base_delay=self.cancel_backoff_base_ms / 1000,
                max_delay=self.cancel_backoff_max_ms / 1000,
                jitter=jitter,
            ),
        )


@lru_cache
def get_settings() -> Settings:
    """Настройки процесса. Кешируются, чтобы `.env` читался один раз."""
    return Settings()
