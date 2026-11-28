from dataclasses import FrozenInstanceError
from datetime import UTC, datetime

import pytest

from orchestrator.domain.models import InvalidStateError, OrderState, StepState
from orchestrator.domain.statuses import (
    OrderStatus,
    PendingOperation,
    StepStatus,
    Supplier,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def planned_steps() -> tuple[StepState, ...]:
    return tuple(StepState(s, StepStatus.PLANNED) for s in Supplier)


def test_order_with_four_steps_is_valid():
    order = OrderState(OrderStatus.PENDING, planned_steps())

    assert order.step(Supplier.HOTEL).status is StepStatus.PLANNED


def test_order_with_missing_step_is_invalid():
    steps = planned_steps()[:3]

    with pytest.raises(InvalidStateError):
        OrderState(OrderStatus.PENDING, steps)


def test_order_with_duplicated_supplier_is_invalid():
    steps = (*planned_steps()[:3], StepState(Supplier.AIRLINE, StepStatus.PLANNED))

    with pytest.raises(InvalidStateError):
        OrderState(OrderStatus.PENDING, steps)


def test_unknown_step_requires_pending_operation():
    with pytest.raises(InvalidStateError):
        StepState(Supplier.HOTEL, StepStatus.UNKNOWN, unknown_since=NOW)


def test_unknown_step_requires_unknown_since():
    with pytest.raises(InvalidStateError):
        StepState(
            Supplier.HOTEL,
            StepStatus.UNKNOWN,
            pending_operation=PendingOperation.RESERVE,
        )


def test_models_are_immutable():
    order = OrderState(OrderStatus.PENDING, planned_steps())

    with pytest.raises(FrozenInstanceError):
        order.status = OrderStatus.CONFIRMED  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        order.steps[0].status = StepStatus.RESERVED  # type: ignore[misc]


# ---------- Согласованность статуса заказа и статусов шагов ----------


def steps_with(default: StepStatus, **overrides: StepStatus) -> tuple[StepState, ...]:
    """Четыре шага: все в default, кроме перечисленных поставщиков."""
    return tuple(
        StepState(supplier, overrides.get(supplier.value, default)) for supplier in Supplier
    )


def test_confirmed_order_requires_all_steps_confirmed():
    order = OrderState(OrderStatus.CONFIRMED, steps_with(StepStatus.CONFIRMED))

    assert order.status is OrderStatus.CONFIRMED

    with pytest.raises(InvalidStateError):
        OrderState(
            OrderStatus.CONFIRMED, steps_with(StepStatus.CONFIRMED, TRANSFER=StepStatus.RESERVED)
        )


def test_cancelled_order_allows_only_cancelled_and_rejected_steps():
    order = OrderState(
        OrderStatus.CANCELLED,
        steps_with(StepStatus.CANCELLED, HOTEL=StepStatus.REJECTED),
    )

    assert order.status is OrderStatus.CANCELLED

    with pytest.raises(InvalidStateError):
        OrderState(
            OrderStatus.CANCELLED, steps_with(StepStatus.CANCELLED, HOTEL=StepStatus.RESERVED)
        )


@pytest.mark.parametrize("status", [StepStatus.CANCELLING, StepStatus.CANCEL_FAILED])
def test_pending_order_cannot_have_compensation_steps(status: StepStatus):
    with pytest.raises(InvalidStateError):
        OrderState(OrderStatus.PENDING, steps_with(StepStatus.RESERVED, HOTEL=status))


def test_manual_intervention_accepts_any_steps():
    """В MANUAL_INTERVENTION заказ может попасть и по аномалии данных."""
    order = OrderState(
        OrderStatus.MANUAL_INTERVENTION,
        steps_with(StepStatus.CANCELLED, AIRLINE=StepStatus.CANCEL_FAILED),
    )

    assert order.status is OrderStatus.MANUAL_INTERVENTION
