"""Цикл обработки одного заказа: `decide()` → действия → снова `decide()`.

Модуль исполняет решения домена и не принимает собственных решений о переходах.
Порядок работы: снимок состояния из БД, решение `decide()`, выполнение действий
(параллельно по поставщикам), барьер — после действий состояние читается заново,
и цикл повторяется до `DONE`.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.config import Settings
from orchestrator.domain.decision import Action, decide
from orchestrator.domain.models import InvalidStateError
from orchestrator.domain.statuses import OrderStatus, StepStatus, Supplier
from orchestrator.executor.state import StepView, steps_view, to_order_state
from orchestrator.executor.steps import StepExecutor
from orchestrator.models.order import Order
from orchestrator.repositories import EventRepository, OrderRepository
from orchestrator.repositories.common import UNSET
from orchestrator.retry.policy import RetrySettings
from orchestrator.suppliers.factory import build_supplier_clients
from orchestrator.suppliers.models import SupplierOperation

OP = SupplierOperation

logger = logging.getLogger("orchestrator.executor.saga")

#: Действие decide() → операция контракта поставщика.
_STEP_ACTIONS = {Action.RESERVE: OP.RESERVE, Action.CONFIRM: OP.CONFIRM, Action.CANCEL: OP.CANCEL}


@dataclass(frozen=True)
class SagaResult:
    """Чем закончился прогон одного заказа."""

    order_id: uuid.UUID
    #: Итоговый статус заказа, если дошли до DONE.
    status: OrderStatus | None = None
    iterations: int = 0
    finished: bool = False
    lease_lost: bool = False
    invalid_state: bool = False
    missing: bool = False
    iteration_limit: bool = False


class SagaExecutor:
    """Исполняет Saga одного заказа до терминального статуса."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        clients: dict[Supplier, Any],
        retry: RetrySettings,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        rand: Callable[[], float] = random.random,
        step_executor: StepExecutor | None = None,
        max_iterations: int = 100,
        lease_seconds: int = 30,
    ) -> None:
        self._session_factory = session_factory
        self._clients = clients
        self._retry = retry
        self._now = now
        self._sleep = sleep
        self._rand = rand
        self._max_iterations = max_iterations
        self._lease_seconds = lease_seconds
        self._steps = step_executor or StepExecutor(
            session_factory=session_factory,
            clients=clients,
            settings=retry,
            now=now,
            sleep=sleep,
            rand=rand,
        )

    @classmethod
    def from_settings(
        cls,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        clients: dict[Supplier, Any] | None = None,
        **kwargs: Any,
    ) -> SagaExecutor:
        """Сборка для рабочего запуска: клиенты и политика берутся из настроек."""
        return cls(
            session_factory=session_factory,
            clients=clients if clients is not None else build_supplier_clients(settings),
            retry=settings.retry_settings(),
            **kwargs,
        )

    async def run_order(self, order_id: uuid.UUID, *, worker_id: str) -> SagaResult:
        """Ведёт заказ до `DONE`. Пишет только владелец действующей аренды."""
        for iteration in range(1, self._max_iterations + 1):
            order = await self._load(order_id)
            if order is None:
                return SagaResult(order_id, iterations=iteration, missing=True)

            try:
                state = to_order_state(order)
            except InvalidStateError as error:
                await self._force_manual(order_id, worker_id, str(error))
                return SagaResult(order_id, iterations=iteration, invalid_state=True)

            views = steps_view(order)
            decision = decide(state, now=self._now(), unknown_deadline=self._retry.unknown_deadline)

            if decision.action is Action.DONE:
                return SagaResult(
                    order_id, status=state.status, iterations=iteration, finished=True
                )

            if decision.action is Action.FINISH and decision.order_status is not None:
                ok = await self._set_order_status(order_id, worker_id, decision.order_status)
                if ok and state.status is OrderStatus.COMPENSATING:
                    # Отмена всех шагов закончилась: заказ ушёл в CANCELLED
                    # или в MANUAL_INTERVENTION (если отменить не удалось).
                    logger.info(
                        "compensation finished",
                        extra={
                            "order_id": str(order_id),
                            "worker_id": worker_id,
                            "result": decision.order_status.value,
                        },
                    )
            elif decision.action is Action.START_COMPENSATION:
                ok = await self._set_order_status(
                    order_id, worker_id, OrderStatus.COMPENSATING, failure_reason=decision.reason
                )
                if ok:
                    logger.warning(
                        "compensation started",
                        extra={
                            "order_id": str(order_id),
                            "worker_id": worker_id,
                            "result": decision.reason or "COMPENSATION",
                        },
                    )
            elif decision.action is Action.MARK_UNKNOWN:
                ok = await self._run_local(order_id, decision, views, worker_id, mark_unknown=True)
            elif decision.action is Action.SKIP_PLANNED:
                ok = await self._run_local(order_id, decision, views, worker_id, mark_unknown=False)
            elif decision.action is Action.RESOLVE_UNKNOWN:
                ok, repeated = await self._poll_unknown(
                    order_id, decision, views, worker_id, order.payload or {}
                )
                if ok:
                    await self._renew(order_id, worker_id)
                    if not repeated:
                        await self._sleep(self._retry.unknown_poll.base_delay)
                    continue
            elif decision.action in _STEP_ACTIONS:
                ok = await self._run_operation(
                    order_id,
                    decision,
                    views,
                    worker_id,
                    order.payload or {},
                    _STEP_ACTIONS[decision.action],
                )
            else:  # pragma: no cover - домен других действий не возвращает
                return SagaResult(order_id, iterations=iteration, invalid_state=True)

            if not ok:
                await self._write_lease_lost(order_id, worker_id)
                return SagaResult(order_id, iterations=iteration, lease_lost=True)
            await self._renew(order_id, worker_id)

        return SagaResult(order_id, iterations=self._max_iterations, iteration_limit=True)

    # --- действия ---

    async def _run_operation(
        self,
        order_id: uuid.UUID,
        decision: Any,
        views: dict[Supplier, StepView],
        worker_id: str,
        order_payload: dict[str, Any],
        operation: SupplierOperation,
    ) -> bool:
        """Параллельно выполняет операцию по всем шагам решения (барьер — снаружи)."""
        results = await asyncio.gather(
            *(
                self._steps.run(
                    order_id=order_id,
                    step=views[supplier],
                    operation=operation,
                    worker_id=worker_id,
                    order_payload=order_payload,
                )
                for supplier in decision.suppliers
            )
        )
        return all(results)

    async def _poll_unknown(
        self,
        order_id: uuid.UUID,
        decision: Any,
        views: dict[Supplier, StepView],
        worker_id: str,
        order_payload: dict[str, Any],
    ) -> tuple[bool, bool]:
        """Опрашивает `getStatus`. Возвращает `(аренда на месте, была ли работа)`."""
        outcomes = await asyncio.gather(
            *(
                self._steps.poll_status(
                    order_id=order_id, step=views[supplier], worker_id=worker_id
                )
                for supplier in decision.suppliers
            )
        )
        if not all(outcome.ok for outcome in outcomes):
            return False, False

        # У поставщика записи нет: повторяем операцию сразу, не дожидаясь цикла.
        repeated = False
        for supplier, outcome in zip(decision.suppliers, outcomes, strict=True):
            if outcome.repeat is None:
                continue
            repeated = True
            refreshed = replace(views[supplier], status=StepStatus.UNKNOWN)
            if not await self._steps.run(
                order_id=order_id,
                step=refreshed,
                operation=outcome.repeat,
                worker_id=worker_id,
                order_payload=order_payload,
            ):
                return False, repeated
        return True, repeated

    async def _run_local(
        self,
        order_id: uuid.UUID,
        decision: Any,
        views: dict[Supplier, StepView],
        worker_id: str,
        *,
        mark_unknown: bool,
    ) -> bool:
        """Действия без вызова поставщика: пометить UNKNOWN или пропустить PLANNED."""
        results = []
        for supplier in decision.suppliers:
            step = views[supplier]
            if mark_unknown:
                results.append(
                    await self._steps.mark_unknown(
                        order_id=order_id, step=step, worker_id=worker_id
                    )
                )
            else:
                results.append(
                    await self._steps.skip_planned(
                        order_id=order_id, step=step, worker_id=worker_id
                    )
                )
        return all(results)

    # --- БД ---

    async def _load(self, order_id: uuid.UUID) -> Order | None:
        async with self._session_factory() as session:
            return await OrderRepository(session).get_by_id(order_id)

    async def _set_order_status(
        self,
        order_id: uuid.UUID,
        worker_id: str,
        status: OrderStatus,
        *,
        failure_reason: Any = UNSET,
    ) -> bool:
        async with self._session_factory() as session, session.begin():
            return await OrderRepository(session).set_status(
                order_id,
                worker_id=worker_id,
                status=status.value,
                failure_reason=failure_reason,
            )

    async def _write_lease_lost(self, order_id: uuid.UUID, worker_id: str) -> None:
        """Запись не прошла: аренда у другого воркера. Фиксируем это в журнале."""
        logger.warning(
            "lease lost",
            extra={
                "order_id": str(order_id),
                "worker_id": worker_id,
                "operation": "write",
                "result": "lease_lost",
            },
        )
        async with self._session_factory() as session, session.begin():
            await EventRepository(session).log(
                "LEASE_LOST",
                order_id=order_id,
                data={"workerId": worker_id},
            )

    async def _force_manual(self, order_id: uuid.UUID, worker_id: str, error: str) -> bool:
        """Данные противоречат контракту: дальше только человек (retry-policy §5)."""
        async with self._session_factory() as session, session.begin():
            return await OrderRepository(session).set_status(
                order_id,
                worker_id=worker_id,
                status=OrderStatus.MANUAL_INTERVENTION.value,
                event_type="ANOMALY_INVALID_STATE",
                event_data={"error": error},
            )

    async def _renew(self, order_id: uuid.UUID, worker_id: str) -> None:
        """Heartbeat: продлевает аренду, пока идёт обработка (результат не важен)."""
        started = time.monotonic()
        async with self._session_factory() as session, session.begin():
            renewed = await OrderRepository(session).renew_lease(
                order_id, worker_id=worker_id, lease_seconds=self._lease_seconds
            )
        if renewed:
            logger.info(
                "lease renewed",
                extra={
                    "order_id": str(order_id),
                    "worker_id": worker_id,
                    "operation": "renew_lease",
                    "result": "renewed",
                    "duration_ms": round((time.monotonic() - started) * 1000),
                },
            )


__all__ = ["SagaExecutor", "SagaResult"]
