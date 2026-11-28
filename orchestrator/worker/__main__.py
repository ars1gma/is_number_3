"""Запуск воркера: `python -m orchestrator.worker`.

Процесс поднимает настройки, клиентов поставщиков, `SagaExecutor` и крутит цикл
восстановления до SIGINT/SIGTERM. Остановка — graceful: текущая пачка
дорабатывается, новые заказы не берутся.
"""

from __future__ import annotations

import asyncio
import logging
import signal

from orchestrator.config import get_settings
from orchestrator.database import dispose_engine, get_session_factory
from orchestrator.suppliers import build_supplier_clients
from orchestrator.worker import RecoveryWorker


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def _install_signal_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for signal_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, signal_name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - Windows
            signal.signal(sig, lambda *_: stop.set())


async def main() -> None:
    _setup_logging()
    settings = get_settings()
    session_factory = get_session_factory()
    clients = build_supplier_clients(settings)
    worker = RecoveryWorker.from_settings(
        session_factory=session_factory, settings=settings, clients=clients
    )
    stop = asyncio.Event()
    _install_signal_handlers(stop)

    logging.getLogger("orchestrator.worker").info(
        "worker started",
        extra={"service": "worker", "worker_id": worker.worker_id},
    )
    try:
        await worker.run_forever(stop_event=stop)
    finally:
        await asyncio.gather(*(client.aclose() for client in clients.values()))
        await dispose_engine()
        logging.getLogger("orchestrator.worker").info(
            "worker stopped", extra={"service": "worker", "worker_id": worker.worker_id}
        )


if __name__ == "__main__":
    asyncio.run(main())
