"""Предохранитель (circuit breaker) для вызовов одного поставщика.

Зачем: если поставщик лежит долго, каждый новый заказ заново проходит все
таймауты и ретраи, а мы ещё и долбим упавший сервер. Предохранитель помнит
историю вызовов поставщика между заказами и после серии неудач перестаёт
звонить ему на время охлаждения.

Состояния (термины из электрики: CLOSED — цепь замкнута, ток идёт):

    CLOSED     звоним как обычно и считаем неудачи подряд;
    OPEN       неудач подряд >= порога: не звоним вообще, пока идёт охлаждение;
    HALF_OPEN  охлаждение прошло: пропускаем ОДИН пробный вызов —
               успех → CLOSED, неудача → снова OPEN.

Неудача — только TEMPORARY_ERROR и AMBIGUOUS (поставщик не ответил или упал).
Отказ «нет мест», постоянная ошибка и любой осмысленный ответ — это ответ
живого сервера: они замыкают предохранитель и сбрасывают счётчик.

Экземпляр — один на поставщика и живёт всё время процесса воркера: так падение
гостиницы не блокирует авиакомпанию. Состояние в памяти процесса; у каждого
воркера своё — для нескольких воркеров этого достаточно, каждый узнаёт о
падении сам за `failure_threshold` неудач.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import StrEnum

from orchestrator.retry.outcome import RETRYABLE, CallCategory


class BreakerState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreaker:
    """Предохранитель одного поставщика."""

    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        reset_timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        Args:
            failure_threshold: сколько неудач подряд размыкают предохранитель.
            reset_timeout: охлаждение в секундах до пробного вызова.
            clock: источник времени (монотонные секунды); в тестах подменяется.
        """
        if failure_threshold < 1:
            raise ValueError("failure_threshold должен быть не меньше 1")
        if reset_timeout < 0:
            raise ValueError("reset_timeout не может быть отрицательным")
        self._threshold = failure_threshold
        self._reset_timeout = reset_timeout
        self._clock = clock
        self._state = BreakerState.CLOSED
        self._failures = 0
        self._opened_at: float | None = None
        self._probe_in_flight = False

    @property
    def state(self) -> BreakerState:
        """Текущее состояние с учётом истёкшего охлаждения (без побочных эффектов)."""
        if self._state is BreakerState.OPEN and self._cooled_down():
            return BreakerState.HALF_OPEN
        return self._state

    @property
    def failures(self) -> int:
        return self._failures

    def allow(self) -> bool:
        """Можно ли звонить поставщику прямо сейчас (спрашивать ПЕРЕД вызовом)."""
        if self._state is BreakerState.CLOSED:
            return True
        if self._state is BreakerState.OPEN:
            if not self._cooled_down():
                return False
            self._state = BreakerState.HALF_OPEN
        # HALF_OPEN: пропускаем ровно один пробный вызов, остальные ждут его итога.
        if self._probe_in_flight:
            return False
        self._probe_in_flight = True
        return True

    def record(self, category: CallCategory) -> None:
        """Сообщить итог вызова, разрешённого через `allow()` (ПОСЛЕ вызова)."""
        self._probe_in_flight = False
        if category in RETRYABLE:
            self._failures += 1
            if self._state is BreakerState.HALF_OPEN or self._failures >= self._threshold:
                self._open()
            return
        # Поставщик ответил по существу — он жив.
        self._state = BreakerState.CLOSED
        self._failures = 0
        self._opened_at = None

    def _open(self) -> None:
        self._state = BreakerState.OPEN
        self._opened_at = self._clock()

    def _cooled_down(self) -> bool:
        return self._opened_at is not None and (
            self._clock() - self._opened_at >= self._reset_timeout
        )


__all__ = ["BreakerState", "CircuitBreaker"]
