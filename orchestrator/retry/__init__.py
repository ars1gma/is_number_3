"""Общий механизм повторов вызовов поставщиков (contracts/retry-policy.md).

Модуль ничего не знает про HTTP и БД: он получает операцию, которая
возвращает результат с категорией, и повторяет её по политике.
"""

from orchestrator.retry.outcome import RETRYABLE, CallCategory
from orchestrator.retry.policy import RetryPolicy, RetrySettings

__all__ = ["RETRYABLE", "CallCategory", "RetryPolicy", "RetrySettings"]
