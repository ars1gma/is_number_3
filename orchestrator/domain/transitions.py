"""Допустимые переходы статусов заказа и шага (contracts/statuses.md).

Любой переход, которого нет в таблицах, запрещён. Терминальные статусы
не имеют исходящих переходов, поэтому вернуть их в рабочие нельзя.
"""

from orchestrator.domain.statuses import OrderStatus, StepStatus


class InvalidTransitionError(ValueError):
    """Попытка перехода, которого нет в контракте."""


ORDER_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.PENDING: frozenset({OrderStatus.CONFIRMED, OrderStatus.COMPENSATING}),
    OrderStatus.COMPENSATING: frozenset({OrderStatus.CANCELLED, OrderStatus.MANUAL_INTERVENTION}),
    OrderStatus.CONFIRMED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
    OrderStatus.MANUAL_INTERVENTION: frozenset(),
}

STEP_TRANSITIONS: dict[StepStatus, frozenset[StepStatus]] = {
    StepStatus.PLANNED: frozenset(
        {
            StepStatus.RESERVING,  # начали работу
            StepStatus.CANCELLED,  # компенсация до начала, поставщика не вызываем
        }
    ),
    StepStatus.RESERVING: frozenset(
        {
            StepStatus.RESERVED,  # 200 RESERVED
            StepStatus.REJECTED,  # 200 REJECTED
            StepStatus.UNKNOWN,  # ретраи исчерпаны или найден после рестарта
            StepStatus.CANCELLED,  # 200 CANCELLED: по ключу уже стоит «надгробие»
        }
    ),
    StepStatus.RESERVED: frozenset(
        {
            StepStatus.CONFIRMING,  # все 4 шага RESERVED
            StepStatus.CANCELLING,  # заказ в компенсации
        }
    ),
    StepStatus.CONFIRMING: frozenset(
        {
            StepStatus.CONFIRMED,  # 200 CONFIRMED
            StepStatus.CANCELLED,  # 404/409: поставщик не подтвердил
            StepStatus.UNKNOWN,  # ретраи исчерпаны или найден после рестарта
        }
    ),
    StepStatus.CONFIRMED: frozenset(
        {
            StepStatus.CANCELLING,  # заказ в компенсации
        }
    ),
    StepStatus.UNKNOWN: frozenset(
        {
            StepStatus.RESERVED,  # getStatus = RESERVED (операция RESERVE)
            StepStatus.REJECTED,  # getStatus = REJECTED
            StepStatus.RESERVING,  # getStatus = NOT_FOUND, повтор reserve
            StepStatus.CONFIRMED,  # getStatus = CONFIRMED (операция CONFIRM)
            StepStatus.CONFIRMING,  # getStatus = RESERVED (операция CONFIRM)
            StepStatus.CANCELLED,  # getStatus = CANCELLED
            StepStatus.CANCELLING,  # дедлайн истёк или заказ в компенсации
        }
    ),
    StepStatus.CANCELLING: frozenset(
        {
            StepStatus.CANCELLED,  # 200 CANCELLED
            StepStatus.CANCEL_FAILED,  # ретраи отмены исчерпаны
        }
    ),
    StepStatus.REJECTED: frozenset(),
    StepStatus.CANCELLED: frozenset(),
    StepStatus.CANCEL_FAILED: frozenset(),
}


def can_transition_order(current: OrderStatus, new: OrderStatus) -> bool:
    """Разрешён ли переход заказа из current в new."""
    return new in ORDER_TRANSITIONS[current]


def can_transition_step(current: StepStatus, new: StepStatus) -> bool:
    """Разрешён ли переход шага из current в new."""
    return new in STEP_TRANSITIONS[current]


def ensure_order_transition(current: OrderStatus, new: OrderStatus) -> None:
    """Бросает InvalidTransitionError, если переход заказа запрещён."""
    if not can_transition_order(current, new):
        raise InvalidTransitionError(f"Заказ: переход {current} -> {new} запрещён")


def ensure_step_transition(current: StepStatus, new: StepStatus) -> None:
    """Бросает InvalidTransitionError, если переход шага запрещён."""
    if not can_transition_step(current, new):
        raise InvalidTransitionError(f"Шаг: переход {current} -> {new} запрещён")
