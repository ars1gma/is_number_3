"""Исполнение одной операции шага: намерение → вызов → результат.

Каждый вызов поставщика проходит ритуал write-ahead из `docs/architecture.md`:
сначала в БД фиксируется намерение (TX1), затем идёт HTTP-вызов (вне
транзакции), затем результат (TX2). Вызовы поставщика никогда не выполняются
внутри открытой транзакции.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.domain.statuses import PendingOperation, StepStatus, Supplier
from orchestrator.executor.state import (
    IN_FLIGHT,
    STARTED_EVENTS,
    StepPlan,
    StepView,
    plan_after_call,
    plan_after_status,
    repeat_operation,
)
from orchestrator.repositories import StepRepository
from orchestrator.repositories.common import is_unset
from orchestrator.retry.policy import RetrySettings
from orchestrator.retry.runner import call_with_retries
from orchestrator.suppliers.http import CIRCUIT_OPEN
from orchestrator.suppliers.models import CallResult, SupplierOperation

OP = SupplierOperation

#: Причина отказа шага, когда поставщик недоступен по предохранителю.
SUPPLIER_UNAVAILABLE = "SUPPLIER_UNAVAILABLE"

logger = logging.getLogger("orchestrator.executor")


class LeaseLost(RuntimeError):
    """Запись не прошла: заказ больше не принадлежит этому воркеру."""


@dataclass(frozen=True)
class PollOutcome:
    """Чем законилась попытка выяснить состояние шага в UNKNOWN."""

    #: Запись прошла (аренда на месте).
    ok: bool
    #: Операцию нужно повторить: у поставщика записи по ключу нет (`NOT_FOUND`).
    repeat: SupplierOperation | None = None


class StepExecutor:
    """Выполняет операции шага и записывает их исход."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        clients: dict[Supplier, Any],
        settings: RetrySettings,
        now: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self._session_factory = session_factory
        self._clients = clients
        self._settings = settings
        self._now = now
        self._sleep = sleep
        self._rand = rand

    # --- операции контракта ---

    async def run(
        self,
        *,
        order_id: uuid.UUID,
        step: StepView,
        operation: SupplierOperation,
        worker_id: str,
        order_payload: dict[str, Any],
    ) -> bool:
        """Одна операция шага с повторами по политике. `False` — потеряна аренда."""
        policy = self._settings.cancel if operation is OP.CANCEL else self._settings.call

        # Отмена уже идёт (шаг в CANCELLING) и попытки в БД исчерпаны:
        # больше не зовём поставщика — нужен человек.
        if (
            operation is OP.CANCEL
            and step.status is StepStatus.CANCELLING
            and step.attempts >= policy.max_attempts
        ):
            return await self._write(
                order_id,
                step.id,
                status=StepStatus.CANCEL_FAILED,
                expected=step.status,
                worker_id=worker_id,
                event_type="STEP_CANCEL_FAILED",
                event_data={"reason": "ATTEMPTS_EXHAUSTED"},
                last_error="ATTEMPTS_EXHAUSTED",
            )

        expected = step.status

        # Смена операции (RESERVE → CONFIRM → CANCEL) сбрасывает счётчик попыток.
        new_operation = step.status is not IN_FLIGHT[operation]
        # Ушёл ли к поставщику хоть один запрос этой серии (или все отбил предохранитель).
        sent_any = False

        async def attempt(number: int) -> CallResult:
            nonlocal expected, sent_any
            started = await self._write(
                order_id,
                step.id,
                status=IN_FLIGHT[operation],
                expected=expected,
                worker_id=worker_id,
                event_type=STARTED_EVENTS[operation],
                event_data={"attempt": number},
                **({"attempts": 1} if number == 1 and new_operation else {"attempts_delta": 1}),
                next_attempt_at=None,
                last_error=None,
            )
            if not started:
                raise LeaseLost(str(order_id))
            expected = IN_FLIGHT[operation]
            outcome = await self._call(step, operation, order_id, order_payload)
            if outcome.error_code != CIRCUIT_OPEN:
                sent_any = True
            return outcome

        async def on_retry(number: int, delay: float, outcome: CallResult) -> None:
            await self._write(
                order_id,
                step.id,
                status=IN_FLIGHT[operation],
                expected=IN_FLIGHT[operation],
                worker_id=worker_id,
                event_type="STEP_CALL_FAILED",
                event_data={"attempt": number - 1, "error": outcome.error_code},
                next_attempt_at=self._now() + timedelta(seconds=delay),
                last_error=outcome.error_code,
            )
            logger.warning(
                "supplier call retry scheduled",
                extra={
                    "order_id": str(order_id),
                    "step_id": str(step.id),
                    "supplier": str(step.supplier),
                    "operation": str(operation),
                    "result": _outcome_name(outcome),
                    "attempt": number,
                    "delay_ms": round(delay * 1000),
                },
            )

        started = time.monotonic()
        try:
            result = await call_with_retries(
                attempt, policy, sleep=self._sleep, rand=self._rand, on_retry=on_retry
            )
        except LeaseLost:
            return False
        self._log_call(
            order_id,
            step,
            operation,
            result.outcome,
            time.monotonic() - started,
            attempts=result.attempts,
        )

        if operation is OP.RESERVE and result.exhausted and not sent_any:
            # Предохранитель поставщика разомкнут, и ни один reserve этой серии не
            # ушёл: брони у поставщика гарантированно нет (серия reserve начинается
            # только с PLANNED или после getStatus = NOT_FOUND). Ждать дедлайн
            # UNKNOWN незачем — это отказ, заказ сразу уходит в компенсацию.
            plan = StepPlan(
                StepStatus.REJECTED,
                "STEP_REJECTED",
                {"reason": SUPPLIER_UNAVAILABLE},
                reject_reason=SUPPLIER_UNAVAILABLE,
            )
        else:
            plan = plan_after_call(operation=operation, result=result.outcome, now=self._now())
        if plan is None:
            # Статус не меняем: например, поставщик ещё держит бронь при отмене.
            return True
        return await self._apply(
            order_id,
            step.id,
            plan,
            expected=IN_FLIGHT[operation],
            worker_id=worker_id,
            known_reservation_id=step.reservation_id,
        )

    async def poll_status(
        self, *, order_id: uuid.UUID, step: StepView, worker_id: str
    ) -> PollOutcome:
        """Одна попытка выяснить состояние шага в UNKNOWN через `getStatus`.

        Если у поставщика записи нет (`NOT_FOUND`), возвращаем операцию для
        повтора: статус выставит сама повторная операция (`UNKNOWN → RESERVING`
        или `UNKNOWN → CONFIRMING`, как в контракте).
        """
        started = time.monotonic()
        result = await self._call(step, OP.GET_STATUS, order_id, {})
        self._log_call(order_id, step, OP.GET_STATUS, result, time.monotonic() - started)
        response = result.response
        if response is None:
            # Ответа нет или он непонятен: остаёмся в UNKNOWN до дедлайна.
            ok = await self._write(
                order_id,
                step.id,
                status=StepStatus.UNKNOWN,
                expected=StepStatus.UNKNOWN,
                worker_id=worker_id,
                last_error=result.error_code,
                next_attempt_at=self._now()
                + timedelta(seconds=self._settings.unknown_poll.base_delay),
            )
            return PollOutcome(ok=ok)

        plan = plan_after_status(pending_operation=step.pending_operation, response=response)
        if plan is None:
            return PollOutcome(ok=True, repeat=repeat_operation(step.pending_operation))

        ok = await self._apply(
            order_id,
            step.id,
            plan,
            expected=StepStatus.UNKNOWN,
            worker_id=worker_id,
            known_reservation_id=step.reservation_id,
        )
        return PollOutcome(ok=ok)

    async def mark_unknown(self, *, order_id: uuid.UUID, step: StepView, worker_id: str) -> bool:
        """Шаг найден в `RESERVING`/`CONFIRMING` (падение): исход вызова неизвестен."""
        pending = (
            PendingOperation.RESERVE
            if step.status is StepStatus.RESERVING
            else PendingOperation.CONFIRM
        )
        ok = await self._write(
            order_id,
            step.id,
            status=StepStatus.UNKNOWN,
            expected=step.status,
            worker_id=worker_id,
            event_type="STEP_UNKNOWN",
            event_data={"operation": pending.value, "reason": "FOUND_IN_FLIGHT"},
            pending_operation=pending.value,
            unknown_since=self._now(),
        )
        if ok:
            # Исход вызова поставщика неизвестен: заказ начнёт разбираться
            # через getStatus, а при неудаче — через компенсацию.
            logger.warning(
                "step marked unknown",
                extra={
                    "order_id": str(order_id),
                    "step_id": str(step.id),
                    "supplier": str(step.supplier),
                    "operation": str(pending.value).lower(),
                    "result": "unknown",
                },
            )
        return ok

    async def skip_planned(self, *, order_id: uuid.UUID, step: StepView, worker_id: str) -> bool:
        """Шаг в `PLANNED` при компенсации: поставщика не вызываем."""
        ok = await self._write(
            order_id,
            step.id,
            status=StepStatus.CANCELLED,
            expected=StepStatus.PLANNED,
            worker_id=worker_id,
            event_type="STEP_CANCELLED",
            event_data={"reason": "PLANNED_WITHOUT_CALL"},
        )
        if ok:
            logger.info(
                "planned step skipped in compensation",
                extra={
                    "order_id": str(order_id),
                    "step_id": str(step.id),
                    "supplier": str(step.supplier),
                    "operation": None,
                    "result": "skipped",
                },
            )
        return ok

    # --- внутреннее ---

    async def _call(
        self,
        step: StepView,
        operation: SupplierOperation,
        order_id: uuid.UUID,
        order_payload: dict[str, Any],
    ) -> CallResult:
        client = self._clients[step.supplier]
        if operation is OP.RESERVE:
            payload = step.payload or order_payload
            return await client.reserve(step.idempotency_key, str(order_id), payload)
        if operation is OP.CONFIRM:
            return await client.confirm(step.idempotency_key)
        if operation is OP.CANCEL:
            return await client.cancel(step.idempotency_key)
        return await client.get_status(step.idempotency_key)

    def _log_call(
        self,
        order_id: uuid.UUID,
        step: StepView,
        operation: SupplierOperation,
        result: CallResult,
        seconds: float,
        *,
        attempts: int | None = None,
    ) -> None:
        """Итог вызова поставщика: только служебные поля, без payload и PII."""
        fields: dict[str, Any] = {
            "order_id": str(order_id),
            "step_id": str(step.id),
            "supplier": str(step.supplier),
            "operation": str(operation),
            "result": _outcome_name(result),
            "duration_ms": round(seconds * 1000),
            "category": str(result.category),
            "http_status": result.http_status,
        }
        if attempts is not None:
            fields["attempts"] = attempts
        if result.error_code is None:
            logger.info("supplier operation finished", extra=fields)
        else:
            logger.warning("supplier operation failed", extra=fields)

    async def _apply(
        self,
        order_id: uuid.UUID,
        step_id: uuid.UUID,
        plan: StepPlan,
        *,
        expected: StepStatus,
        worker_id: str,
        known_reservation_id: str | None = None,
    ) -> bool:
        reservation_id = plan.reservation_id
        anomaly: dict[str, Any] | None = None
        if (
            not is_unset(reservation_id)
            and reservation_id is not None
            and known_reservation_id is not None
            and reservation_id != known_reservation_id
        ):
            # Поставщик выдал вторую бронь (режим DUPLICATE): держим первую,
            # но пишем аномалию, чтобы это было видно в журнале.
            anomaly = {"expected": known_reservation_id, "got": reservation_id}
            reservation_id = known_reservation_id

        ok = await self._write(
            order_id,
            step_id,
            status=plan.status,
            expected=expected,
            worker_id=worker_id,
            event_type=plan.event_type,
            event_data=plan.event_data,
            reservation_id=reservation_id,
            pending_operation=plan.pending_operation,
            unknown_since=plan.unknown_since,
            last_error=plan.last_error,
            reject_reason=plan.reject_reason,
            next_attempt_at=None,
        )
        if ok and anomaly is not None:
            await self._write(
                order_id,
                step_id,
                status=plan.status,
                expected=plan.status,
                worker_id=worker_id,
                event_type="ANOMALY_DUPLICATE_RESERVATION",
                event_data=anomaly,
            )
        return ok

    async def _write(
        self,
        order_id: uuid.UUID,
        step_id: uuid.UUID,
        *,
        status: StepStatus,
        expected: StepStatus | None,
        worker_id: str,
        event_type: str | None = None,
        event_data: dict[str, Any] | None = None,
        **fields: Any,
    ) -> bool:
        """Одна транзакция: статус шага и событие вместе."""
        async with self._session_factory() as session, session.begin():
            return await StepRepository(session).set_status(
                step_id,
                status=status.value,
                expected_status=expected.value if expected is not None else None,
                worker_id=worker_id,
                event_type=event_type,
                event_data=event_data,
                **fields,
            )


def _outcome_name(result: CallResult) -> str:
    """Короткий итог вызова для поля ``result``: код ошибки или категория."""
    return result.error_code or str(result.category)


__all__ = ["LeaseLost", "PollOutcome", "StepExecutor"]
