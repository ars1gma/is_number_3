"""Исполнитель Saga: выполняет решения домена и пишет результат в БД.

Публичный интерфейс: `SagaExecutor` (обработка одного заказа) и `SagaResult`
(чем прогон закончился). Решения о переходах принимает `decide()` из
`orchestrator.domain`, а модуль только исполняет их: `RESERVE`, `CONFIRM`,
`MARK_UNKNOWN`, `RESOLVE_UNKNOWN`, `START_COMPENSATION`, `SKIP_PLANNED`,
`CANCEL`, `FINISH`.
"""

from orchestrator.executor.saga import SagaExecutor, SagaResult
from orchestrator.executor.state import StepView, steps_view, to_order_state
from orchestrator.executor.steps import LeaseLost, StepExecutor

__all__ = [
    "LeaseLost",
    "SagaExecutor",
    "SagaResult",
    "StepExecutor",
    "StepView",
    "steps_view",
    "to_order_state",
]
