"""Фоновый воркер: забирает незавершённые заказы и ведёт их через SagaExecutor.

Воркер ничего не решает про переходы: он только находит заказы в статусах
`PENDING`/`COMPENSATING`, атомарно берёт их в аренду (`claim_orders`,
`FOR UPDATE SKIP LOCKED`) и передаёт в `SagaExecutor`. Поэтому падение и
перезапуск процесса не теряют заказы: недоделанный заказ снова попадёт в выборку.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.config import Settings
from orchestrator.domain.statuses import Supplier
from orchestrator.executor import SagaExecutor, SagaResult
from orchestrator.repositories import OrderRepository

logger = logging.getLogger("orchestrator.worker")


@dataclass(frozen=True)
class WorkerCycle:
    """Итог одного цикла: кого забрали и чем закончили."""

    claimed: tuple[uuid.UUID, ...] = ()
    finished: int = 0
    lease_lost: int = 0
    results: tuple[SagaResult, ...] = field(default=())


class RecoveryWorker:
    """Цикл восстановления незавершённых заказов."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        saga: SagaExecutor,
        worker_id: str,
        poll_interval: float,
        batch_size: int,
        lease_seconds: int = 30,
        concurrency: int = 1,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size должен быть не меньше 1")
        if concurrency < 1:
            raise ValueError("concurrency должен быть не меньше 1")
        self._session_factory = session_factory
        self._saga = saga
        self._worker_id = worker_id
        self._poll_interval = poll_interval
        self._batch_size = batch_size
        self._lease_seconds = lease_seconds
        self._concurrency = concurrency
        self._sleep = sleep
        self._stop: asyncio.Event | None = None

    @classmethod
    def from_settings(
        cls,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        saga: SagaExecutor | None = None,
        clients: dict[Supplier, object] | None = None,
        **kwargs: object,
    ) -> RecoveryWorker:
        """Сборка из настроек: клиенты, executor и параметры цикла."""
        if saga is None:
            saga = SagaExecutor.from_settings(
                session_factory=session_factory, settings=settings, clients=clients
            )
        return cls(
            session_factory=session_factory,
            saga=saga,
            worker_id=kwargs.pop("worker_id", settings.worker_name),  # type: ignore[arg-type]
            poll_interval=kwargs.pop(  # type: ignore[arg-type]
                "poll_interval", settings.worker_poll_interval_ms / 1000
            ),
            batch_size=kwargs.pop("batch_size", settings.worker_batch_size),  # type: ignore[arg-type]
            concurrency=kwargs.pop("concurrency", settings.worker_concurrency),  # type: ignore[arg-type]
            lease_seconds=kwargs.pop(  # type: ignore[arg-type]
                "lease_seconds", settings.worker_lease_seconds
            ),
            **kwargs,  # type: ignore[arg-type]
        )

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def poll_interval(self) -> float:
        return self._poll_interval

    @property
    def batch_size(self) -> int:
        return self._batch_size

    @property
    def concurrency(self) -> int:
        return self._concurrency

    @property
    def lease_seconds(self) -> int:
        return self._lease_seconds

    def request_stop(self) -> None:
        """Просьба остановиться: начатые заказы дорабатываются, новые не берутся."""
        if self._stop is None:
            self._stop = asyncio.Event()
        self._stop.set()

    async def run_once(self) -> WorkerCycle:
        """Один цикл: захват пачки и обработка до конца. Возвращает итог цикла.

        Удобно для тестов и разовых прогонов. Боевой цикл — `run_forever`: он не
        ждёт окончания пачки и берёт новые заказы, как только освобождается место.
        """
        claimed = await self._claim(self._batch_size)
        if not claimed:
            return WorkerCycle()
        self._log_claimed(claimed)

        semaphore = asyncio.Semaphore(self._concurrency)

        async def process(order_id: uuid.UUID) -> SagaResult:
            async with semaphore:
                return await self._process(order_id)

        results = tuple(await asyncio.gather(*(process(order_id) for order_id in claimed)))
        return WorkerCycle(
            claimed=tuple(claimed),
            finished=sum(1 for result in results if result.finished),
            lease_lost=sum(1 for result in results if result.lease_lost),
            results=results,
        )

    async def run_forever(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        max_cycles: int | None = None,
    ) -> None:
        """Непрерывный цикл до остановки. Остановка — graceful.

        Воркер не ждёт, пока доработает вся пачка: на каждом цикле он берёт
        столько новых заказов, сколько свободно мест (`concurrency`), и сразу
        запускает их. Поэтому один долгий заказ (например, ожидание дедлайна
        UNKNOWN у молчащего поставщика) не задерживает остальные. Заказов
        сверх свободных мест воркер не захватывает — их может взять другой.
        Новый цикл начинается через `poll_interval` или как только какой-то
        заказ завершился. При остановке начатые заказы дорабатываются.
        """
        # Уже запрошенная остановка не должна теряться при старте цикла.
        self._stop = stop_event if stop_event is not None else (self._stop or asyncio.Event())
        running: set[asyncio.Task[SagaResult]] = set()
        cycles = 0
        try:
            while not self._stop.is_set():
                free = self._concurrency - len(running)
                if free > 0:
                    claimed = await self._claim(min(self._batch_size, free))
                    if claimed:
                        self._log_claimed(claimed)
                        running.update(
                            asyncio.create_task(self._process(order_id)) for order_id in claimed
                        )
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                await self._wait_for_next_cycle(running)
        finally:
            if running:
                await asyncio.gather(*running, return_exceptions=True)
                self._reap(running)

    # --- внутреннее ---

    async def _claim(self, limit: int) -> list[uuid.UUID]:
        """Атомарный захват до `limit` заказов: два воркера не получат один заказ."""
        async with self._session_factory() as session, session.begin():
            return await OrderRepository(session).claim_orders(
                worker_id=self._worker_id,
                limit=limit,
                lease_seconds=self._lease_seconds,
            )

    async def _process(self, order_id: uuid.UUID) -> SagaResult:
        """Провести один заказ и отпустить аренду."""
        result = await self._saga.run_order(order_id, worker_id=self._worker_id)
        # Работа по заказу на этом цикле закончена: аренду отпускаем,
        # чтобы заказ мог взять другой воркер (или мы в следующем цикле).
        if not result.lease_lost and await self._release(order_id):
            logger.info(
                "lease released",
                extra={
                    "service": "worker",
                    "worker_id": self._worker_id,
                    "order_id": str(order_id),
                    "operation": "release_lease",
                    "result": "released",
                },
            )
        self._log_result(result)
        return result

    def _log_claimed(self, claimed: list[uuid.UUID]) -> None:
        logger.info(
            "orders claimed",
            extra={
                "service": "worker",
                "worker_id": self._worker_id,
                "orders": [str(order_id) for order_id in claimed],
                "count": len(claimed),
            },
        )
        for order_id in claimed:
            # Отдельная строка на заказ: по ней аренда видна в его истории.
            logger.info(
                "lease acquired",
                extra={
                    "service": "worker",
                    "worker_id": self._worker_id,
                    "order_id": str(order_id),
                    "operation": "claim_orders",
                    "result": "acquired",
                },
            )

    def _reap(self, running: set[asyncio.Task[SagaResult]]) -> None:
        """Убрать завершённые задачи; неожиданную ошибку — в лог, цикл продолжается.

        Заказ с упавшей задачей не теряется: его аренда истечёт, и он снова
        попадёт в выборку.
        """
        for task in [task for task in running if task.done()]:
            running.discard(task)
            if task.cancelled():
                continue
            error = task.exception()
            if error is not None:
                logger.error(
                    "order processing crashed",
                    extra={"service": "worker", "worker_id": self._worker_id},
                    exc_info=error,
                )

    async def _release(self, order_id: uuid.UUID) -> bool:
        async with self._session_factory() as session, session.begin():
            return await OrderRepository(session).release_lease(order_id, worker_id=self._worker_id)

    async def _wait_for_next_cycle(self, running: set[asyncio.Task[SagaResult]]) -> None:
        """Ждём интервал опроса, завершение любого заказа или остановку — что раньше."""
        assert self._stop is not None  # задаётся в run_forever
        stop_waiter = asyncio.create_task(self._stop.wait())
        try:
            await asyncio.wait(
                {stop_waiter, *running},
                timeout=self._poll_interval,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            stop_waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_waiter
        self._reap(running)

    def _log_result(self, result: SagaResult) -> None:
        if result.lease_lost:
            outcome = "lease_lost"
        elif result.invalid_state:
            outcome = "invalid_state"
        elif result.finished and result.status is not None:
            outcome = result.status.value
        else:
            outcome = "in_progress"
        fields = {
            "service": "worker",
            "worker_id": self._worker_id,
            "order_id": str(result.order_id),
            "operation": "run_order",
            "result": outcome,
            "status": result.status.value if result.status else None,
            "iterations": result.iterations,
            "finished": result.finished,
            "lease_lost": result.lease_lost,
            "invalid_state": result.invalid_state,
            "missing": result.missing,
            "iteration_limit": result.iteration_limit,
        }
        if result.lease_lost:
            logger.warning("lease lost, order skipped", extra=fields)
        elif result.invalid_state:
            logger.warning("invalid state, manual intervention", extra=fields)
        elif result.finished:
            logger.info("order finished", extra=fields)
        else:
            logger.info("order not finished yet", extra=fields)


__all__ = ["RecoveryWorker", "WorkerCycle"]
