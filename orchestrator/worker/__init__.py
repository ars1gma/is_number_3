"""Фоновый воркер восстановления заказов (ORCH-15).

Публичный интерфейс: `RecoveryWorker` (цикл захвата и обработки) и
`WorkerCycle` (итог одного цикла). Запуск: `python -m orchestrator.worker`.
"""

from orchestrator.worker.worker import RecoveryWorker, WorkerCycle

__all__ = ["RecoveryWorker", "WorkerCycle"]
