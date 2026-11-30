"""Доменное ядро оркестратора: статусы, модели, переходы и функция decide().

Модуль не зависит от инфраструктуры: здесь нет обращений к БД, HTTP и часам.
Источник правды для правил — contracts/statuses.md.

Публичный интерфейс: `decide()` возвращает `Decision` для runner'а; `OrderState`
и `StepState` — неизменяемый снимок состояния; `ensure_*` проверяют переходы.
"""

from orchestrator.domain.decision import Action, Decision, decide
from orchestrator.domain.models import InvalidStateError, OrderState, StepState
from orchestrator.domain.order_request import (
    HotelRequest,
    InsuranceRequest,
    OrderRequest,
    ReturnTrip,
    TransferRequest,
    Traveler,
)
from orchestrator.domain.statuses import (
    TERMINAL_ORDER_STATUSES,
    TERMINAL_STEP_STATUSES,
    OrderStatus,
    PendingOperation,
    StepStatus,
    Supplier,
)
from orchestrator.domain.transitions import (
    ORDER_TRANSITIONS,
    STEP_TRANSITIONS,
    InvalidTransitionError,
    can_transition_order,
    can_transition_step,
    ensure_order_transition,
    ensure_step_transition,
)

__all__ = [
    "ORDER_TRANSITIONS",
    "STEP_TRANSITIONS",
    "TERMINAL_ORDER_STATUSES",
    "TERMINAL_STEP_STATUSES",
    "Action",
    "Decision",
    "HotelRequest",
    "InsuranceRequest",
    "InvalidStateError",
    "InvalidTransitionError",
    "OrderRequest",
    "OrderState",
    "OrderStatus",
    "PendingOperation",
    "ReturnTrip",
    "StepState",
    "StepStatus",
    "Supplier",
    "TransferRequest",
    "Traveler",
    "can_transition_order",
    "can_transition_step",
    "decide",
    "ensure_order_transition",
    "ensure_step_transition",
]
