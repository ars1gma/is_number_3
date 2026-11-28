"""Статусы заказа и шагов, поставщики. Соответствуют contracts/statuses.md."""

from enum import StrEnum


class OrderStatus(StrEnum):
    """Единый статус заказа, который видит клиент."""

    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    COMPENSATING = "COMPENSATING"
    CANCELLED = "CANCELLED"
    MANUAL_INTERVENTION = "MANUAL_INTERVENTION"


class StepStatus(StrEnum):
    """Состояние работы с одним поставщиком."""

    PLANNED = "PLANNED"
    RESERVING = "RESERVING"
    RESERVED = "RESERVED"
    CONFIRMING = "CONFIRMING"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    CANCELLING = "CANCELLING"
    CANCELLED = "CANCELLED"
    CANCEL_FAILED = "CANCEL_FAILED"


class Supplier(StrEnum):
    """Поставщик. Порядок объявления задаёт порядок обхода шагов."""

    AIRLINE = "AIRLINE"
    HOTEL = "HOTEL"
    INSURANCE = "INSURANCE"
    TRANSFER = "TRANSFER"


class PendingOperation(StrEnum):
    """Какая операция осталась неясной у шага в статусе UNKNOWN."""

    RESERVE = "RESERVE"
    CONFIRM = "CONFIRM"


# Из этих статусов заказ уже никуда не переходит.
TERMINAL_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.CONFIRMED,
        OrderStatus.CANCELLED,
        OrderStatus.MANUAL_INTERVENTION,
    }
)

# Из этих статусов шаг уже никуда не переходит.
TERMINAL_STEP_STATUSES: frozenset[StepStatus] = frozenset(
    {
        StepStatus.REJECTED,
        StepStatus.CANCELLED,
        StepStatus.CANCEL_FAILED,
    }
)
