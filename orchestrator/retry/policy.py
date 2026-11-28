"""Параметры повторов и формула паузы (retry-policy.md, разделы 3–6).

Все времена хранятся в секундах (float), как их ждёт asyncio.sleep.
"""

from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True)
class RetryPolicy:
    """Сколько раз повторять и сколько ждать между попытками.

    Пауза перед попыткой n (n >= 2):
        min(base_delay * 2^(n-2), max_delay) * случайный множитель [1-jitter, 1+jitter]
    """

    #: Максимум попыток, включая первую. None — без ограничения (опрос getStatus до дедлайна).
    max_attempts: int | None
    base_delay: float
    max_delay: float
    jitter: float = 0.2

    def __post_init__(self) -> None:
        if self.max_attempts is not None and self.max_attempts < 1:
            raise ValueError("max_attempts должен быть не меньше 1")
        if self.base_delay < 0 or self.max_delay < self.base_delay:
            raise ValueError("нужно 0 <= base_delay <= max_delay")
        if not 0 <= self.jitter < 1:
            raise ValueError("jitter должен быть в диапазоне [0, 1)")

    def has_attempt(self, attempt: int) -> bool:
        """Можно ли сделать попытку с этим номером (нумерация с 1)."""
        return self.max_attempts is None or attempt <= self.max_attempts

    def delay_before(self, attempt: int, rand: float) -> float:
        """Пауза в секундах перед попыткой attempt.

        Args:
            attempt: номер попытки, начиная с 2 (перед первой паузы нет).
            rand: случайное число из [0, 1); передаётся снаружи, чтобы
                функцию можно было проверить без случайности.
        """
        if attempt < 2:
            raise ValueError("пауза бывает только перед второй и следующими попытками")
        raw = min(self.base_delay * 2 ** (attempt - 2), self.max_delay)
        factor = 1 - self.jitter + 2 * self.jitter * rand
        return raw * factor


@dataclass(frozen=True)
class RetrySettings:
    """Все параметры политики вместе: то, что executor получает из конфигурации."""

    connect_timeout: float
    read_timeout: float
    #: Повторы reserve и confirm.
    call: RetryPolicy
    #: Опрос getStatus для шага в UNKNOWN (без ограничения попыток, до дедлайна).
    unknown_poll: RetryPolicy
    unknown_deadline: timedelta
    #: Повторы cancel.
    cancel: RetryPolicy
