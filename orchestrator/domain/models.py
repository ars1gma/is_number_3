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
                raise InvalidStateError(
                    f"{self.supplier}: для UNKNOWN нужен pending_operation"
                )
            if self.unknown_since is None:
                raise InvalidStateError(
                    f"{self.supplier}: для UNKNOWN нужен unknown_since"
                )


@dataclass(frozen=True)
class OrderState:
    """Заказ и ровно четыре его шага, по одному на каждого поставщика."""

    status: OrderStatus
    steps: tuple[StepState, ...]

    def __post_init__(self) -> None:
        suppliers = [step.supplier for step in self.steps]
        if sorted(suppliers) != sorted(Supplier):
            raise InvalidStateError(
                "У заказа должно быть ровно 4 шага, по одному на каждого "
                f"поставщика, получено: {suppliers}"
            )

    def step(self, supplier: Supplier) -> StepState:
        """Шаг заказа для указанного поставщика."""
        for step in self.steps:
            if step.supplier is supplier:
                return step
        raise KeyError(supplier)  # недостижимо: проверено в __post_init__
