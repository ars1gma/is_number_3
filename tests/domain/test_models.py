from dataclasses import FrozenInstanceError
from datetime import datetime, timezone

import pytest

from orchestrator.domain.models import InvalidStateError, OrderState, StepState
from orchestrator.domain.statuses import (
    OrderStatus,
    PendingOperation,
    StepStatus,
    Supplier,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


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
    steps = planned_steps()[:3] + (StepState(Supplier.AIRLINE, StepStatus.PLANNED),)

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
