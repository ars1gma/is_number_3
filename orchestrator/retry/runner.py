"""call_with_retries(): повторяет операцию по политике (retry-policy.md, разделы 4 и 6).

Механизм не знает, что именно он повторяет. Операция — это асинхронная
функция, которая получает номер попытки и возвращает результат с полем
category. Повторяются только TEMPORARY_ERROR и AMBIGUOUS; остальные
категории возвращаются сразу.

Чего механизм не делает (это зона executor'а):
- не пишет в БД: запись намерения и attempts += 1 делает сама операция,
  ей для этого передаётся номер попытки;
- не переводит шаг в UNKNOWN: он только сообщает, что попытки исчерпаны;
- не придумывает ключ идемпотентности: операция повторяется как есть.
"""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from orchestrator.retry.outcome import RETRYABLE, CallCategory
from orchestrator.retry.policy import RetryPolicy


class HasCategory(Protocol):
    """Любой результат вызова, у которого есть категория."""

    @property
    def category(self) -> CallCategory: ...


@dataclass(frozen=True)
class RetryResult[T]:
    """Итог серии попыток."""

    #: Результат последней попытки.
    outcome: T
    #: Сколько попыток сделано.
    attempts: int
    #: True, если все попытки потрачены, а результат так и остался неясным
    #: (последняя категория — TEMPORARY_ERROR или AMBIGUOUS).
    exhausted: bool


async def call_with_retries[T: HasCategory](
    operation: Callable[[int], Awaitable[T]],
    policy: RetryPolicy,
    *,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    rand: Callable[[], float] = random.random,
    on_retry: Callable[[int, float, T], Awaitable[object]] | None = None,
) -> RetryResult[T]:
    """Выполняет operation и повторяет её, пока результат неясен и есть попытки.

    Args:
        operation: асинхронная функция, получает номер попытки (с 1).
        policy: сколько попыток и какие паузы; число попыток должно быть
            конечным (опрос getStatus до дедлайна делается отдельно).
        sleep: функция ожидания; в тестах подменяется, чтобы не ждать.
        rand: источник случайности для jitter; в тестах подменяется.
        on_retry: вызывается перед паузой с (номер следующей попытки, пауза,
            результат неудачной попытки) — например, чтобы записать в БД
            событие STEP_CALL_FAILED и next_attempt_at.
    """
    if policy.max_attempts is None:
        raise ValueError("call_with_retries нужна политика с конечным числом попыток")

    attempt = 1
    while True:
        outcome = await operation(attempt)
        if outcome.category not in RETRYABLE:
            return RetryResult(outcome=outcome, attempts=attempt, exhausted=False)
        if not policy.has_attempt(attempt + 1):
            return RetryResult(outcome=outcome, attempts=attempt, exhausted=True)

        delay = policy.delay_before(attempt + 1, rand())
        if on_retry is not None:
            await on_retry(attempt + 1, delay, outcome)
        await sleep(delay)
        attempt += 1
