"""Неизменяемые доменные модели заказа и шага.

Это «снимок» состояния, который runner читает из БД и передаёт в decide().
Модели заморожены (frozen), поэтому decide() не может их изменить.
"""

from dataclasses import dataclass
from datetime import datetime

from orchestrator.domain.statuses import (
    OrderStatus,
    PendingOperation,
    StepStatus,
    Supplier,
)


class InvalidStateError(ValueError):
    """Состояние заказа или шага противоречит контракту."""


#: Статусы шага, допустимые у отменённого заказа: шаг отменён или поставщик отказал.
_CANCELLED_STEPS = frozenset({StepStatus.CANCELLED, StepStatus.REJECTED})

#: Статусы шага, которых не может быть у заказа в работе: отмена идёт только
#: в компенсации (contracts/statuses.md, переходы шага).
_NOT_IN_PENDING = frozenset({StepStatus.CANCELLING, StepStatus.CANCEL_FAILED})


@dataclass(frozen=True)
class StepState:
    """Состояние работы с одним поставщиком."""

    supplier: Supplier
    status: StepStatus
    # Только для UNKNOWN: какая операция осталась неясной.
    pending_operation: PendingOperation | None = None
    # Только для UNKNOWN: с какого момента шаг в этом статусе.
    unknown_since: datetime | None = None

    def __post_init__(self) -> None:
        if self.status is StepStatus.UNKNOWN:
            if self.pending_operation is None:
                raise InvalidStateError(f"{self.supplier}: для UNKNOWN нужен pending_operation")
            if self.unknown_since is None:
                raise InvalidStateError(f"{self.supplier}: для UNKNOWN нужен unknown_since")


@dataclass(frozen=True)
class OrderState:
    """Заказ и ровно четыре его шага, по одному на каждого поставщика.

    Состояние проверяется на согласованность со статусами шагов: заказ
    `CONFIRMED` требует четырёх `CONFIRMED`, заказ `CANCELLED` — только шагов
    `CANCELLED`/`REJECTED`, у заказа `PENDING` не может быть шагов в статусах
    компенсации (`CANCELLING`, `CANCEL_FAILED`). Для `MANUAL_INTERVENTION`
    ограничений нет: заказ может попасть туда и по аномалии данных.
    """

    status: OrderStatus
    steps: tuple[StepState, ...]

    def __post_init__(self) -> None:
        suppliers = [step.supplier for step in self.steps]
        if sorted(suppliers) != sorted(Supplier):
            raise InvalidStateError(
                "У заказа должно быть ровно 4 шага, по одному на каждого "
                f"поставщика, получено: {suppliers}"
            )

        statuses = {step.status for step in self.steps}
        if self.status is OrderStatus.CONFIRMED and statuses != {StepStatus.CONFIRMED}:
            raise InvalidStateError(
                "Заказ CONFIRMED, но не все шаги подтверждены: "
                f"{sorted(status.value for status in statuses)}"
            )
        if self.status is OrderStatus.CANCELLED and not statuses <= _CANCELLED_STEPS:
            raise InvalidStateError(
                "Заказ CANCELLED, но есть шаги не в CANCELLED/REJECTED: "
                f"{sorted(status.value for status in statuses)}"
            )
        if self.status is OrderStatus.PENDING and statuses & _NOT_IN_PENDING:
            raise InvalidStateError(
                "Заказ PENDING, но есть шаги в статусах компенсации: "
                f"{sorted(status.value for status in statuses & _NOT_IN_PENDING)}"
            )

    def step(self, supplier: Supplier) -> StepState:
        """Шаг заказа для указанного поставщика."""
        for step in self.steps:
            if step.supplier is supplier:
                return step
        raise KeyError(supplier)  # недостижимо: проверено в __post_init__
